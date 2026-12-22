import { geometry } from "./part-geometry.mjs";
import { pumpMesh } from "./part-pump.mjs";
import { railMesh } from "./part-injection.mjs";
import { doorMesh, hubMesh, oilPumpMesh } from "./part-assemblies.mjs";

const models = {
  pump: { build: pumpMesh, yaw: .14, pitch: Math.PI / 2 - 1.32, distance: 9.2, target: [-.1, .05, 0] },
  rail: { build: railMesh, yaw: .56, pitch: Math.PI / 2 - 1.18, distance: 11.4, target: [-.15, .2, -.65] },
  door: { build: doorMesh, yaw: -.22, pitch: .22, distance: 12 },
  hub: { build: hubMesh, yaw: -.42, pitch: .22, distance: 12 },
  oil: { build: oilPumpMesh, yaw: -.54, pitch: -.68, distance: 13 },
};

// Keep a depth buffer for the tubing, springs and open bores. A painter's
// sort would reverse their crossings as soon as the user turns the assembly.
function drawTriangle(frame, a, b, c) {
  if (a.y > b.y) [a, b] = [b, a];
  if (b.y > c.y) [b, c] = [c, b];
  if (a.y > b.y) [a, b] = [b, a];
  const { width, height, depth, color, parts, surfaces } = frame;
  const start = Math.max(0, Math.ceil(a.y));
  const end = Math.min(height, Math.ceil(c.y));
  if (start >= end) return;
  const dy = c.y - a.y, mid = b.y - a.y;
  const area = (b.x - a.x) * dy - (c.x - a.x) * mid;
  if (Math.abs(area) < .0001) return;
  const dz = ((b.z - a.z) * dy - (c.z - a.z) * mid) / area;
  const dr = ((b.r - a.r) * dy - (c.r - a.r) * mid) / area;
  const dg = ((b.g - a.g) * dy - (c.g - a.g) * mid) / area;
  const db = ((b.b - a.b) * dy - (c.b - a.b) * mid) / area;
  for (let y = start; y < end; y++) {
    const t = (y - a.y) / dy;
    const near = a.x + t * (c.x - a.x);
    const far = y < b.y ? a.x + (y - a.y) * (b.x - a.x) / mid :
      b.x + (y - b.y) * (c.x - b.x) / (c.y - b.y);
    const x0 = Math.max(0, Math.ceil(Math.min(near, far)));
    const x1 = Math.min(width, Math.ceil(Math.max(near, far)));
    if (x0 >= x1) continue;
    const row = y * width;
    let z = a.z + t * (c.z - a.z) + dz * (x0 - near);
    const red = a.r + t * (c.r - a.r);
    const green = a.g + t * (c.g - a.g);
    const blue = a.b + t * (c.b - a.b);
    for (let x = x0; x < x1; x++, z += dz) {
      const pixel = row + x;
      if (z <= depth[pixel]) continue;
      depth[pixel] = z;
      parts[pixel] = a.part;
      surfaces[pixel] = a.surface;
      const offset = pixel * 3;
      color[offset] = red + dr * (x - near);
      color[offset + 1] = green + dg * (x - near);
      color[offset + 2] = blue + db * (x - near);
    }
  }
}

function newFrame(ctx, width, height, samples) {
  const size = width * height * samples * samples;
  return {
    image: ctx.createImageData(width, height), width: width * samples, height: height * samples, samples,
    depth: new Float32Array(size), surfaces: new Uint16Array(size),
    parts: new Int8Array(size), color: new Uint8ClampedArray(size * 3),
  };
}

