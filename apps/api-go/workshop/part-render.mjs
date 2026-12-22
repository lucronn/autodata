import { diagramRelief } from "./part-relief.mjs";
import { createPartModel } from "./part-models.mjs";

// Use the pixels the reader has already decoded. No second signed URL or
// upload is needed for the preview or the raised drawing.
function copyImage(img, limit, layout) {
  const canvas = document.createElement("canvas");
  const width = layout?.width || img.naturalWidth, height = layout?.height || img.naturalHeight;
  const scale = Math.min(1, limit / Math.max(width, height));
  canvas.width = Math.max(1, Math.round(width * scale));
  canvas.height = Math.max(1, Math.round(height * scale));
  const ctx = canvas.getContext("2d");
  ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
  if (layout) {
    ctx.scale(canvas.width / width, canvas.height / height);
    ctx.textBaseline = "top";
    for (const { left, top, font_size: size, lines } of layout.labels) {
      ctx.font = size + "px sans-serif";
      lines.forEach((line, i) => ctx.fillText(line, left, top + size * (1 + i * 1.2)));
    }
  }
  return canvas;
}

export function showPartRender({ dialog, body, title, img, name, kind, layout: figureLayout, signal, close, element, purchased, onPurchase }) {
  const modelName = {
    pump: "Fuel pump assembly",
    rail: "Direct fuel injection system",
    door: "Fuel filler flap",
    hub: "Wheel hub",
    oil: "Oil pump assembly",
  }[kind];
  const sample = Boolean(modelName);
  function button(text, action, label) {
    const control = element("button", text);
    control.type = "button";
    if (label) {
      control.setAttribute("aria-label", label);
      control.title = label;
    }
    control.addEventListener("click", action);
    return control;
  }

  function preview() {
    if (signal.aborted) return;
    try {
      const model = sample ? createPartModel(kind) : diagramRelief(copyImage(img, 1280, figureLayout));
      title.textContent = sample ? modelName : "Diagram relief";
      dialog.classList.add("part-render-open");
      dialog.dataset.model = kind;
      const description = sample
        ? "Illustrative model · Drag to rotate, pinch or scroll to zoom."
        : "Drag to tilt the raised drawing. Pinch or scroll to zoom.";
      const note = element("p", description, "part-render-note");
      const layout = element("div", undefined, "part-render-layout");
      const heading = element("div");
      title.replaceWith(heading);
      heading.append(title, note);
      body.replaceChildren(layout);
      mountModel(layout, model, sample ? modelName : name, signal, element, button);
      if (!purchased) onPurchase();
      dialog.scrollTop = 0;
    } catch {
      title.textContent = "3D render";
      dialog.classList.remove("part-render-open");
      dialog.querySelector(".part-render-note")?.remove();
      const error = element("p", "This diagram couldn’t be rendered. Close the preview and try again.", "part-render-message");
      error.setAttribute("role", "alert");
      body.replaceChildren(error);
    }
  }

  if (purchased) return preview();
  const item = element("div", undefined, "part-order-item");
  const thumbnail = copyImage(img, 220, figureLayout);
  thumbnail.setAttribute("aria-hidden", "true");
  const details = element("div");
  details.append(element("strong", modelName || name),
    element("p", sample ? "Interactive 3D illustration" : "Interactive diagram relief"));
  item.append(thumbnail, details);
  const line = element("div", undefined, "part-order-total");
  line.append(element("strong", "Simulated purchase"), element("strong", "$0.00"));
  const note = element("p", "No charge. You can reopen this preview until you reload the page.");
  const actions = element("div", undefined, "part-order-actions");
  actions.append(button("Cancel", close), button("Simulate purchase", preview));
  body.replaceChildren(item, line, note, actions);
}

