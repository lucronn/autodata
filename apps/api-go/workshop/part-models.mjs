// Orthographic cut-free views. Lengths describe the illustrative meshes in
// model space and are deliberately independent of vehicle specifications.
const TAU = Math.PI * 2;
const add = (a, b) => a.map((v, i) => v + b[i]);
const sub = (a, b) => a.map((v, i) => v - b[i]);
const mul = (a, scale) => a.map(v => v * scale);
const unit = a => mul(a, 1 / Math.hypot(...a));
const cross = ([x, y, z], [u, v, w]) => [y * w - z * v, z * u - x * w, x * v - y * u];

// Diffuse RGB and polished-metal reflectivity.
const alloy = [171, 184, 196, .65];
const chrome = [183, 193, 203, 1];
const steel = [91, 106, 121, .82];
const polymer = [46, 56, 69, .26];
const rubber = [27, 32, 41, .08];
const nylon = [226, 219, 194, .1];
const ivory = [241, 239, 221, .14];
const bronze = [188, 128, 68, .7];
const brass = [225, 171, 92, .72];
const amber = [244, 150, 40, .17];
const blue = [28, 102, 204, .22];
const scarlet = [202, 56, 42, .16];

function geometry() {
  const vertices = [], faces = [];
  function vertex(p, n, part, material) {
    vertices.push({ p, n, part, material });
    return vertices.length - 1;
  }
  function close(points, normal, part, material) {
    const indices = points.map(p => vertex(p, normal, part, material));
    for (let i = 2; i < indices.length; i++) faces.push(indices[0], indices[i - 1], indices[i]);
  }
  function strip(start, end) {
    for (let i = 0; i < start.length; i++) {
      const j = (i + 1) % start.length;
      faces.push(start[i], end[i], end[j], start[i], end[j], start[j]);
    }
  }
  function spokes(axis, count) {
    const u = unit(cross(axis, Math.abs(axis[1]) > .9 ? [0, 0, 1] : [0, 1, 0]));
    const v = cross(axis, u);
    return Array.from({ length: count }, (_, i) =>
      add(mul(u, Math.cos(i * TAU / count)), mul(v, Math.sin(i * TAU / count))));
  }
  // Turning a profile around its shaft keeps all fittings coaxial. Adjacent
  // shoulders have separate normals so a machined edge stays visibly sharp.
  function lathe(part, material, origin, axis, profile, count = 36) {
    const radial = spokes(axis, count);
    const hollow = profile[0][0] === profile.at(-1)[0] && profile[0][1] === profile.at(-1)[1];
    let previous;
    for (let i = 0; i < profile.length; i++) {
      const [distance, radius] = profile[i];
      const center = add(origin, mul(axis, distance));
      const ring = radial.map(n => add(center, mul(n, radius)));
      if (previous) {
        const [prevDistance, prevRadius] = profile[i - 1];
        const normals = radial.map(n => unit(add(mul(n, distance - prevDistance), mul(axis, prevRadius - radius))));
        strip(previous.map((p, j) => vertex(p, normals[j], part, material)),
          ring.map((p, j) => vertex(p, normals[j], part, material)));
      } else if (!hollow) close(ring, mul(axis, -1), part, material);
      previous = ring;
    }
    if (!hollow) close(previous, axis, part, material);
  }
  function shaft(part, material, a, b, radius, count = 24) {
    const axis = sub(b, a);
    lathe(part, material, a, unit(axis), [[0, radius], [Math.hypot(...axis), radius]], count);
  }
  function upright(part, material, x, z, profile, count) {
    lathe(part, material, [x, 0, z], [0, 1, 0], profile, count);
  }
  function box(part, material, [x, y, z], [width, height, depth], rotation = 0) {
    const c = Math.cos(rotation), s = Math.sin(rotation);
    const w = width / 2, d = depth / 2, h = height / 2;
    const r = Math.min(1.8, w * .35, d * .35, h * .45);
    const corners = [[w - r, d], [-w + r, d], [-w, d - r], [-w, -d + r],
      [-w + r, -d], [w - r, -d], [w, -d + r], [w, d - r]];
    const ring = (level, inset) => corners.map(([u, v]) => {
      u *= 1 - inset / w;
      v *= 1 - inset / d;
      return [x + u * c + v * s, y + level, z - u * s + v * c];
    });
    const rows = [ring(-h, r), ring(-h + r, 0), ring(h - r, 0), ring(h, r)];
    close(rows[0], [0, -1, 0], part, material);
    close(rows[3], [0, 1, 0], part, material);
    for (let i = 1; i < rows.length; i++) {
      const a = rows[i - 1], b = rows[i];
      for (let j = 0; j < a.length; j++) {
        const k = (j + 1) % a.length;
        const normal = unit(cross(sub(b[j], a[j]), sub(a[k], a[j])));
        close([a[j], b[j], b[k], a[k]], normal, part, material);
      }
    }
  }
  // Parallel transport keeps the cross section of a hose smooth around a bend.
  function tube(part, material, path, radius, count = 10) {
    let prior, u;
    for (let i = 0; i < path.length; i++) {
      const tangent = unit(sub(path[Math.min(i + 1, path.length - 1)], path[Math.max(0, i - 1)]));
      const v = unit(cross(tangent, u || spokes(tangent, 1)[0]));
      u = cross(v, tangent);
      const ring = Array.from({ length: count }, (_, j) => {
        const n = add(mul(u, Math.cos(j * TAU / count)), mul(v, Math.sin(j * TAU / count)));
        return vertex(add(path[i], mul(n, radius)), n, part, material);
      });
      if (prior) strip(prior, ring);
      prior = ring;
    }
  }
  function hose(part, material, points, radius, count) {
    const path = [];
    for (let i = 1; i < points.length; i++) {
      const a = points[i - 2] || points[0], b = points[i - 1], c = points[i], d = points[i + 1] || c;
      for (let j = 0; j < 6; j++) {
        const t = j / 6;
        path.push(b.map((v, k) => v + .5 * t * (c[k] - a[k] + t * (2 * a[k] - 5 * v + 4 * c[k] - d[k]
          + t * (3 * (v - c[k]) + d[k] - a[k])))));
      }
    }
    tube(part, material, [...path, points.at(-1)], radius, count);
  }
  function spring(part, material, x, z, start, end, turns, radius, wire) {
    const n = turns * 20;
    tube(part, material, Array.from({ length: n + 1 }, (_, i) =>
      [x + radius * Math.cos(i * TAU / 20), start + (end - start) * i / n, z + radius * Math.sin(i * TAU / 20)]), wire, 8);
  }
  return { vertices, faces, box, lathe, shaft, upright, hose, spring };
}