// At each sample, draw only exposed silhouettes, depth discontinuities and
// machined edges. Smooth sides of curved parts share a surface identifier.
function resolve(frame, scale, ratio, mode) {
  const { image, width, depth, color, samples, surfaces } = frame;
  const data = image.data;
  const blueprint = mode === "blueprint";
  const opacity = blueprint ? .94 : mode === "vector" ? .74 : .12;
  const stroke = Math.max(1, Math.round(.62 * ratio));
  const vertical = stroke * width;
  const threshold = Math.max(.04, 3 * stroke / scale);
  let offset = 0;
  for (let y = 0; y < frame.height; y += samples) {
    for (let x = 0; x < width; x += samples) {
      let r = 0, g = 0, b = 0, covered = 0;
      for (let dy = 0; dy < samples; dy++) {
        const base = (y + dy) * width + x;
        for (let dx = 0; dx < samples; dx++) {
          const p = base + dx;
          const z = depth[p];
          if (z === -Infinity) continue;
          const crease = surfaces[p] !== surfaces[p - stroke] || surfaces[p] !== surfaces[p - vertical];
          const boundary = Math.min(depth[p - stroke], depth[p + stroke],
            depth[p - vertical], depth[p + vertical]) < z - threshold;
          const ink = boundary || crease ? opacity : 0;
          const i = p * 3;
          r += color[i] * (1 - ink) + (blueprint ? 91 : 62) * ink;
          g += color[i + 1] * (1 - ink) + (blueprint ? 208 : 80) * ink;
          b += color[i + 2] * (1 - ink) + (blueprint ? 250 : 104) * ink;
          covered++;
        }
      }
      if (covered) {
        data[offset] = r / covered;
        data[offset + 1] = g / covered;
        data[offset + 2] = b / covered;
        data[offset + 3] = covered * 255 / (samples * samples);
      } else {
        data[offset] = data[offset + 1] = data[offset + 2] = data[offset + 3] = 0;
      }
      offset += 4;
    }
  }
}

function light(vertex, nx, ny, nz, mode, selected) {
  const { material, part } = vertex;
  const key = Math.max(0, .42 * nx + .68 * ny + .6 * nz);
  const fill = Math.max(0, -.76 * nx + .38 * ny - .53 * nz);
  const gloss = material[3];
  if (mode === "blueprint") {
    const tone = .52 + key * .44 + .12 * ny + .1 * fill;
    vertex.r = 89 * tone;
    vertex.g = 138 * tone;
    vertex.b = 181 * tone;
  } else if (mode === "vector") {
    // Lift the midtones for a pale technical drawing without losing the
    // distinction between bright machined faces and dark connectors.
    const tone = 255 * (.64 + key * .78 + fill * .29 + .08 * ny);
    const shine = gloss * (9 + 25 * key ** 6);
    vertex.r = Math.sqrt(material[0] * tone) + shine;
    vertex.g = Math.sqrt(material[1] * tone) + shine + 3;
    vertex.b = Math.sqrt(material[2] * tone) + shine + 7;
  } else {
    // Bright and dark studio strips emphasize the curvature of machined parts.
    const reflection = 2 * nz * (nx * .74 + ny * .28 + nz * .6) - .6;
    const strip = Math.max(0, 1 - 5 * Math.abs(reflection + .52));
    const rim = Math.max(0, 1 - 8 * Math.abs(reflection - .59));
    const sparkle = Math.pow(Math.max(0, .25 * nx + .38 * ny + .89 * nz), 21);
    const shade = .58 + key * .46 + fill * .28 + .1 * ny - .16 * gloss;
    const shine = (24 + gloss * 98) * sparkle + gloss * (98 * strip + 76 * rim);
    vertex.r = material[0] * shade + shine;
    vertex.g = material[1] * shade + shine + 2;
    vertex.b = material[2] * shade + shine + (1 - key) * 7;
  }
  if (selected >= 0 && part === selected) {
    vertex.r *= .42;
    vertex.g = vertex.g * .59 + 55;
    vertex.b = vertex.b * .57 + 128;
  }
}

