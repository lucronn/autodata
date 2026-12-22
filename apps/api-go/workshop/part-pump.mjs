import { alloy, blue, chrome, ivory, polymer, rubber, slate, steel } from "./part-geometry.mjs";

const TAU = Math.PI * 2;

function socket(plate, part, center, angle, columns, rows) {
  const plug = plate.group(center, [0, angle, 0]);
  const width = rows === 1 ? .46 : .56;
  const depth = rows === 1 ? .34 : .4;
  plug.box(part, blue, [0, 0, 0], [width, .3, depth]);
  plug.box(part, rubber, [0, .16, 0], [width - .06, .035, depth - .06]);
  for (const side of [-1, 1]) {
    plug.box(part, blue, [side * (width - .04) / 2, .18, 0], [.055, .1, depth]);
    plug.box(part, blue, [0, .18, side * (depth - .04) / 2], [width, .1, .055]);
  }
  if (rows === 2) plug.box(part, [48, 99, 180, .2], [0, .02, .22], [.14, .28, .08]);
  for (let i = 0; i < columns; i++) {
    for (let j = 0; j < rows; j++) {
      const x = (i - (columns - 1) / 2) * (rows === 1 ? .06 : .1);
      plug.upright(part, ivory, x, (j - (rows - 1) / 2) * .12, [[.175, .016], [.24, .016]], 10);
    }
  }
  return plug.point([0, .12, 0]);
}

function flange(mesh) {
  const plate = mesh.group([.95, 1.72, -.05], [.68, -.18, -.52]);
  plate.upright(0, chrome, 0, 0, [[-.08, 1.24], [-.08, 1.6], [-.06, 1.62], [.08, 1.62],
    [.1, 1.6], [.1, 1.24], [-.08, 1.24]], 64);
  plate.upright(0, ivory, 0, 0, [[-.13, 1.22], [.03, 1.25]], 48);
  plate.torus(0, alloy, [0, .035, 0], 1.12, .045);
  plate.upright(0, steel, .05, .15, [[-.53, .58], [-.11, .68]]);
  for (let i = 0; i < 10; i++) {
    const a = i * TAU / 10;
    plate.box(0, alloy, [1.6 * Math.cos(a), .005, 1.6 * Math.sin(a)], [.15, .16, .3], -a);
  }
  for (let i = 0; i < 8; i++) {
    const a = i * TAU / 8 + .2;
    plate.box(0, [126, 141, 163, .4], [1.44 * Math.cos(a), .105, 1.44 * Math.sin(a)], [.28, .025, .09], -a);
    plate.box(0, alloy, [.88 * Math.cos(a), .04, .88 * Math.sin(a)], [.4, .05, .055], -a);
  }

  const smallPlug = socket(plate, 1, [-.56, .18, -.15], .35, 5, 1);
  const detector = plate.group([-.08, .24, -.22], [0, .32, 0]);
  detector.box(2, polymer, [0, 0, 0], [.56, .44, .62]);
  detector.box(2, [52, 58, 69, .15], [.02, .27, -.02], [.42, .14, .46]);
  detector.shaft(2, slate, [.05, .05, .24], [.05, .05, .46], .145);
  const largePlug = socket(plate, 3, [.48, .17, .28], -.35, 4, 2);
  return { smallPlug, largePlug, module: detector.point([0, .15, .18]) };
}

function reservoir(mesh) {
  const bucket = mesh.group([-1.12, -.68, .15], [.08, .25, .07]);
  bucket.upright(0, alloy, 0, 0, [[-1.15, .94], [-1.02, 1.01], [1.04, 1.06]], 44);
  bucket.upright(0, slate, 0, 0, [[1.04, .95], [1.055, .95]]);
  bucket.torus(0, ivory, [0, 1.03, 0], 1.02, .06);
  for (let i = 0; i < 8; i++) {
    const a = i * TAU / 8;
    bucket.box(0, alloy, [1.04 * Math.cos(a), -.02, 1.04 * Math.sin(a)], [.068, 1.88, .056], -a);
  }
  bucket.upright(0, steel, .18, -.1, [[.9, .42], [1.37, .42]]);
  bucket.sphere(0, alloy, [-.08, 1.38, -.35], .46);
  bucket.sphere(0, ivory, [-.74, 1.24, .52], .45);
  bucket.torus(0, chrome, [-.74, 1.24, .52], .452, .018);
  bucket.hose(0, chrome, [[-.98, .85, .2], [-1.55, .72, .35], [-1.42, .42, .32], [-.98, .62, .18]], .028);
  bucket.box(0, steel, [1.06, -.68, .15], [.38, .48, .32]);
  return bucket.point([-.86, -.08, .57]);
}

function floatLever(mesh) {
  mesh.box(4, slate, [-2.05, -1.35, .48], [.32, .52, .34], .4);
  mesh.shaft(4, polymer, [-1.98, -1.42, .57], [-1.98, -1.42, .71], .11);
  const end = [-1.33, -2.54, .72];
  mesh.hose(4, chrome, [[-1.98, -1.42, .64], [-2.06, -1.87, .76], [-1.7, -2.24, .8], end], .032);
  mesh.sphere(4, ivory, end, .38);
  mesh.group(end, [-.3, .3, 0]).torus(4, chrome, [0, 0, 0], .382, .016);
  return end;
}

export function pumpMesh(mesh) {
  const { smallPlug, module, largePlug } = flange(mesh);
  const housing = reservoir(mesh);
  const sensor = floatLever(mesh);
  // Two formed lines and their smaller return and signal wires join the
  // tilted bulkhead to the reservoir while leaving the sockets visible.
  mesh.hose(0, steel, [[1.22, 1.2, .12], [1.18, .05, .35], [.45, -.58, .85],
    [-.48, -.45, .98], [-.98, .15, .72], [-.88, .55, .25]], .09, 12, 48);
  mesh.hose(0, slate, [[.96, 1.47, -.1], [.95, .22, .18], [.32, -.32, .68],
    [-.42, -.22, .78], [-.78, .32, .42], [-.68, .62, .05]], .074, 12, 40);
  mesh.hose(0, polymer, [[.68, 1.6, -.25], [.42, .65, -.28], [-.15, .45, -.15], [-.55, .58, -.1]], .066, 10, 26);
  mesh.hose(0, rubber, [[1.08, 1.2, .2], [1.02, .12, .48], [.35, -.45, .96],
    [-.55, -.35, 1.05], [-1.02, .22, .8], [-1.1, .48, .45]], .032);
  mesh.hose(0, polymer, [[.75, 1.42, .08], [.45, .48, .35], [-.22, .28, .48], [-.85, .45, .22]], .028);
  return [
    { name: "Electric fuel pump", description: "The pump sits inside the reservoir below the mounting flange.",
      anchors: [housing], offset: [-80, 8] },
    { name: "5-pin plug connection", description: "The smaller socket has a single row of five pins.",
      anchors: [smallPlug], offset: [-110, -14] },
    { name: "Natural vacuum leak detection (NVLD)", description: "The leak detection module sits between the two blue sockets.",
      anchors: [module], offset: [112, -28] },
    { name: "8-pin plug connection", description: "The wider socket has two rows of four pins.",
      anchors: [largePlug], offset: [110, 16] },
    { name: "Fuel level sensor", description: "The float moves the sensor arm as the fuel level changes.",
      anchors: [sensor], offset: [74, 22] },
  ];
}
