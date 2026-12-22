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

function diagramRelief(img, layout) {
  const drawing = copyImage(img, 1280, layout);
  const { width: w, height: h } = drawing;
  const ink = drawing.getContext("2d");
  const pixels = ink.getImageData(0, 0, w, h);
  // Lift the dark strokes off the paper. Retain the original line colors
  // on the top face and shade the sides separately.
  const data = pixels.data;
  for (let i = 0; i < data.length; i += 4) {
    const darkness = 255 - Math.min(data[i], data[i + 1], data[i + 2]);
    data[i + 3] *= Math.min(1, darkness / 90);
  }
  ink.putImageData(pixels, 0, 0);
  const side = document.createElement("canvas");
  side.width = w;
  side.height = h;
  const edge = side.getContext("2d");
  edge.drawImage(drawing, 0, 0);
  edge.globalCompositeOperation = "source-in";
  edge.fillStyle = "#7495bd";
  edge.fillRect(0, 0, w, h);
  return {
    parts: [],
    draw(ctx, { width, height, yaw, pitch, zoom }) {
      const scale = Math.min(width / w, height / h) * 0.84 * zoom;
      const depth = Math.min(w, h) * 0.028;
      const dx = Math.sin(yaw), dy = Math.sin(pitch);
      ctx.save();
      ctx.translate(width / 2, height / 2);
      ctx.scale(scale, scale);
      // Orthographic projection of a sheet rotated about two axes.
      ctx.transform(Math.cos(yaw), dx * dy, 0, Math.cos(pitch), 0, 0);
      ctx.translate(-w / 2, -h / 2);
      ctx.fillStyle = "white";
      ctx.strokeStyle = "#b5c8e1";
      ctx.lineWidth = 1 / scale;
      ctx.fillRect(0, 0, w, h);
      ctx.strokeRect(0, 0, w, h);
      for (let layer = 0; layer <= 8; layer++) {
        const z = depth * layer / 8;
        ctx.drawImage(layer === 8 ? drawing : side, z * Math.tan(yaw), -z * Math.tan(pitch) / Math.cos(yaw));
      }
      ctx.restore();
      return [];
    },
  };
}

export function showPartRender({ dialog, body, title, img, name, kind, layout: figureLayout, signal, close, element, purchased, onPurchase }) {
  const sample = kind !== "relief";
  const modelName = kind === "pump" ? "Electric fuel pump" : "Fuel rail and high-pressure pump";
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
      const model = sample ? createPartModel(kind) : diagramRelief(img, figureLayout);
      title.textContent = sample ? modelName : "Diagram relief";
      dialog.classList.add("part-render-open");
      const description = sample
        ? "Example model. Drag to rotate or select a numbered part."
        : "Drag to tilt the raised drawing. Pinch or scroll to zoom.";
      const note = element("p", description, "part-render-note");
      const layout = element("div", undefined, "part-render-layout");
      body.replaceChildren(note, layout);
      mountModel(layout, model, sample ? modelName : name, signal, element, button);
      if (!purchased) onPurchase();
      dialog.scrollTop = 0;
    } catch {
      title.textContent = "3D render";
      dialog.classList.remove("part-render-open");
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
  const sampleLabel = name.toLowerCase() === modelName.toLowerCase() ? "Interactive example model" : modelName + " · Example model";
  details.append(element("strong", name), element("p", sample ? sampleLabel : "Interactive diagram relief"));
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
  const panel = element("div", undefined, "part-stage");
  const canvas = element("canvas");
  canvas.tabIndex = 0;
  canvas.setAttribute("aria-label", name + ". Use arrow keys to rotate, plus and minus to zoom, and Home to reset.");
  const ctx = canvas.getContext("2d");
  const initial = { yaw: relief ? -0.42 : 0, pitch: relief ? 0.42 : 0, zoom: 1, selected: -1, labels: true };
  const view = { ...initial };
  const controls = element("div", undefined, "part-tools");
  const percentage = element("output");
  const parts = element("div", undefined, "part-key");
  const entries = model.parts.map((part, index) => {
    const entry = button(part, () => select(index));
    entry.dataset.number = String(index + 1);
    entry.setAttribute("aria-pressed", "false");
    parts.append(entry);
    return entry;
  });
  function select(index) {
    view.selected = view.selected === index ? -1 : index;
    entries.forEach((entry, i) => entry.setAttribute("aria-pressed", String(i === view.selected)));
    redraw();
  }
  const labels = button("Labels", () => {
    view.labels = !view.labels;
    redraw();
  });
  const minus = button("−", () => zoom(0.8), "Zoom out");
  const plus = button("+", () => zoom(1.25), "Zoom in");
  function reset() {
    Object.assign(view, initial);
    select(-1);
  }
  controls.append(minus, percentage, plus, button("Reset", reset));
  if (!relief) controls.append(labels);
  panel.append(canvas, controls);
  layout.append(panel);
  if (!relief) layout.append(parts);

  let frame = 0, pins = [];
  function draw() {
    frame = 0;
    const width = canvas.clientWidth, height = canvas.clientHeight;
    if (!width || !height) return;
    const ratio = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.round(width * ratio), h = Math.round(height * ratio);
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width, height);
    pins = model.draw(ctx, { width, height, ...view });
    percentage.textContent = Math.round(view.zoom * 100) + "%";
    labels.setAttribute("aria-pressed", String(view.labels));
    minus.disabled = view.zoom <= 0.5;
    plus.disabled = view.zoom >= 3;
  }
  function redraw() {
    if (!frame) frame = requestAnimationFrame(draw);
  }
  function zoom(factor) {
    view.zoom = Math.max(0.5, Math.min(3, view.zoom * factor));
    redraw();
  }
  function rotate(dx, dy) {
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
  const pointers = new Map();
  let tap;
  function distance() {
    const [a, b] = pointers.values();
    return Math.max(1, Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY));
  }
  canvas.addEventListener("pointerdown", event => {
    if (event.button || pointers.size >= 2) return;
    canvas.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, event);
    tap = pointers.size === 1 ? event : null;
  });
  canvas.addEventListener("pointermove", event => {
    const previous = pointers.get(event.pointerId);
    if (!previous) return;
    if (pointers.size === 2) {
      const before = distance();
      pointers.set(event.pointerId, event);
      zoom(distance() / before);
    } else {
      if (tap && Math.hypot(event.clientX - tap.clientX, event.clientY - tap.clientY) < 5) return;
      tap = null;
      pointers.set(event.pointerId, event);
      rotate((event.clientX - previous.clientX) * 0.01, (event.clientY - previous.clientY) * 0.01);
    }
  });
  canvas.addEventListener("pointerup", event => {
    if (!pointers.delete(event.pointerId) || !tap || !view.labels) return;
    const rect = canvas.getBoundingClientRect();
    let nearest = -1, radius = 22;
    pins.forEach(([x, y], index) => {
      const distance = Math.hypot(event.clientX - rect.left - x, event.clientY - rect.top - y);
      if (distance <= radius) {
        radius = distance;
        nearest = index;
      }
    });
    if (nearest >= 0) select(nearest);
  });
  canvas.addEventListener("lostpointercapture", event => pointers.delete(event.pointerId));
  draw();
  const observer = new ResizeObserver(redraw);
  observer.observe(canvas);
  signal.addEventListener("abort", () => {
    observer.disconnect();
    cancelAnimationFrame(frame);
  }, { once: true });
  canvas.focus({ preventScroll: true });
}