function pumpMesh(mesh) {
  const { upright, shaft, box, lathe, hose, spring } = mesh;
  // Ribbed swirl pot, bottom seam, upper lip and interior pump cartridge.
  upright(0, nylon, 0, 0, [[-92, 40], [-90, 46], [-85, 46], [-83, 44], [-24, 47], [-18, 47]], 64);
  upright(0, steel, 0, 0, [[-86, 46.5], [-84, 46.5]], 56);
  upright(0, ivory, 0, 0, [[-23, 46], [-21, 50], [-16, 50], [-15, 48]], 64);
  upright(0, steel, 0, 0, [[-16, 42], [-14.6, 42]], 56);
  upright(0, nylon, 0, 0, [[-15, 37], [-14, 38]], 56);
  for (let i = 0; i < 12; i++) {
    const a = i * TAU / 12;
    const x = Math.sin(a), z = Math.cos(a);
    box(0, ivory, [45 * x, -51, 45 * z], [3.7, 58, 5], a);
    if (i % 3 === 0) {
      box(0, ivory, [47 * x, -27, 47 * z], [14, 13, 6], a);
      box(0, steel, [50 * x, -26, 50 * z], [8, 4, 1.3], a);
    }
  }
  upright(0, alloy, -5, -6, [[-14, 18], [20, 18], [24, 15], [29, 15]]);
  upright(0, polymer, -5, -6, [[-10, 19], [-4, 19], [-2, 17]]);
  upright(0, blue, -5, -6, [[25, 15], [28, 16], [33, 16], [34, 14], [34, 7], [39, 7]]);
  for (const [x, z] of [[-32, -11], [30, 7], [0, -34]]) {
    upright(1, chrome, x, z, [[-14, 3.2], [61, 3.2]], 16);
    upright(1, ivory, x, z, [[-14, 7], [-9, 7], [-8, 5.5], [0, 5.5]], 20);
    upright(1, steel, x, z, [[55, 6], [62, 6]], 20);
  }
  spring(1, chrome, 30, 7, 0, 55, 8, 5.2, 1.25);

  // Upper level float and formed retaining wire.
  box(1, polymer, [-41, 14, 8], [15, 20, 12]);
  shaft(1, chrome, [-41, 14, 8], [-41, 14, 17], 4);
  hose(1, chrome, [[-41, 14, 17], [-50, 14, 17], [-57, 23, 16], [-88, 42, 5],
    [-99, 43, 4], [-100, 43, 12]], 1.55);
  lathe(1, polymer, [-100, 43, 0], [0, 0, 1],
    [[-17, 7], [-15, 10], [-12, 11], [9, 11], [12, 9], [13, 7]]);
  shaft(1, rubber, [-100, 43, -5], [-100, 43, -2], 11.5);

  // Keyed flange with perimeter scallops, a gasket and molded sockets.
  upright(2, ivory, 0, 0, [[57, 39], [60, 48], [64, 48], [64, 54], [70, 54], [72, 52]], 72);
  upright(2, rubber, 0, 0, [[61, 49], [63.5, 49]], 64);
  upright(2, nylon, 0, 0, [[72, 46], [73.5, 46], [74, 44]], 64);
  upright(2, ivory, 0, 0, [[74, 36], [75, 37]], 56);
  for (let i = 0; i < 16; i++) {
    const a = i * TAU / 16;
    box(2, ivory, [53 * Math.sin(a), 68, 53 * Math.cos(a)], [12.5, 8, 9], a);
  }
  for (const x of [-14, 12]) {
    const z = x < 0 ? 25 : 21;
    box(2, nylon, [x, 77, z], [20, 7, 15]);
    box(2, blue, [x, 85, z], [18, 14, 14]);
    box(2, polymer, [x, 92, z], [13, 2, 9]);
    box(2, blue, [x, 87, z + 7], [8, 5, 3]);
    for (const dx of [-3, 3]) box(2, brass, [x + dx, 93, z], [1.6, 4, 3]);
  }
  upright(2, ivory, 35, 1, [[73, 8], [82, 8], [83, 6]]);
  shaft(2, blue, [35, 79, 1], [56, 79, 1], 5.7);
  shaft(2, steel, [56, 79, 1], [57, 79, 1], 3.6);

  box(3, polymer, [-14, 80, -12], [43, 12, 30]);
  box(3, rubber, [-14, 88, -12], [41, 8, 28]);
  box(3, polymer, [-14, 93, -12], [38, 4, 26]);
  upright(3, polymer, -22, -11, [[94, 10], [99, 10], [101, 8]]);
  for (let i = 0; i < 4; i++) box(3, polymer, [i * 4 - 9, 96, -12], [2, 3, 18]);
  shaft(3, rubber, [-30, 85, -12], [-48, 85, -12], 6);
  shaft(3, steel, [-45, 85, -12], [-48, 85, -12], 7);

  // Formed return line, pressure hose and the smaller signal harness.
  hose(2, rubber, [[8, 61, 17], [13, 50, 31], [30, 40, 46], [28, 23, 53],
    [0, 14, 54], [-26, 7, 45], [-28, -7, 27], [-25, -15, 20]], 4.3, 14);
  hose(2, steel, [[-5, 39, -6], [-5, 45, 4], [-20, 41, 27],
    [-40, 30, 32], [-43, 14, 24], [-29, 4, 14], [-12, -13, 18]], 3.7, 14);
  hose(2, rubber, [[34, 59, 1], [45, 48, 0], [48, 32, -12], [38, 13, -18], [22, -13, -15]], 4);
  for (const [i, color] of [scarlet, blue, rubber].entries()) {
    const d = i * 3;
    hose(2, color, [[-18 + d, 60, 20], [-22 + d, 49, 35], [-22 + d, 26, 47],
      [-10 + d, 9, 46], [8 + d, -3, 38], [13 + d, -15, 29]], 1.13, 8);
  }
  box(2, polymer, [-18, 49, 34], [14, 5, 6]);

  // Lower level sender, pivot and long float arm.
  box(4, nylon, [24, -46, 40], [25, 36, 16], .38);
  box(4, polymer, [28, -46, 49], [23, 28, 11], .38);
  shaft(4, steel, [28, -45, 50], [33, -45, 60], 8);
  shaft(4, ivory, [32, -45, 58], [34, -45, 62], 4);
  hose(4, chrome, [[34, -45, 62], [48, -44, 61], [57, -51, 59], [101, -83, 36],
    [114, -83, 32], [115, -83, 22]], 1.65);
  lathe(4, polymer, [115, -83, 25], [0, 0, 1],
    [[-18, 8], [-16, 11], [-13, 12], [12, 12], [16, 10], [17, 7]]);
  shaft(4, rubber, [115, -83, 23], [115, -83, 26], 12.5);

  return [
    ["Swirl pot", [-29, -56, 34], -1, .48],
    ["Upper float and retaining wire", [-99, 43, 9], -1, -.52],
    ["Top flange and connectors", [25, 71, 40], 1, -.52],
    ["NVLD module", [-20, 98, -6], -1, -.8],
    ["Lower float and lever", [115, -83, 30], 1, .55],
  ];
}

