import { alloy, amber, bronze, chrome, polymer, rubber, slate, steel } from "./part-geometry.mjs";

const injectorPositions = [-2.45, -1.05, .35, 1.75];
const railHeight = .85;
const socketDepth = .22;
const cast = [175, 185, 197, .35];
const bronzeShadow = [125, 107, 88, .32];
const bronzeRim = [189, 169, 147, .43];

function manifold(mesh) {
  const rail = mesh.group([0, railHeight, 0]);
  rail.lathe(0, alloy, [0, 0, 0], [1, 0, 0], [
    [-3.345, .24], [2.8, .25], [2.8, .28], [3.08, .28], [3.08, .16], [3.02, .16],
  ]);
  rail.sphere(0, alloy, [-3.34, 0, 0], .24);
  rail.shaft(0, slate, [3.02, 0, 0], [3.04, 0, 0], .16);

  for (const x of injectorPositions) {
    rail.box(0, alloy, [x, -.14, socketDepth], [.86, .24, .48]);
    rail.upright(0, cast, x, socketDepth, [[-.42, .22], [-.18, .24]]);
    for (const bolt of [x - .26, x + .26]) {
      rail.upright(0, chrome, bolt, .26, [[-.025, .095], [.005, .095]], 16);
      rail.upright(0, cast, bolt, .26, [[0, .06], [.12, .06]], 6);
    }
  }
  for (const x of [-1.78, 2.52]) {
    rail.upright(0, cast, x, .26, [[-.96, .11], [-.08, .18]]);
    rail.upright(0, steel, x, .26, [[-1.31, .05], [-.93, .055]], 12);
  }
  rail.upright(0, cast, .55, .02, [[.18, .14], [.30, .11]]);
  rail.upright(0, slate, .55, .02, [[.26, .05], [.50, .05]], 12);

  // The supply line leaves the angled hex union and curves behind the rail.
  const union = rail.group([-.08, .22, -.22], [-.65, 0, 0]);
  union.upright(0, chrome, 0, 0, [[-.15, .22], [.15, .22]], 6);
  rail.hose(0, chrome, [
    [-.08, .32, -.32], [-.06, .62, -.78], [.45, .68, -1.62],
    [1.15, .60, -2.25], [1.68, .52, -2.52],
  ], .068, 12);
  return rail.point([-.75, .22, .05]);
}

function injector(mesh, x) {
  const body = mesh.group([x, .48, socketDepth]);
  body.upright(4, alloy, 0, 0, [[-.05, .19], [.13, .17]]);
  body.upright(4, bronzeRim, 0, 0, [[-.145, .26], [-.055, .28]]);
  body.upright(4, bronze, 0, 0, [[-.86, .22], [-.14, .21]]);
  body.upright(4, bronzeRim, 0, 0, [[-1.6, .20], [-.84, .24]]);
  body.torus(4, bronzeShadow, [0, -.88, 0], .225, .025);
  body.upright(4, bronzeShadow, 0, 0, [[-1.80, .1], [-1.60, .19]]);
  body.upright(4, [143, 126, 107, .35], 0, 0, [[-2.30, .072], [-1.80, .088]]);
  const tip = [0, -2.18, 0];
  body.torus(4, chrome, tip, .082, .016);

  // The plug tower sits beside the barrel on a thin, angled support.
  body.prism(4, bronzeShadow, [[-.16, -.9], [-.14, -.72], [-.32, -.26], [-.54, -.32]], 0, .16);
  const tower = body.group([-.44, -.05, .08], [0, 0, .08]);
  tower.box(4, bronze, [0, 0, 0], [.22, .72, .24]);
  tower.box(4, rubber, [0, .37, 0], [.16, .08, .18]);
  return body.point(tip);
}

