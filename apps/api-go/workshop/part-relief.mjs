// Chamfer distance to the nearest zero, in thirds of a pixel. A one-pixel
// border keeps the passes separate at each end of a scanline.
function distance(field, stride) {
  function update(p, horizontal, vertical) {
    if (!field[p]) return;
    field[p] = Math.min(field[p], field[horizontal] + 3, field[vertical] + 3,
      field[vertical - 1] + 4, field[vertical + 1] + 4);
  }
  const width = stride - 2, height = field.length / stride - 2;
  for (let y = 1; y <= height; y++) {
    for (let x = 1, p = y * stride + 1; x <= width; x++, p++) update(p, p - 1, p - stride);
  }
  for (let y = height; y >= 1; y--) {
    for (let x = width, p = y * stride + width; x >= 1; x--, p--) update(p, p + 1, p + stride);
  }
}

// Strip only paper connected to the exterior. White faces inside closed
// outlines are part of the drawing, while transparent holes stay open.
function silhouette(data, w, h) {
  const stride = w + 2;
  const field = new Uint8Array(stride * (h + 2));
  const queue = new Uint32Array(w * h);
  let tail = 0;
  function visit(p) {
    if (field[p] !== 1) return;
    field[p] = 0;
    queue[tail++] = p;
  }
  for (let y = 1, i = 0; y <= h; y++) {
    for (let x = 1; x <= w; x++, i += 4) {
      const p = y * stride + x;
      field[p] = data[i + 3] > 16 && Math.min(data[i], data[i + 1], data[i + 2]) < 235 ? 255 : 1;
      if (x === 1 || x === w || y === 1 || y === h) visit(p);
    }
  }
  for (let head = 0; head < tail; head++) {
    const p = queue[head];
    visit(p - 1);
    visit(p + 1);
    visit(p - stride);
    visit(p + stride);
  }
  for (let y = 1, i = 3; y <= h; y++) {
    for (let x = 1; x <= w; x++, i += 4) {
      const p = y * stride + x;
      field[p] = field[p] && data[i] ? 255 : 0;
    }
  }
  distance(field, stride);
  return field;
}

export function diagramRelief(drawing) {
  const { width: w, height: h } = drawing;
  const source = drawing.getContext("2d").getImageData(0, 0, w, h).data;
  const depth = silhouette(source, w, h);
  const face = drawing.cloneNode(false).getContext("2d");
  const wall = drawing.cloneNode(false).getContext("2d");
  const size = Math.min(w, h), stride = w + 2;
  const bevel = Math.max(4, size * .07);
  let finish;

  // Erode then expand the silhouette. This keeps narrow strokes, callouts
  // and text on the face without trailing shadows that obscure the labels.
  const inset = Math.max(4, size * .045);
  const body = depth.map(value => value > inset ? 0 : 255);
  // Open line drawings have no solid interior. Give only the original
  // strokes a shallow bevel in that case.
  const solid = body.includes(0);
  const thickness = size * (solid ? .065 : .005);
  if (solid) distance(body, stride);

  // Cache the textures across orbit and zoom.
  function paint(mode) {
    const blue = mode === "blueprint", cad = mode === "shaded";
    const top = face.createImageData(w, h), edge = wall.createImageData(w, h);
    for (let y = 1, i = 0; y <= h; y++) {
      for (let x = 1; x <= w; x++, i += 4) {
        const p = y * stride + x;
        if (!depth[p]) continue;
        const red = source[i], green = source[i + 1], b = source[i + 2];
        const brightness = (.30 * red + .59 * green + .11 * b) / 255;
        const slope = (depth[p + 1] - depth[p - 1] + depth[p + stride] - depth[p - stride]) / 12;
        const light = Math.max(0, 1 - depth[p] / bevel) * (slope - .4) * brightness;
        if (blue) {
          const line = 1 - brightness;
          top.data[i] = 42 + line * 74 + light * 20;
          top.data[i + 1] = 88 + line * 131 + light * 40;
          top.data[i + 2] = 132 + line * 123 + light * 48;
        } else {
          const shade = cad ? 79 * light + brightness * (46 - 35 * x / w - 57 * y / h) : 27 * light;
          top.data[i] = red * .81 + (cad ? 13 : 39) + shade;
          top.data[i + 1] = green * .80 + (cad ? 21 : 46) + shade;
          top.data[i + 2] = b * .74 + (cad ? 46 : 64) + shade;
        }
        top.data[i + 3] = source[i + 3];
        if (solid && body[p] >= inset) continue;
        const side = slope * (blue ? 16 : 34);
        edge.data[i] = (blue ? 23 : 119) + side;
        edge.data[i + 1] = (blue ? 60 : 137) + side;
        edge.data[i + 2] = (blue ? 96 : 159) + side;
        edge.data[i + 3] = source[i + 3];
      }
    }
    face.putImageData(top, 0, 0);
    wall.putImageData(edge, 0, 0);
    finish = mode;
  }

  return {
    parts: [],
    draw(ctx, { width, height, yaw = 0, pitch = 0, zoom = 1, mode = "vector" }) {
      if (finish !== mode) paint(mode);
      const cy = Math.cos(yaw), sy = Math.sin(yaw), cp = Math.cos(pitch), sp = Math.sin(pitch);
      const span = w * Math.abs(sy) + thickness * cy;
      const scale = .92 * zoom * Math.min(width / Math.max(w, w * cy + thickness * Math.abs(sy)),
        height / Math.max(h, h * cp + span * Math.abs(sp)));
      const steps = Math.min(32, Math.ceil(scale * thickness * Math.hypot(sy, cy * sp)));
      ctx.save();
      ctx.translate(width / 2, height / 2);
      ctx.scale(scale, scale);
      ctx.transform(cy, sy * sp, 0, cp, 0, 0);
      ctx.translate(-w / 2, -h / 2);
      for (let layer = steps; layer > 0; layer--) {
        const z = thickness * layer / steps;
        ctx.drawImage(wall.canvas, -z * sy / cy, z * sp / (cy * cp));
      }
      ctx.drawImage(face.canvas, 0, 0);
      ctx.restore();
      return [];
    },
  };
}