function railMesh(mesh) {
  const { upright, shaft, box, lathe, hose, spring } = mesh;
  const along = (part, material, profile, y = 0, z = 0, count = 36) =>
    lathe(part, material, [0, y, z], [1, 0, 0], profile, count);
  along(0, alloy, [[-126, 8], [-123, 11], [-116, 11], [-114, 9.6], [109, 9.6], [112, 11], [121, 11], [124, 8]]);
  box(0, alloy, [-4, 5.2, 2], [225, 10, 14]);
  box(0, chrome, [-4, 1, 9], [226, 2.2, 2]);
  box(0, steel, [-4, -2, 9], [226, 1.4, 1.2]);
  along(0, steel, [[-130, 8], [-126, 8]], 0, 0, 6);
  along(0, chrome, [[-132, 5], [-130, 6]], 0, 0, 12);

  for (const x of [-68, 0, 68]) {
    box(1, alloy, [x, 11, -2], [16, 16, 15]);
    lathe(1, alloy, [x, 25, -2], [0, 0, 1],
      [[-9, 5], [-9, 10], [-7, 11], [7, 11], [9, 10], [9, 5], [8, 4.2], [-8, 4.2], [-9, 5]], 32);
    lathe(1, chrome, [x, 25, -2], [0, 0, 1], [[9, 4.8], [9, 8], [9.5, 8], [9.5, 4.8], [9, 4.8]], 24);
  }
  for (const x of [-98, -34, 34, 98]) {
    upright(0, alloy, x, 0, [[-14, 9], [-12, 11], [7, 11], [10, 8]], 28);
    upright(0, chrome, x, 0, [[-14, 10.5], [-11.8, 10.5]], 24);
    upright(3, rubber, x, 0, [[-18, 9.5], [-14, 9.5]], 24);
    upright(3, bronze, x, 0, [[-68, 3], [-59, 3.5], [-57, 5.5], [-45, 5.5],
      [-42, 8], [-39, 8], [-37, 9.5], [-24, 9.5], [-21, 9], [-19, 8], [-17, 8]], 28);
    upright(3, steel, x, 0, [[-69, 2], [-68, 3], [-64, 3.4]], 16);
    for (const y of [-62, -54, -49]) {
      const size = y < -60 ? 4.2 : 6.2;
      upright(3, rubber, x, 0, [[y, size], [y + 2.3, size]], 20);
    }
    upright(3, chrome, x, 0, [[-44, 6], [-42, 7.6], [-40.5, 7.6]], 20);
    upright(3, brass, x, 0, [[-38, 10.2], [-35, 10.2]], 24);
    upright(3, brass, x, 0, [[-24, 10.2], [-21, 10.2]], 24);
    upright(3, polymer, x, 0, [[-31.5, 10], [-26, 10]], 20);
    box(3, polymer, [x + 6, -27, 12], [14, 15, 18], .47);
    box(3, amber, [x + 9, -26, 18], [13, 10, 9], .47);
    box(3, rubber, [x + 11, -26, 22], [10, 6, 2], .47);
    for (const dx of [-2.2, 2.2]) {
      box(3, brass, [x + 11 + dx, -26, 23.3 - dx * .5], [1.2, 3, 1.5], .47);
    }
  }

  // High-pressure pump body, guide, return spring and mounting collar.
  const x = -166;
  upright(4, steel, x, 0, [[-47, 10], [-43, 13], [-40, 13], [-39, 9], [-12, 9]]);
  upright(4, chrome, x, 0, [[-38, 7], [-12, 7]]);
  spring(4, chrome, x, 0, -38, -13, 5, 12.7, 2.1);
  upright(4, alloy, x, 0, [[-13, 17], [-11, 20], [-6, 20], [-5, 17]]);
  box(4, alloy, [x, -8, 0], [54, 7, 21], -.17);
  for (const dx of [-23, 23]) {
    upright(4, steel, x + dx, dx * .17, [[-5, 5], [-1, 5]], 6);
    upright(4, chrome, x + dx, dx * .17, [[-1, 3], [0, 3]], 16);
  }
  upright(4, polymer, x, 0, [[-6, 18], [-2, 21], [16, 21], [20, 18], [28, 18], [32, 15]]);
  upright(4, rubber, x, 0, [[7, 21.7], [10, 21.7]]);
  upright(4, chrome, x, 0, [[21, 18.4], [23, 18.4]]);
  upright(4, steel, x, 0, [[31, 15], [36, 15], [38, 12]], 12);
  shaft(4, steel, [x, 7, 17], [x, 7, 24], 10, 6);
  shaft(4, chrome, [x, 7, 24], [x, 7, 27], 6.5);
  shaft(4, rubber, [x, 7, 27], [x, 7, 27.4], 3);

  upright(5, rubber, x, 0, [[37, 11], [42, 13], [51, 13], [54, 10]]);
  upright(5, polymer, x, 0, [[53, 9], [55, 9], [56, 8]]);
  box(5, polymer, [x - 13, 46, 3], [19, 15, 16]);
  box(5, amber, [x - 24, 46, 3], [9, 12, 14]);
  box(5, rubber, [x - 29, 46, 3], [2, 8, 10]);

  // The formed steel line enters the rail at its own compression fitting.
  along(2, chrome, [[-149, 7], [-143, 7], [-142, 9], [-133, 9], [-132, 5]], 13, 0, 6);
  along(2, bronze, [[-133, 6], [-129, 6]], 13, 0, 18);
  hose(2, chrome, [[-130, 13, 0], [-118, 14, 0], [-109, 23, -2], [-104, 41, -7],
    [-92, 46, -8], [-14, 46, -8], [5, 48, -5], [24, 54, 7], [37, 52, 8], [45, 42, 6],
    [46, 24, 4], [46, 13, 4]], 3.65, 16);
  upright(2, alloy, 46, 4, [[7, 9], [15, 9], [17, 6]]);
  upright(2, steel, 46, 4, [[16, 8.2], [23, 8.2]], 6);
  upright(2, chrome, 46, 4, [[23, 5], [27, 5]], 20);
  along(2, polymer, [[-61, 5], [-51, 5]], 46, -8, 20);
  box(2, alloy, [-56, 39, -10], [5, 11, 5]);

  along(6, chrome, [[123, 8], [127, 8], [128, 11], [139, 11], [141, 8]], 0, 0, 6);
  along(6, brass, [[141, 7], [144, 8], [147, 8]]);
  along(6, polymer, [[146, 8], [148, 10], [156, 10], [159, 8]]);
  box(6, polymer, [164, 1, 0], [19, 15, 17]);
  box(6, amber, [174, 1, 0], [9, 13, 15]);
  box(6, rubber, [178, 1, 0], [2, 10, 11]);
  box(6, polymer, [165, 9, 0], [9, 3, 8]);

  return [
    ["Direct injection rail", [17, 6, 8], .1, .85],
    ["Mounting tabs", [68, 28, 6], .37, -.95],
    ["High-pressure fuel pipe", [-32, 46, -7], -.18, -.95],
    ["Fuel injectors", [-96, -42, 8], -.42, .95],
    ["High-pressure pump", [-166, 6, 26], -.92, .58],
    ["Fuel control valve", [-168, 51, 7], -.82, -.78],
    ["Rail pressure sensor", [163, 2, 8], .96, -.55],
  ];
}