function camera(model, yaw, pitch) {
  const cy = Math.cos(yaw + model.yaw), sy = Math.sin(yaw + model.yaw);
  const cp = Math.cos(pitch + model.pitch), sp = Math.sin(pitch + model.pitch);
  const [tx, ty, tz] = model.target || [0, 0, 0];
  // Project geometry and label anchors through the same perspective camera.
  function project(point) {
    const x = point.p[0] - tx, y = point.p[1] - ty, z = point.p[2] - tz;
    const d = sy * x + cy * z;
    point.z = cp * d + sp * y;
    const perspective = model.distance / (model.distance - point.z);
    point.x = (cy * x - sy * z) * perspective;
    point.y = (sp * d - cp * y) * perspective;
  }
  function illuminate(vertex, mode, selected) {
    const [x, y, z] = vertex.n;
    const d = sy * x + cy * z;
    light(vertex, cy * x - sy * z, cp * y - sp * d, sp * y + cp * d, mode, selected);
  }
  return { project, illuminate };
}

function projectMesh(mesh, view, mode, selected) {
  let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
  for (const v of mesh.vertices) {
    view.project(v);
    x0 = Math.min(x0, v.x);
    x1 = Math.max(x1, v.x);
    y0 = Math.min(y0, v.y);
    y1 = Math.max(y1, v.y);
    view.illuminate(v, mode, selected);
  }
  return { x: (x0 + x1) / 2, y: (y0 + y1) / 2, width: x1 - x0, height: y1 - y0 };
}

const clamp = (x, low, high) => Math.max(low, Math.min(high, x));

function placePins(parts, view, bounds, width, height, scale, radius, frame, ratio) {
  const edge = radius + 5;
  const length = Math.min(1, width / 620, height / 440);
  const pins = [];
  for (const [index, part] of parts.entries()) {
    const anchors = part.anchors.map(p => {
      const point = { p };
      view.project(point);
      return [width / 2 + (point.x - bounds.x) * scale, height / 2 + (point.y - bounds.y) * scale];
    });
    const [dx, dy] = part.offset;
    const [ax, ay] = anchors.reduce((best, p) => p[0] < best[0] ? p : best);
    const x = ax + dx * length, y = ay + dy * length;
    // Favor the specified leader direction, moving a label only when it
    // collides with another badge, the part itself or the viewport.
    let score = Infinity, center;
    const gap = radius * 2 + 6;
    for (let i = 0; i < 49; i++) {
      const step = Math.ceil(i / 12);
      const angle = i * Math.PI / 6;
      const px = clamp(x + Math.cos(angle) * gap * step, edge, width - edge);
      const py = clamp(y + Math.sin(angle) * gap * step, edge, height - edge);
      let cost = Math.hypot(px - x, py - y);
      if (cost >= score) continue;
      for (const pin of pins) {
        if (Math.hypot(px - pin.center[0], py - pin.center[1]) < gap) cost += 1000;
      }
      if (Math.hypot(px - ax, py - ay) < gap) cost += 130;
      const pixel = Math.floor(py * ratio) * frame.width + Math.floor(px * ratio);
      if (frame.depth[pixel] !== -Infinity) cost += 72;
      if (cost < score) {
        score = cost;
        center = [px, py];
      }
      if (score === 0) break;
    }
    pins.push({ index, anchors, center });
  }
  return pins;
}

