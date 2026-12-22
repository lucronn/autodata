// Local coordinates are illustrative model units. Materials are sRGB plus gloss.
export const alloy = [189, 197, 207, .46];
export const chrome = [196, 205, 216, .8];
export const steel = [108, 119, 135, .5];
export const polymer = [66, 77, 94, .15];
export const rubber = [32, 40, 54, .04];
export const ivory = [223, 229, 236, .18];
export const bronze = [182, 159, 135, .35];
export const brass = [225, 171, 92, .62];
export const blue = [59, 130, 196, .18];
export const amber = [246, 178, 54, .16];
export const slate = [81, 96, 117, .24];

const TAU = Math.PI * 2;
const add = (a, b) => a.map((v, i) => v + b[i]);
const sub = (a, b) => a.map((v, i) => v - b[i]);
const mul = (a, scale) => a.map(v => v * scale);
const unit = a => mul(a, 1 / Math.hypot(...a));
const cross = ([x, y, z], [u, v, w]) => [y * w - z * v, z * u - x * w, x * v - y * u];

// Compose local XYZ rotations once per group, including the anchors used by the index.
function axes([a, b, c]) {
  const x = Math.cos(a), y = Math.cos(b), z = Math.cos(c);
  const u = Math.sin(a), v = Math.sin(b), w = Math.sin(c);
  return [
    [y * z, x * w + u * v * z, u * w - x * v * z],
    [-y * w, x * z - u * v * w, u * z + x * v * w],
    [v, -u * y, x * y],
  ];
}