function mountModel(layout, model, name, signal, element, button) {
  const relief = !model.parts.length;
  const stage = element("div", undefined, "part-stage");
  const canvas = element("canvas");
  canvas.tabIndex = 0;
  canvas.setAttribute("aria-label", name + ". Use arrow keys to rotate, plus and minus to zoom, and Home to reset.");
  const ctx = canvas.getContext("2d");
  const initial = { yaw: relief ? -.42 : 0, pitch: relief ? .42 : 0,
    zoom: 1, selected: -1, labels: true, mode: "vector", spin: false };
  const view = { ...initial };
  const pointers = new Map();
  let frame = 0, pins = [], hover = -1, lastTick = 0;

  const controls = element("div", undefined, "part-tools");
  const modes = element("div", undefined, "part-modes");
  modes.setAttribute("role", "group");
  modes.setAttribute("aria-label", "Rendering style");
  for (const [mode, label] of [["vector", "Vector"], ["blueprint", "Blueprint"], ["shaded", "CAD"]]) {
    const option = button(label, () => {
      view.mode = mode;
      redraw();
    });
    option.dataset.mode = mode;
    modes.append(option);
  }
  const labels = button("Labels", () => {
    view.labels = !view.labels;
    redraw();
  });
  const spin = button("Spin", () => {
    view.spin = !view.spin;
    lastTick = 0;
    redraw();
  });
  const tools = element("div", undefined, "part-actions");
  if (!relief) tools.append(labels, spin);
  tools.append(button("Reset", reset));
  const zoomTools = element("div", undefined, "part-zoom");
  const percentage = element("output");
  const minus = button("−", () => zoom(.8), "Zoom out");
  const plus = button("+", () => zoom(1.25), "Zoom in");
  zoomTools.append(minus, percentage, plus);
  controls.append(modes, tools, zoomTools);
  stage.append(canvas);
  layout.append(controls, stage);

  const index = element("div", undefined, "part-index");
  const key = element("div", undefined, "part-key");
  const hint = element("p", "", "part-info");
  hint.setAttribute("role", "status");
  const entries = model.parts.map((part, i) => {
    const entry = button(part.name, () => select(i));
    entry.dataset.number = String(i + 1);
    entry.setAttribute("aria-pressed", "false");
    entry.addEventListener("pointerenter", event => {
      if (event.pointerType === "mouse") highlight(i);
    });
    entry.addEventListener("pointerleave", () => highlight(-1));
    key.append(entry);
    return entry;
  });
  if (!relief) {
    const toggle = button("Components", () => {
      key.hidden = !key.hidden;
      toggle.setAttribute("aria-expanded", String(!key.hidden));
      highlight(-1);
      redraw();
    });
    toggle.setAttribute("aria-expanded", "true");
    index.append(hint, toggle, key);
    layout.append(index);
  }

  function highlight(i) {
    if (hover === i) return;
    hover = i;
    redraw();
  }
  function select(i) {
    view.selected = view.selected === i ? -1 : i;
    hover = -1;
    view.spin = false;
    redraw();
  }
  function reset() {
    Object.assign(view, initial);
    hover = -1;
    redraw();
  }
  function draw(time) {
    frame = 0;
    const width = canvas.clientWidth, height = canvas.clientHeight;
    if (!width || !height || signal.aborted) return;
    if (view.spin) {
      if (lastTick) view.yaw += Math.min(time - lastTick, 100) * .00048;
      lastTick = time;
    }
    const moving = view.spin || pointers.size > 0;
    const ratio = Math.min(window.devicePixelRatio || 1, moving ? 1 : 2);
    const w = Math.round(width * ratio), h = Math.round(height * ratio);
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width, height);
    const selected = hover < 0 ? view.selected : hover;
    pins = model.draw(ctx, { width, height, ...view, selected, moving });
    if (layout.dataset.mode !== view.mode) {
      layout.dataset.mode = view.mode;
      for (const b of modes.children) b.setAttribute("aria-pressed", String(b.dataset.mode === view.mode));
    }
    const value = Math.round(view.zoom * 100) + "%";
    if (percentage.textContent !== value) percentage.textContent = value;
    for (const [i, entry] of entries.entries()) {
      entry.setAttribute("aria-pressed", String(i === view.selected));
      entry.classList.toggle("highlight", i === selected);
    }
    const text = model.parts[view.selected]?.description || "";
    if (hint.textContent !== text) hint.textContent = text;
    labels.setAttribute("aria-pressed", String(view.labels));
    spin.setAttribute("aria-pressed", String(view.spin));
    minus.disabled = view.zoom <= .5;
    plus.disabled = view.zoom >= 3;
    if (view.spin) redraw();
  }
  function redraw() {
    if (!frame && !signal.aborted) frame = requestAnimationFrame(draw);
  }
  function zoom(factor) {
    view.zoom = Math.max(.5, Math.min(3, view.zoom * factor));
    redraw();
  }
  function rotate(dx, dy) {
    view.spin = false;
    view.yaw += dx;
    if (relief) view.yaw = Math.max(-1.1, Math.min(1.1, view.yaw));
    view.pitch = Math.max(-1.2, Math.min(1.2, view.pitch + dy));
    redraw();
  }
  canvas.addEventListener("keydown", event => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    switch (event.key) {
      case "ArrowLeft": rotate(-0.2, 0); break;
      case "ArrowRight": rotate(0.2, 0); break;
      case "ArrowUp": rotate(0, -0.2); break;
      case "ArrowDown": rotate(0, 0.2); break;
      case "+": case "=": zoom(1.25); break;
      case "-": zoom(0.8); break;
      case "Home": reset(); break;
      default: return;
    }
    event.preventDefault();
  });
  canvas.addEventListener("wheel", event => {
    if (event.ctrlKey || event.metaKey) return;
    event.preventDefault();
    zoom(Math.exp(-Math.sign(event.deltaY) * 0.12));
  }, { passive: false });
  let tap;
  function distance() {
    const [a, b] = pointers.values();
    return Math.max(1, Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY));
  }
  function pick(event) {
    const rect = canvas.getBoundingClientRect();
    const x = event.clientX - rect.left, y = event.clientY - rect.top;
    let nearest = -1, radius = event.pointerType === "touch" ? 22 : 15;
    pins.forEach(([px, py], i) => {
      const distance = Math.hypot(x - px, y - py);
      if (distance <= radius) {
        radius = distance;
        nearest = i;
      }
    });
    return nearest >= 0 ? nearest : model.hit(x, y);
  }
  canvas.addEventListener("pointerdown", event => {
    if (event.button || pointers.size >= 2) return;
    canvas.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, event);
    tap = pointers.size === 1 ? event : null;
    hover = -1;
    view.spin = false;
  });
  canvas.addEventListener("pointermove", event => {
    const previous = pointers.get(event.pointerId);
    if (!previous) {
      if (!relief && !pointers.size && event.pointerType === "mouse" && !view.spin) highlight(pick(event));
      return;
    }
    if (pointers.size === 2) {
      const before = distance();
      pointers.set(event.pointerId, event);
      zoom(distance() / before);
    } else {
      if (tap && Math.hypot(event.clientX - tap.clientX, event.clientY - tap.clientY) < 5) return;
      tap = null;
      pointers.set(event.pointerId, event);
      rotate((previous.clientX - event.clientX) * .01, (event.clientY - previous.clientY) * .01);
    }
  });
  canvas.addEventListener("pointerleave", () => highlight(-1));
  canvas.addEventListener("pointerup", event => {
    if (!pointers.delete(event.pointerId)) return;
    if (tap && !relief) select(pick(event));
    tap = null;
    redraw();
  });
  canvas.addEventListener("lostpointercapture", event => {
    if (pointers.delete(event.pointerId)) {
      tap = null;
      redraw();
    }
  });
  draw(performance.now());
  const observer = new ResizeObserver(redraw);
  observer.observe(canvas);
  signal.addEventListener("abort", () => {
    observer.disconnect();
    cancelAnimationFrame(frame);
  }, { once: true });
  canvas.focus({ preventScroll: true });
}