function drawPins(ctx, pins, selected, radius, blueprint) {
  const outline = blueprint ? "#70d6fc" : "#43546d";
  const halo = blueprint ? "#0c192b" : "#fff";
  const disk = (x, y, r, fill, stroke) => {
    ctx.beginPath();
    ctx.arc(x, y, r, 0, Math.PI * 2);
    ctx.fillStyle = fill;
    ctx.fill();
    if (stroke) {
      ctx.strokeStyle = stroke;
      ctx.lineWidth = 1.2;
      ctx.stroke();
    }
  };
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  for (const pin of pins) {
    const [x, y] = pin.center;
    const ink = pin.index === selected ? (blueprint ? "#fff" : "#2563eb") : outline;
    ctx.beginPath();
    if (pin.anchors.length === 1) {
      ctx.moveTo(x, y);
      ctx.lineTo(...pin.anchors[0]);
    } else {
      const spine = (x + Math.min(...pin.anchors.map(([ax]) => ax))) / 2;
      const rows = pin.anchors.map(([, ay]) => ay);
      ctx.moveTo(x, y);
      ctx.lineTo(spine, y);
      ctx.moveTo(spine, Math.min(y, ...rows));
      ctx.lineTo(spine, Math.max(y, ...rows));
      for (const [ax, ay] of pin.anchors) {
        ctx.moveTo(spine, ay);
        ctx.lineTo(ax, ay);
      }
    }
    ctx.strokeStyle = halo;
    ctx.lineWidth = 3.4;
    ctx.stroke();
    ctx.strokeStyle = ink;
    ctx.lineWidth = pin.index === selected ? 2 : 1.2;
    ctx.stroke();
    for (const [ax, ay] of pin.anchors) disk(ax, ay, 3.2, "white", ink);
  }
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.font = "600 " + Math.round(radius * 1.05) + "px Inter, sans-serif";
  for (const pin of pins) {
    const [x, y] = pin.center;
    const active = pin.index === selected;
    const accent = blueprint ? "#55d4ff" : "#1d58e3";
    if (active) disk(x, y, radius + 5, blueprint ? "#38bdf845" : "#2563eb30");
    ctx.shadowColor = "#0f29482b";
    ctx.shadowBlur = 5;
    ctx.shadowOffsetY = 2;
    disk(x, y, radius, active ? accent : halo, active ? accent : outline);
    ctx.shadowColor = "transparent";
    ctx.fillStyle = active === blueprint ? "#122745" : "white";
    ctx.fillText(String(pin.index + 1), x, y + .7);
  }
}

export function createPartModel(kind) {
  if (!Object.hasOwn(models, kind)) throw new RangeError("Unknown part model");
  const model = models[kind];
  const mesh = geometry();
  const parts = model.build(mesh);
  let frame;
  function hit(x, y) {
    if (!frame) return -1;
    const col = Math.floor(x * frame.ratio), row = Math.floor(y * frame.ratio);
    if (col < 0 || col >= frame.width || row < 0 || row >= frame.height) return -1;
    const i = row * frame.width + col;
    return frame.depth[i] > -Infinity ? frame.parts[i] : -1;
  }

  function draw(ctx, { width, height, yaw = 0, pitch = 0, zoom = 1, selected = -1,
    labels = true, mode = "vector", moving = false }) {
    if (!(width > 0 && height > 0)) return [];
    const dpr = ctx.getTransform().a;
    const samples = !moving && dpr < 1.5 && width * height < 720000 ? 2 : 1;
    const ratio = dpr * samples;
    const w = ctx.canvas.width, h = ctx.canvas.height;
    if (!frame || frame.image.width !== w || frame.image.height !== h || frame.samples !== samples)
      frame = newFrame(ctx, w, h, samples);
    frame.ratio = ratio;
    const radius = clamp(Math.min(width, height) * .035, 10, 13);
    const view = camera(model, yaw, pitch);
    const bounds = projectMesh(mesh, view, mode, selected);
    const horizontal = labels ? Math.min(width * .12, 68) : 12;
    const vertical = labels && kind === "rail" ? Math.min(height * .135, 64) : 16;
    const scale = zoom * Math.max(.01, Math.min(
      (width - 2 * horizontal) / bounds.width,
      (height - 2 * vertical) / bounds.height,
    ));
    for (const v of mesh.vertices) {
      v.x = ratio * (width / 2 + (v.x - bounds.x) * scale);
      v.y = ratio * (height / 2 + (v.y - bounds.y) * scale);
    }
    frame.depth.fill(-Infinity);
    frame.surfaces.fill(0);
    for (let i = 0; i < mesh.faces.length; i += 3) {
      drawTriangle(frame, mesh.vertices[mesh.faces[i]], mesh.vertices[mesh.faces[i + 1]], mesh.vertices[mesh.faces[i + 2]]);
    }
    resolve(frame, scale * ratio, ratio, mode);
    ctx.putImageData(frame.image, 0, 0);
    if (!labels) return [];
    const pins = placePins(parts, view, bounds, width, height, scale, radius, frame, ratio);
    ctx.save();
    drawPins(ctx, pins, selected, radius, mode === "blueprint");
    ctx.restore();
    return pins.map(pin => pin.center);
  }
  return { parts, draw, hit };
}
