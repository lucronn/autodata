// A pinch-zoomed page can extend beyond the area where the reader can tap.
// Size the dialog before showModal so autofocus doesn't pan to a hidden button.
export function fitFigureDialog(dialog, signal) {
  const viewport = window.visualViewport;
  if (!viewport) return;
  const update = () => {
    if (!viewport.width || !viewport.height) return;
    // Keep room for the drawing and both control rows on a magnified phone.
    // Never shrink a touch target below its unzoomed size on the screen.
    const room = Math.min(viewport.width / 320, viewport.height / 300);
    const controls = Math.min(1, Math.max(1 / (viewport.scale || 1), room));
    dialog.style.setProperty("--figure-control-scale", String(controls));
    dialog.style.setProperty("--visual-width", viewport.width + "px");
    dialog.style.setProperty("--visual-height", viewport.height + "px");
    dialog.style.setProperty("--visual-left", viewport.offsetLeft + "px");
    dialog.style.setProperty("--visual-top", viewport.offsetTop + "px");
  };
  update();
  viewport.addEventListener("resize", update, { signal });
  viewport.addEventListener("scroll", update, { signal });
}

// Keep the authorized, decoded image alive across zoom, navigation and print.
// Moving the drawing also keeps labels aligned with their original coordinates.
export function openFigureViewer({ first, returnTo, signal, article, vehicle, watchImage, partButton, onClose }) {
  const figures = Array.from(document.querySelectorAll("#article-content figure[data-asset-id]"))
    .filter(figure => figure.querySelector(".figure-viewport img"));
  let index = figures.indexOf(first);
  if (index < 0 || signal.aborted) return null;

  const dialog = document.createElement("dialog");
  dialog.className = "figure-viewer";
  dialog.setAttribute("aria-labelledby", "viewer-title");
  const controls = new AbortController();
  const listen = (node, event, callback, options = {}) =>
    node.addEventListener(event, callback, { ...options, signal: controls.signal });
  function create(parent, tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    parent.append(node);
    return node;
  }
  function button(parent, label, text, action) {
    const node = create(parent, "button", "", text);
    node.type = "button";
    node.title = label;
    node.setAttribute("aria-label", label);
    node.addEventListener("click", action);
    return node;
  }

  const surface = create(dialog, "div", "viewer-surface");
  const heading = create(surface, "div", "viewer-heading");
  const title = create(heading, "h2");
  title.id = "viewer-title";
  title.setAttribute("aria-live", "polite");
  const print = button(heading, "Print illustration", "Print", () => window.print());
  const expand = button(heading, "Enter fullscreen", "⛶", async () => {
    try {
      if (document.fullscreenElement === surface) await document.exitFullscreen();
      else await surface.requestFullscreen();
    } catch {
      // Some embedded browsers only support the window-sized dialog.
      expand.hidden = true;
    }
  });
  expand.hidden = !document.fullscreenEnabled || !surface.requestFullscreen;
  const dismiss = button(heading, "Close illustration", "×", close);
  dismiss.autofocus = true;
  const printInfo = create(surface, "div", "viewer-print");
  const printArticle = create(printInfo, "strong", "", article);
  create(printInfo, "p", "", vehicle);
  const stage = create(surface, "div", "viewer-stage");
  const sheet = create(stage, "div", "viewer-sheet");
  const message = create(stage, "div", "viewer-message");
  message.setAttribute("role", "status");
  const toolbar = create(surface, "div", "viewer-toolbar");
  const previous = button(toolbar, "Previous illustration", "‹", () => select(index - 1));
  const counter = create(toolbar, "span", "viewer-counter");
  const next = button(toolbar, "Next illustration", "›", () => select(index + 1));
  if (figures.length === 1) previous.hidden = counter.hidden = next.hidden = true;
  const zoom = create(toolbar, "div", "viewer-zoom");
  const out = button(zoom, "Zoom out", "−", () => resize(scale / 1.5));
  const fit = button(zoom, "Fit illustration", "Fit", () => resize(1));
  const plus = button(zoom, "Zoom in", "+", () => resize(scale * 1.5));

  let scale = 1, naturalWidth = 0, ratio = 1;
  let restore, ready = false;
  const pointers = new Map();
  let center = { x: 0.5, y: 0.5 };
  function setDisabled(control, disabled) {
    // Disabling the focused button would send subsequent keys outside the dialog.
    if (disabled && control === document.activeElement) dismiss.focus({ preventScroll: true });
    control.disabled = disabled;
  }

  function sheetPoint(x, y) {
    return {
      x: (stage.scrollLeft + x - sheet.offsetLeft) / Math.max(1, sheet.offsetWidth),
      y: (stage.scrollTop + y - sheet.offsetTop) / Math.max(1, sheet.offsetHeight),
    };
  }

  function rememberCenter() {
    center = sheetPoint(stage.clientWidth / 2, stage.clientHeight / 2);
  }

  function pan(x, y) {
    stage.scrollBy(x, y);
    rememberCenter();
  }

  function fittedWidth() {
    return Math.min(stage.clientWidth, stage.clientHeight * ratio);
  }

  function zoomLimit() {
    // Tall wiring sheets can occupy only a fraction of the stage width.
    return Math.min(16, Math.max(6, naturalWidth / fittedWidth() * 2));
  }

  function positionSheet({ x, y }, anchorX = stage.clientWidth / 2, anchorY = stage.clientHeight / 2) {
    const width = fittedWidth() * scale;
    sheet.style.width = width + "px";
    sheet.style.height = width / ratio + "px";
    stage.scrollLeft = sheet.offsetLeft + x * sheet.offsetWidth - anchorX;
    stage.scrollTop = sheet.offsetTop + y * sheet.offsetHeight - anchorY;
  }

  function resize(value, anchorX = stage.clientWidth / 2, anchorY = stage.clientHeight / 2, point) {
    if (!ready || !stage.clientWidth || !stage.clientHeight) return;
    const maxScale = zoomLimit();
    // Rotation can lower the limit. Keep the current view and let zoom-out step down gradually.
    scale = Math.max(1, Math.min(Math.max(scale, maxScale), value));
    positionSheet(point || sheetPoint(anchorX, anchorY), anchorX, anchorY);
    rememberCenter();
    stage.classList.toggle("magnified", scale > 1);
    setDisabled(out, scale <= 1);
    setDisabled(plus, scale >= maxScale);
    fit.textContent = scale === 1 ? "Fit" : Math.round(scale * 100) + "%";
  }

  function select(position) {
    if (position < 0 || position >= figures.length) return;
    restore?.();
    restore = null;
    pointers.clear();
    index = position;
    const figure = figures[index];
    const viewport = figure.querySelector(".figure-viewport");
    const img = viewport.querySelector("img");
    title.textContent = figure.querySelector("figcaption")?.textContent || img?.alt || "Illustration";
    printArticle.hidden = title.textContent === article;
    counter.textContent = (index + 1) + " / " + figures.length;
    setDisabled(previous, index === 0);
    setDisabled(next, index === figures.length - 1);
    ready = false;
    // Arrow keys should switch drawings even if the new image never loads.
    scale = 1;
    stage.classList.toggle("magnified", false);
    fit.textContent = "Fit";
    for (const control of [print, plus, out, fit]) setDisabled(control, true);
    sheet.hidden = true;
    message.hidden = false;
    message.textContent = "Loading illustration…";
    const unavailable = () => { message.textContent = "Illustration unavailable."; };
    if (!img) {
      unavailable();
      return;
    }
    const request = new AbortController();
    const stopWatching = watchImage(img);
    const left = viewport.scrollLeft, top = viewport.scrollTop;
    const drawing = img.closest(".positioned-figure") || img;
    let renderButton;
    const display = () => {
      // Freeze the inline footprint while the drawing is in the top layer.
      viewport.style.height = viewport.getBoundingClientRect().height + "px";
      viewport.inert = true;
      img.tabIndex = -1;
      ratio = drawing.offsetWidth / drawing.offsetHeight;
      if (drawing === img || !Number.isFinite(ratio) || ratio <= 0)
        ratio = img.naturalWidth / img.naturalHeight;
      renderButton = partButton?.(figure);
      if (renderButton) toolbar.append(renderButton);
      sheet.replaceChildren(drawing);
      sheet.hidden = false;
      message.hidden = true;
      print.disabled = fit.disabled = false;
      ready = true;
      naturalWidth = img.naturalWidth;
      resize(1);
    };
    restore = () => {
      request.abort();
      stopWatching();
      if (renderButton) {
        setDisabled(renderButton, true);
        renderButton.remove();
      }
      if (sheet.contains(drawing)) {
        viewport.append(drawing);
        viewport.style.removeProperty("height");
        viewport.inert = false;
        img.tabIndex = 0;
        viewport.scrollLeft = left;
        viewport.scrollTop = top;
      }
    };
    if (img.complete && img.naturalWidth) display();
    else {
      img.addEventListener("load", display, { once: true, signal: request.signal });
      img.addEventListener("figureunavailable", unavailable, { once: true, signal: request.signal });
    }
  }

  function close() {
    if (controls.signal.aborted) return;
    controls.abort();
    observer.disconnect();
    if (document.fullscreenElement === surface) document.exitFullscreen().catch(() => {});
    restore?.();
    dialog.close();
    dialog.remove();
    if (!signal.aborted && returnTo?.isConnected) {
      returnTo.focus({ preventScroll: true });
      // Rotation can move the opener out of view. Reveal a full-size drawing
      // by its frame so the reader keeps the pan position inside it.
      const target = returnTo.closest(".figure-viewport[data-full-size]") || returnTo;
      const rect = target.getBoundingClientRect();
      const view = window.visualViewport;
      const left = view?.offsetLeft ?? 0, top = view?.offsetTop ?? 0;
      const navBottom = document.querySelector(".reader-nav")?.getBoundingClientRect().bottom ?? 0;
      if (rect.bottom <= Math.max(top, navBottom) || rect.top >= top + (view?.height ?? window.innerHeight) ||
          rect.right <= left || rect.left >= left + (view?.width ?? window.innerWidth))
        target.scrollIntoView({ behavior: "instant", block: "center", inline: "nearest" });
    }
    onClose();
  }
  function pinchPosition() {
    const [a, b] = pointers.values();
    const rect = stage.getBoundingClientRect();
    return {
      x: (a.x + b.x) / 2 - rect.left,
      y: (a.y + b.y) / 2 - rect.top,
      distance: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)),
    };
  }
  let pinch;
  listen(stage, "dragstart", event => event.preventDefault());
  // Panning is handled by pointer events. A native fling can swallow the next toolbar tap.
  listen(stage, "touchmove", event => {
    if (event.cancelable) event.preventDefault();
  }, { passive: false });
  listen(stage, "pointerdown", event => {
    if (event.button || !ready || pointers.size >= 2) return;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    stage.setPointerCapture(event.pointerId);
    if (pointers.size === 2) {
      // Track the original drawing point under the moving midpoint throughout the gesture.
      const { x, y, distance } = pinchPosition();
      pinch = { point: sheetPoint(x, y), distance, scale };
    }
  });
  listen(stage, "pointermove", event => {
    const point = pointers.get(event.pointerId);
    if (!point) return;
    if (pointers.size === 2) {
      point.x = event.clientX;
      point.y = event.clientY;
      const { x, y, distance } = pinchPosition();
      resize(pinch.scale * distance / pinch.distance, x, y, pinch.point);
    } else {
      // Keep fractional movement for the next event on integer-scroll browsers.
      const dx = Math.round(event.clientX - point.x), dy = Math.round(event.clientY - point.y);
      point.x += dx;
      point.y += dy;
      pan(-dx, -dy);
    }
  });
  for (const name of ["pointerup", "pointercancel", "lostpointercapture"])
    listen(stage, name, event => pointers.delete(event.pointerId));
  listen(stage, "dblclick", event => {
    const rect = stage.getBoundingClientRect();
    resize(scale > 1 ? 1 : 2.5, event.clientX - rect.left, event.clientY - rect.top);
  });
  listen(stage, "wheel", event => {
    if (event.ctrlKey || event.metaKey || !event.deltaY) return;
    event.preventDefault();
    const rect = stage.getBoundingClientRect();
    resize(scale * (event.deltaY < 0 ? 1.2 : 1 / 1.2), event.clientX - rect.left, event.clientY - rect.top);
  }, { passive: false });
  listen(dialog, "keydown", event => {
    if (document.querySelector("dialog[open]:not(.figure-viewer)")) return;
    // The opening key can still be held when Close receives focus.
    if (event.target === dismiss && event.repeat && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      return;
    }
    if (event.altKey) return;
    if (event.ctrlKey || event.metaKey) {
      // A loading or failed drawing would print only its status message.
      if (!ready && !event.shiftKey && event.key.toLowerCase() === "p") event.preventDefault();
      return;
    }
    const keys = {
      "+": plus, "=": plus, "-": out, "0": fit,
      ArrowLeft: previous, ArrowRight: next,
    };
    if (scale > 1 && event.key.startsWith("Arrow")) {
      const [x, y] = { ArrowLeft: [-80, 0], ArrowRight: [80, 0], ArrowUp: [0, -80], ArrowDown: [0, 80] }[event.key];
      pan(x, y);
    } else if (Object.hasOwn(keys, event.key)) keys[event.key].click();
    else return;
    event.preventDefault();
  });
  listen(document, "fullscreenchange", () => {
    const label = document.fullscreenElement === surface ? "Exit fullscreen" : "Enter fullscreen";
    expand.title = label;
    expand.setAttribute("aria-label", label);
  });
  listen(dialog, "cancel", event => {
    event.preventDefault();
    close();
  });
  listen(signal, "abort", close);
  // Printing only the illustration hides the full article and can reset the
  // document scroll. Restore it before focus returns to the opener.
  let readerScroll;
  listen(window, "beforeprint", () => {
    const viewport = window.visualViewport;
    readerScroll = { left: viewport?.pageLeft ?? window.scrollX, top: viewport?.pageTop ?? window.scrollY };
  });
  listen(window, "afterprint", () => {
    if (!readerScroll) return;
    // A zoomed browser can redistribute the scroll between the two viewports.
    const viewport = window.visualViewport;
    window.scrollTo({
      left: readerScroll.left - (viewport?.offsetLeft ?? 0),
      top: readerScroll.top - (viewport?.offsetTop ?? 0),
      behavior: "instant",
    });
    readerScroll = null;
  });
  listen(window, "pagehide", close);
  const observer = new ResizeObserver(() => {
    // A rotation can clamp the scroll offsets before this callback. Keep the
    // point chosen by the reader, even when it only fits after rotating back.
    if (ready && stage.clientWidth && stage.clientHeight && !window.matchMedia("print").matches) {
      positionSheet(center);
      setDisabled(plus, scale >= zoomLimit());
    }
  });
  document.body.append(dialog);
  fitFigureDialog(dialog, controls.signal);
  dialog.showModal();
  observer.observe(stage);
  select(index);
  return { close };
}