// Keep a depth buffer for the tubing, springs and open bores. A painter's
// sort would reverse their crossings as soon as the user turns the assembly.
function drawTriangle(frame, a, b, c) {
  if (a.y > b.y) [a, b] = [b, a];
  if (b.y > c.y) [b, c] = [c, b];
  if (a.y > b.y) [a, b] = [b, a];
  const { width, height, depth, color, parts } = frame;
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
    depth: new Float32Array(size), parts: new Uint8Array(size), color: new Uint8ClampedArray(size * 3),
  };
}

// Resolve silhouettes, occlusion edges and fine detail at the actual display
// pixel ratio. A standard-resolution canvas takes four samples per pixel.
function resolve(frame, scale, selected, ratio) {
  const { image, width, depth, color, samples, parts } = frame;
  const data = image.data;
  const stroke = Math.max(1, Math.round(.72 * ratio));
  const vertical = stroke * width;
  const threshold = Math.max(1.7, 2.8 * stroke / scale);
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
          const left = depth[p - stroke], right = depth[p + stroke];
          const top = depth[p - vertical], bottom = depth[p + vertical];
          const edge = Math.min(left, right, top, bottom) < z - threshold;
          const contact = Math.max(left, right, top, bottom) > z + threshold;
          const accent = parts[p] === selected;
          let shade = 1;
          if (edge) shade = accent ? .79 : .55;
          else if (contact) shade = .71;
          const i = p * 3;
          r += color[i] * shade;
          g += color[i + 1] * shade;
          b += color[i + 2] * shade;
          covered++;
        }
      }
      if (covered) {
        data[offset] = r / covered;
        data[offset + 1] = g / covered;
        data[offset + 2] = b / covered;
      }
      data[offset + 3] = covered * 255 / (samples * samples);
      offset += 4;
    }
  }
}