function pressureSensor(mesh) {
  const sensor = mesh.group([-3.28, .96, -.08], [-.55, .22, .52]);
  sensor.upright(5, chrome, 0, 0, [[-.03, .15], [.23, .13]]);
  sensor.upright(5, steel, 0, 0, [[.20, .24], [.40, .24]], 6);
  sensor.upright(5, slate, 0, 0, [[.37, .22], [.63, .20]]);
  sensor.box(6, amber, [0, .84, 0], [.42, .44, .34]);
  sensor.box(6, amber, [0, .86, .18], [.46, .12, .10]);
  sensor.box(6, rubber, [0, 1.06, 0], [.32, .06, .22]);
  return { nut: sensor.point([0, .30, 0]), plug: sensor.point([0, .84, 0]) };
}

function pressurePump(mesh) {
  const pump = mesh.group([2.12, 1.48, -2.55], [.14, -.22, -.26]);
  pump.upright(3, alloy, 0, 0, [[-.16, .58], [.72, .56]]);
  pump.upright(3, alloy, 0, 0, [[.72, .56], [.93, .48]]);
  pump.lathe(3, chrome, [0, .20, .08], [1, 0, 0], [[.47, .16], [.89, .14]]);

  const flange = pump.group([0, -.14, 0], [Math.PI / 2, 0, 0]);
  const outline = Array.from({ length: 40 }, (_, i) => {
    const angle = i * Math.PI / 20;
    return [1.18 * Math.cos(angle), .53 * Math.sin(angle)];
  });
  flange.prism(3, cast, outline, 0, .11);
  for (const x of [-.86, .86]) {
    pump.upright(3, steel, x, 0, [[-.48, .065], [.04, .065]], 12);
    pump.upright(3, alloy, x, 0, [[.01, .11], [.11, .11]], 6);
  }
  pump.upright(3, steel, 0, 0, [[-.48, .32], [-.24, .38]]);
  pump.spring(3, steel, 0, 0, -.44, -1.02, 5, .23, .036);
  pump.upright(3, slate, 0, 0, [[-1.08, .26], [-1, .28]]);

  // The valve and its two-pin plug follow both the pump tilt and their own mounting angles.
  const valve = pump.group([-.42, .36, .42], [.15, -.58, .08]);
  valve.lathe(2, slate, [0, 0, 0], [0, 0, 1], [[-.11, .35], [.11, .32]]);
  valve.lathe(2, polymer, [0, 0, 0], [0, 0, 1], [[.02, .31], [.54, .30]]);
  valve.lathe(2, slate, [0, 0, 0], [0, 0, 1], [[.51, .14], [.59, .12]]);
  const plug = valve.group([-.46, .06, .22], [0, .25, .15]);
  plug.box(2, polymer, [.14, 0, 0], [.24, .22, .24]);
  plug.box(1, amber, [-.14, 0, 0], [.42, .28, .26]);
  return {
    cap: pump.point([0, .82, 0]),
    valve: valve.point([0, 0, .28]),
    plug: plug.point([-.14, 0, 0]),
  };
}

export function railMesh(mesh) {
  const rail = manifold(mesh);
  const tips = injectorPositions.map(x => injector(mesh, x));
  const sensor = pressureSensor(mesh);
  const pump = pressurePump(mesh);
  return [
    { name: "Direct rail", description: "Distributes pressurized fuel to all four injectors.",
      anchors: [rail], offset: [0, -92] },
    { name: "2-pin plug connection", description: "Connects the quantity control valve to the engine wiring.",
      anchors: [pump.plug], offset: [-4, -96] },
    { name: "Quantity control valve", description: "Regulates the fuel entering the high-pressure pump.",
      anchors: [pump.valve], offset: [4, -102] },
    { name: "High pressure pump", description: "Raises fuel pressure and supplies the rail through the curved pipe.",
      anchors: [pump.cap], offset: [8, -92] },
    { name: "Solenoid valve injectors", description: "Each solenoid opens its injector to spray fuel into a cylinder.",
      anchors: tips, offset: [-85, 0] },
    { name: "Rail pressure sensor", description: "Measures fuel pressure in the rail.",
      anchors: [sensor.nut], offset: [-75, 2] },
    { name: "3-pin plug connection", description: "Connects the pressure sensor to the engine wiring.",
      anchors: [sensor.plug], offset: [-70, -12] },
  ];
}