export function geometry() {
  const vertices = [], faces = [];
  let surface = 0;
  function coordinates(origin, [right, up, front]) {
    function vector([x, y, z]) {
      return [0, 1, 2].map(i => right[i] * x + up[i] * y + front[i] * z);
    }
    const point = p => add(origin, vector(p));
    function group(center, angles = [0, 0, 0]) {
      return coordinates(point(center), axes(angles).map(vector));
    }
    function vertex(p, n, part, material) {
      vertices.push({ p: point(p), n: vector(n), part, material, surface, x: 0, y: 0, z: 0, r: 0, g: 0, b: 0, key: 0 });
      return vertices.length - 1;
    }
    function close(points, normal, part, material, crease = true) {
      if (crease) surface++;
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
    // Adjacent shoulders get their own normals and technical edges, but no
    // outlines on the interior triangulation of a curved surface.
    function lathe(part, material, origin, axis, profile, count = 36) {
      const radial = spokes(axis, count);
      const hollow = profile[0][0] === profile.at(-1)[0] && profile[0][1] === profile.at(-1)[1];
      let previous;
      for (let i = 0; i < profile.length; i++) {
        const [distance, radius] = profile[i];
        const center = add(origin, mul(axis, distance));
        const ring = radial.map((n, j) => {
          const r = typeof radius === "function" ? radius(j * TAU / count) : radius;
          return add(center, mul(n, r));
        });
        if (previous) {
          const [prevDistance] = profile[i - 1];
          const normals = radial.map((n, j) => {
            const slope = sub(ring[j], previous[j]);
            const dr = slope[0] * n[0] + slope[1] * n[1] + slope[2] * n[2];
            return unit(add(mul(n, distance - prevDistance), mul(axis, -dr)));
          });
          if (count <= 8) {
            for (let j = 0; j < count; j++) {
              const k = (j + 1) % count;
              close([previous[j], ring[j], ring[k], previous[k]], unit(add(normals[j], normals[k])), part, material);
            }
          } else {
            surface++;
            strip(previous.map((p, j) => vertex(p, normals[j], part, material)),
              ring.map((p, j) => vertex(p, normals[j], part, material)));
          }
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
    function prism(part, material, outline, back, front) {
      const a = outline.map(([x, y]) => [x, y, back]);
      const b = outline.map(([x, y]) => [x, y, front]);
      close(a, [0, 0, -1], part, material);
      close(b, [0, 0, 1], part, material);
      const center = mul(a.reduce(add), 1 / a.length);
      let previous;
      for (let j = 0; j < a.length; j++) {
        const k = (j + 1) % a.length;
        const [x, y] = sub(a[k], a[j]);
        const n = unit([y, -x, 0]);
        const d = sub(a[j], center);
        const outward = n[0] * d[0] + n[1] * d[1] > 0;
        const normal = outward ? n : mul(n, -1);
        const crease = !previous || previous[0] * normal[0] + previous[1] * normal[1] < .94;
        close([a[j], b[j], b[k], a[k]], normal, part, material, crease);
        previous = normal;
      }
    }
    function box(part, material, center, [width, height, depth], rotation = 0) {
      const x = width / 2, y = height / 2;
      group(center, [0, rotation, 0]).prism(part, material,
        [[-x, -y], [x, -y], [x, y], [-x, y]], -depth / 2, depth / 2);
    }
    function sphere(part, material, center, radius) {
      const radial = spokes([0, 1, 0], 32);
      surface++;
      let previous;
      for (let j = 0; j <= 20; j++) {
        const a = Math.PI * (j / 20 - .5);
        const ring = radial.map(r => {
          const n = [r[0] * Math.cos(a), Math.sin(a), r[2] * Math.cos(a)];
          return vertex(add(center, mul(n, radius)), n, part, material);
        });
        if (previous) strip(previous, ring);
        previous = ring;
      }
    }
    function torus(part, material, center, radius, wire) {
      const radial = spokes([0, 1, 0], 48);
      surface++;
      let previous;
      for (let j = 0; j <= 10; j++) {
        const a = TAU * j / 10;
        const ring = radial.map(r => {
          const n = [r[0] * Math.cos(a), Math.sin(a), r[2] * Math.cos(a)];
          return vertex(add(add(center, mul(r, radius)), mul(n, wire)), n, part, material);
        });
        if (previous) strip(previous, ring);
        previous = ring;
      }
    }
    // Parallel transport keeps the section of a hose smooth around bends.
    function tube(part, material, path, radius, count = 10, ribs = 0) {
      surface++;
      let prior, u;
      for (let i = 0; i < path.length; i++) {
        const tangent = unit(sub(path[Math.min(i + 1, path.length - 1)], path[Math.max(0, i - 1)]));
        const v = unit(cross(tangent, u || spokes(tangent, 1)[0]));
        u = cross(v, tangent);
        const phase = TAU * ribs * i / (path.length - 1);
        const r = ribs ? radius * (1 + .13 * Math.cos(phase)) : radius;
        const ring = Array.from({ length: count }, (_, j) => {
          const n = add(mul(u, Math.cos(j * TAU / count)), mul(v, Math.sin(j * TAU / count)));
          const normal = ribs ? unit(add(n, mul(tangent, .68 * Math.sin(phase)))) : n;
          return vertex(add(path[i], mul(n, r)), normal, part, material);
        });
        if (prior) strip(prior, ring);
        prior = ring;
      }
    }
    function hose(part, material, points, radius, count, ribs = 0) {
      const path = [];
      const steps = Math.max(8, Math.ceil(5 * ribs / (points.length - 1)));
      for (let i = 1; i < points.length; i++) {
        const a = points[i - 2] || points[0], b = points[i - 1], c = points[i], d = points[i + 1] || c;
        for (let j = 0; j < steps; j++) {
          const t = j / steps;
          path.push(b.map((v, k) => v + .5 * t * (c[k] - a[k] + t * (2 * a[k] - 5 * v + 4 * c[k] - d[k]
            + t * (3 * (v - c[k]) + d[k] - a[k])))));
        }
      }
      tube(part, material, [...path, points.at(-1)], radius, count, ribs);
    }
    function spring(part, material, x, z, start, end, turns, radius, wire) {
      const n = turns * 20;
      tube(part, material, Array.from({ length: n + 1 }, (_, i) =>
        [x + radius * Math.cos(i * TAU / 20), start + (end - start) * i / n, z + radius * Math.sin(i * TAU / 20)]), wire, 8);
    }
    return { group, point, box, lathe, shaft, upright, prism, sphere, torus, hose, spring };
  }
  return { vertices, faces, ...coordinates([0, 0, 0], axes([0, 0, 0])) };
}