function light(vertex, nx, ny, nz, selected) {
  const { material, part } = vertex;
  // Key light, cool fill and two reflected strips on turned surfaces.
  const gloss = material[3];
  const key = Math.max(0, -.51 * nx + .72 * ny + .47 * nz);
  const reflection = 2 * nz * (nx * .74 + ny * .28 + nz * .6) - .6;
  const strip = Math.max(0, 1 - 5 * Math.abs(reflection + .52));
  const rim = Math.max(0, 1 - 8 * Math.abs(reflection - .59));
  const sparkle = Math.pow(Math.max(0, -.31 * nx + .4 * ny + .86 * nz), 21);
  const shade = .62 + key * .44 + .1 * ny - .12 * gloss;
  const shine = (32 + gloss * 86) * sparkle + gloss * (98 * strip + 76 * rim);
  vertex.r = material[0] * shade + shine;
  vertex.g = material[1] * shade + shine + 2;
  vertex.b = material[2] * shade + shine + (1 - key) * 7;
  if (part === selected) {
    vertex.r *= .45;
    vertex.g = vertex.g * .61 + 56;
    vertex.b = vertex.b * .68 + 118;
  }
}

function camera(yaw, pitch, roll) {
  const cy = Math.cos(yaw), sy = Math.sin(yaw);
  const cp = Math.cos(pitch), sp = Math.sin(pitch);
  const cr = Math.cos(roll), sr = Math.sin(roll);
  const right = [cy, 0, -sy], up = [-sy * sp, cp, -cy * sp];
  return [
    add(mul(right, cr), mul(up, -sr)),
    add(mul(up, cr), mul(right, sr)),
    [sy * cp, sp, cy * cp],
  ];
}

const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];

function project(vertices, view, selected) {
  const [right, up, forward] = view;
  let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
  for (const v of vertices) {
    v.x = dot(v.p, right);
    v.y = -dot(v.p, up);
    v.z = dot(v.p, forward);
    x0 = Math.min(x0, v.x);
    x1 = Math.max(x1, v.x);
    y0 = Math.min(y0, v.y);
    y1 = Math.max(y1, v.y);
    light(v, dot(v.n, right), dot(v.n, up), dot(v.n, forward), selected);
  }
  return { x: (x0 + x1) / 2, y: (y0 + y1) / 2, width: x1 - x0, height: y1 - y0 };
}

function placePins(labels, mesh, view, bounds, width, height, scale, ratio, radius, rail) {
  const edge = radius + 6, span = rail ? width : height;
  const pins = labels.map(([, p, dx, dy], index) => {
    const horizontal = view[0][0] < 0 ? -dx : dx;
    const x = width / 2 + (dot(p, view[0]) - bounds.x) * scale;
    const y = height / 2 + (-dot(p, view[1]) - bounds.y) * scale;
    return {
      index, x, y, side: Math.sign(rail ? dy : horizontal),
      along: rail ? x + horizontal * radius * 2.5 : y + dy * radius * 2.5,
    };
  });
  for (const side of [-1, 1]) {
    const list = pins.filter(pin => pin.side === side).sort((a, b) => a.along - b.along);
    const gap = Math.min(radius * 3.3, (span - 2 * edge) / Math.max(1, list.length - 1));
    let low = edge;
    for (const [i, pin] of list.entries()) {
      const high = span - edge - gap * (list.length - 1 - i);
      pin.along = Math.max(low, Math.min(high, pin.along));
      low = pin.along + gap;
      // Find the local silhouette rather than putting every marker on a
      // fixed rail. This also keeps the leaders clear at oblique angles.
      let outside = (rail ? pin.y : pin.x) * side;
      for (const v of mesh.vertices) {
        if (Math.abs((rail ? v.x : v.y) / ratio - pin.along) < radius * 2)
          outside = Math.max(outside, (rail ? v.y : v.x) / ratio * side);
      }
      const across = Math.min((rail ? height : width) - edge, Math.max(edge, side * (outside + radius * 2.65)));
      pin.center = rail ? [pin.along, across] : [across, pin.along];
    }
  }
  // At high zoom two opposing leaders can reach the same corner. Keep
  // their hit areas separate without changing the order along either side.
  const axis = rail ? 1 : 0;
  const gap = radius * 3.3;
  const limit = (rail ? height : width) - edge;
  for (const a of pins.filter(pin => pin.side < 0)) {
    for (const b of pins.filter(pin => pin.side > 0)) {
      if (Math.hypot(a.center[0] - b.center[0], a.center[1] - b.center[1]) >= gap) continue;
      const lo = Math.max(edge, Math.min(limit - gap, (a.center[axis] + b.center[axis] - gap) / 2));
      a.center[axis] = lo;
      b.center[axis] = lo + gap;
    }
  }
  return pins;
}

function drawPins(ctx, pins, selected, radius) {
  const circle = (x, y, r, fill) => {
    ctx.beginPath();
    ctx.arc(x, y, r, 0, TAU);
    ctx.fillStyle = fill;
    ctx.fill();
  };
  ctx.lineCap = "round";
  for (const pin of pins) {
    const [x, y] = pin.center;
    ctx.beginPath();
    ctx.moveTo(pin.x, pin.y);
    ctx.lineTo(x, y);
    ctx.strokeStyle = "rgba(255,255,255,.96)";
    ctx.lineWidth = pin.index === selected ? 4.3 : 3.1;
    ctx.stroke();
    ctx.strokeStyle = pin.index === selected ? "#0053ce" : "#3878cd";
    ctx.lineWidth = pin.index === selected ? 2.2 : 1.2;
    ctx.stroke();
    circle(pin.x, pin.y, 3.5, "white");
    circle(pin.x, pin.y, 2.2, "#2065bf");
  }
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.font = "bold " + Math.round(radius * 1.1) + "px Inter, sans-serif";
  for (const pin of pins) {
    const [x, y] = pin.center;
    const active = pin.index === selected;
    if (active) circle(x, y, radius + 5, "rgba(31,109,244,.2)");
    circle(x, y + 1, radius + 2.3, "rgba(11,40,90,.17)");
    circle(x, y, radius + 1.9, "white");
    circle(x, y, radius, active ? "#103d91" : "#1964d4");
    ctx.fillStyle = "white";
    ctx.fillText(String(pin.index + 1), x, y + .7);
  }
}

export function createPartModel(kind) {
  if (kind !== "rail" && kind !== "pump") throw new RangeError("Unknown part model");
  const rail = kind === "rail";
  const mesh = geometry();
  const labels = rail ? railMesh(mesh) : pumpMesh(mesh);
  let frame;

  function draw(ctx, { width, height, yaw = 0, pitch = 0, zoom = 1, selected = -1, labels: showLabels = true }) {
    if (!(width > 0 && height > 0)) return [];
    const dpr = ctx.getTransform().a;
    const samples = dpr < 1.5 && width * height < 550000 ? 2 : 1;
    const ratio = dpr * samples;
    const w = ctx.canvas.width, h = ctx.canvas.height;
    if (!frame || frame.image.width !== w || frame.image.height !== h || frame.samples !== samples)
      frame = newFrame(ctx, w, h, samples);
    const radius = Math.max(10, Math.min(13, Math.min(width, height) * .038));
    const margin = showLabels ? radius * 3.65 : 12;
    const roll = rail ? -Math.max(.12, Math.min(.49, .87 - .47 * width / height)) : 0;
    const view = camera(yaw + (rail ? .39 : .29), pitch + (rail ? .36 : .4), roll);
    const bounds = project(mesh.vertices, view, selected);
    const scale = zoom * Math.max(.01, Math.min(
      (width - 2 * (rail ? 18 : margin)) / bounds.width,
      (height - 2 * (rail ? margin : 18)) / bounds.height,
    ));
    for (const v of mesh.vertices) {
      v.x = ratio * (width / 2 + (v.x - bounds.x) * scale);
      v.y = ratio * (height / 2 + (v.y - bounds.y) * scale);
    }
    frame.depth.fill(-Infinity);
    for (let i = 0; i < mesh.faces.length; i += 3) {
      drawTriangle(frame, mesh.vertices[mesh.faces[i]], mesh.vertices[mesh.faces[i + 1]], mesh.vertices[mesh.faces[i + 2]]);
    }
    resolve(frame, scale * ratio, selected, ratio);
    ctx.putImageData(frame.image, 0, 0);
    ctx.save();
    ctx.globalCompositeOperation = "destination-over";
    ctx.translate(width / 2, height / 2 + bounds.height * scale / 2);
    ctx.scale(bounds.width * scale * .49, bounds.height * scale * .057);
    const shade = ctx.createRadialGradient(0, 0, 0, 0, 0, 1);
    shade.addColorStop(0, "rgba(38,56,80,.17)");
    shade.addColorStop(1, "rgba(38,56,80,0)");
    ctx.fillStyle = shade;
    ctx.fillRect(-1, -1, 2, 2);
    ctx.restore();
    if (!showLabels) return [];
    const pins = placePins(labels, mesh, view, bounds, width, height, scale, ratio, radius, rail);
    ctx.save();
    drawPins(ctx, pins, selected, radius);
    ctx.restore();
    return pins.map(pin => pin.center);
  }
  return { parts: labels.map(([name]) => name), draw };
}
