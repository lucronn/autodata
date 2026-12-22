import { alloy, blue, brass, chrome, ivory, polymer, rubber, slate, steel } from "./part-geometry.mjs";

const across = [1, 0, 0];
const towardViewer = [0, 0, 1];

export function doorMesh(mesh) {
  const drive = mesh.group([-1.05, .52, 0], [0, 0, .06]);
  drive.box(0, slate, [0, 0, 0], [.7, .44, .37]);
  drive.lathe(0, polymer, [0, .08, .09], across, [[-.42, .17], [-.34, .24], [.26, .24], [.33, .18]]);
  drive.box(0, steel, [.02, -.08, .31], [.59, .14, .06]);
  drive.box(0, slate, [.02, -.05, .35], [.4, .04, .04]);
  for (const x of [-.25, .25]) drive.box(0, steel, [x, .02, .29], [.065, .25, .065]);
  drive.lathe(0, steel, [0, 0, 0], across, [[-.54, .13], [-.45, .2], [-.37, .2], [-.34, .26], [-.29, .26]]);
  for (let i = 0; i < 6; i++) {
    const rib = drive.group([-.42, 0, 0], [i * Math.PI / 3, 0, 0]);
    rib.box(0, alloy, [0, .19, 0], [.18, .04, .045]);
  }
  for (const x of [-.23, .22]) {
    drive.box(0, steel, [x, -.22, 0], [.14, .08, .55]);
    drive.upright(0, chrome, x, .22, [[-.26, .05], [-.17, .05]], 6);
  }

  const plug = drive.group([.12, .28, -.04]);
  plug.box(1, steel, [0, 0, 0], [.27, .12, .25]);
  plug.box(1, blue, [0, .16, 0], [.2, .3, .16]);
  plug.box(1, blue, [0, .3, 0], [.24, .045, .2]);
  plug.box(1, slate, [0, .32, 0], [.17, .02, .13]);
  plug.box(1, ivory, [0, .15, .09], [.065, .18, .035]);
  for (const x of [-.046, .046]) plug.box(1, brass, [x, .34, 0], [.025, .06, .04]);

  // The folded rim and the hinge sit behind the painted face of the flap.
  const flap = mesh.group([2.36, .56, .06], [.08, .33, .14]);
  const corners = [[.63, .57], [-.63, .57], [-.63, -.57], [.63, -.57]];
  const rim = corners.flatMap(([x, y], corner) => Array.from({ length: 7 }, (_, step) => {
    const angle = (corner + step / 6) * Math.PI / 2;
    return [x + .23 * Math.cos(angle), y + .23 * Math.sin(angle)];
  }));
  flap.prism(2, polymer, rim, -.12, -.04);
  flap.prism(2, alloy, rim, -.04, .07);
  flap.prism(2, [165, 183, 206, .57], rim.map(([x, y]) => [x * .97, y * .97]), .07, .1);
  flap.box(2, steel, [-.65, 0, -.32], [.36, 1.12, .45]);
  flap.upright(2, chrome, -.81, -.52, [[-.64, .085], [.64, .085]]);
  for (const y of [-.46, .19]) flap.upright(2, alloy, -.81, -.52, [[y, .14], [y + .27, .14]]);
  for (const y of [-.41, .41]) flap.box(2, alloy, [-.46, y, -.22], [.82, .13, .2]);

  const pin = flap.point([-.81, 0, -.52]);
  const rod = [drive.point([.31, 0, 0]), [-.53, .51, 0], [-.32, .46, .02],
    [.23, .51, .04], [.53, .49, .02], [1.23, .5, -.03], pin];
  mesh.hose(3, steel, rod, .04);
  drive.lathe(3, chrome, [0, 0, 0], across, [[.31, .11], [.41, .11], [.45, .08], [.51, .08], [.51, .06], [.58, .06]]);
  mesh.hose(3, polymer, [rod.at(-2), pin], .072, 12, 5);

  const cable = [drive.point([.19, -.22, .12]), [-1.28, .2, .15], [-1.96, -.24, .14],
    [-2.38, -.61, .19], [-2.76, -1.11, .32], [-3.12, -1.45, .39]];
  mesh.hose(4, steel, cable, .022);
  const handle = mesh.group(cable.at(-1), [0, 0, -.79]);
  handle.upright(4, chrome, 0, 0, [[-.09, .06], [.13, .045]]);
  handle.upright(4, polymer, 0, 0, [[-.15, .11], [-.12, .15], [-.07, .15], [-.04, .09]]);

  return [
    { name: "Lock actuator", description: "Moves the locking rod when the vehicle locks or unlocks.",
      anchors: [drive.point([-.49, 0, .12])], offset: [-78, 0] },
    { name: "Two-pin connector", description: "Connects the actuator to the vehicle wiring.",
      anchors: [plug.point([0, .19, .08])], offset: [0, -75] },
    { name: "Filler flap", description: "Hinged cover over the fuel filler opening.",
      anchors: [flap.point([0, .32, .1])], offset: [0, -75] },
    { name: "Locking rod", description: "Transfers actuator movement to the flap lock.",
      anchors: [rod[4]], offset: [0, 75] },
    { name: "Manual release", description: "Cable for releasing the lock by hand, where fitted.",
      anchors: [cable[3]], offset: [60, 52] },
  ];
}

export function hubMesh(mesh) {
  const center = [0, 0, 0];
  // Revolved open sections keep the wheel barrel and the center bore visible
  // from both sides. Recess the spokes behind the hub's machined face.
  const wheel = -1; // Context only. The callout identifies the hub.
  mesh.lathe(wheel, polymer, center, towardViewer, [[-.8, 2.52], [-.72, 2.75], [-.53, 2.9],
    [-.35, 2.9], [-.33, 2.84], [-.27, 2.84], [-.25, 2.9], [.1, 2.9], [.12, 2.84],
    [.18, 2.84], [.2, 2.9], [.36, 2.9], [.58, 2.75], [.65, 2.43], [.6, 2.26], [-.8, 2.26], [-.8, 2.52]], 72);
  mesh.lathe(wheel, alloy, center, towardViewer, [[-.78, 2.31], [.47, 2.31], [.53, 2.38],
    [.67, 2.38], [.69, 2.31], [.65, 2.27], [.65, 2.22], [.46, 2.13], [-.78, 2.13], [-.78, 2.31]], 72);
  mesh.lathe(0, steel, center, towardViewer, [[-.9, .73], [-.31, .73], [-.18, 1.1],
    [.55, 1.1], [.62, 1.03], [.62, .42], [-.9, .42], [-.9, .73]], 48);
  mesh.lathe(0, chrome, center, towardViewer, [[.61, .49], [.85, .49], [.91, .43],
    [.91, .36], [.6, .36], [.61, .49]], 48);
  for (let i = 0; i < 5; i++) {
    const angle = (2 * i + 1) * Math.PI / 5;
    const spoke = mesh.group(center, [0, 0, angle]);
    spoke.prism(wheel, alloy, [[.74, -.24], [2.19, -.49], [2.19, .49], [.74, .24]], -.22, .36);
    spoke.prism(wheel, ivory, [[1.02, -.19], [2.14, -.37], [2.14, .37], [1.02, .19]], .36, .4);
    spoke.lathe(0, rubber, [.77, 0, 0], towardViewer, [[.61, .17], [.63, .17]], 20);
    spoke.lathe(0, alloy, [.77, 0, 0], towardViewer, [[.63, .14], [.77, .14], [.8, .11]], 6);
    const gap = spoke.group(center, [0, 0, Math.PI / 5]);
    gap.lathe(0, slate, [.77, 0, 0], towardViewer, [[.61, .19], [.63, .17]], 20);
  }
  return [{ name: "Wheel hub", description: "The raised center locates the wheel on the hub flange.",
    anchors: [[-.45, 0, .84]], offset: [-92, -18] }];
}

export function oilPumpMesh(mesh) {
  // Casting viewed from underneath, with the fasteners separated along
  // their mounting axes. Only three bolts carry individual callouts.
  const housing = 3;
  const cover = mesh.group([0, 0, 0], [-Math.PI / 2, 0, 0]);
  const outline = [[-2.49, -.79], [-2.16, -1.06], [.69, -1.06], [1.21, -.71],
    [1.21, .7], [.73, 1.1], [-2.13, 1.1], [-2.49, .81]];
  cover.prism(housing, steel, outline, .54, 1.12);
  cover.prism(housing, slate, outline, 1.12, 1.17);
  cover.prism(housing, alloy, outline, 1.17, 1.3);
  mesh.box(housing, alloy, [1.72, .85, 0], [1.68, 1, 1.45]);
  for (const z of [-.46, .46]) {
    mesh.lathe(housing, steel, [1.1, .71, z], across, [[-.15, .46], [1.38, .46],
      [1.44, .4], [1.44, .26], [1.55, .26], [1.55, .18], [1, .18], [1, .31]], 24);
    mesh.box(housing, chrome, [1.87, .42, z], [1.26, .21, .12]);
  }
  // Side cover, surrounding web and the open mouth of a cast passage.
  const plate = mesh.group([1.77, .79, .8]);
  plate.prism(housing, alloy, [[-.7, -.35], [.63, -.35], [.78, -.17], [.78, .34],
    [.58, .53], [-.7, .53]], -.14, .16);
  plate.lathe(housing, chrome, [.28, .18, 0], towardViewer,
    [[.15, .25], [.31, .25], [.33, .22], [.33, .16], [.15, .16], [.15, .25]], 24);
  plate.lathe(housing, polymer, [.28, .18, 0], towardViewer, [[.16, .16], [.17, .16]], 24);
  for (const x of [-.59, .62]) {
    for (const y of [-.18, .31]) {
      plate.lathe(housing, steel, [x, y, 0], towardViewer, [[.16, .08], [.23, .08]], 6);
    }
  }
  for (const x of [-.45, -.23]) plate.box(housing, alloy, [x, .07, .18], [.06, .9, .18]);
  mesh.upright(housing, alloy, -1.08, -.11, [[.18, .45], [.27, .57], [.48, .57], [.55, .64]]);
  mesh.upright(housing, steel, -1.08, -.11, [[.13, .29], [.18, .33], [.21, .33]]);
  mesh.upright(housing, alloy, -.14, .75, [[-.21, .12], [-.21, .16],
    [.51, .21], [.56, .23], [.56, .12], [-.21, .12]]);
  for (const x of [-1.82, .33, 1.28]) {
    mesh.box(housing, alloy, [x, .53, 0], [.12, .28, 1.58]);
  }

  const red = [209, 53, 47, .34];
  const bolts = [
    [-2.23, -.73, .68, 0], [-1.28, .87, 1.3, 1], [.79, .89, 1, 2],
    [-1.95, .87, .68, housing], [-1.67, -.82, .68, housing], [.38, -.91, .68, housing],
    [.9, -.73, .68, housing], [.67, .32, .68, housing],
  ];
  const anchors = [];
  for (const [x, z, length, part] of bolts) {
    mesh.upright(housing, alloy, x, z, [[.29, .09], [.29, .17], [.55, .2],
      [.57, .09], [.29, .09]], 16);
    for (let i = 0; i < 5; i++) {
      const y = .25 - i * .17;
      mesh.shaft(part, steel, [x, y, z], [x, y - .09, z], .011, 6);
    }
    const y = -.6 - length;
    mesh.upright(part, red, x, z, [[y, .066], [-.63, .066], [-.6, .048]], 12);
    mesh.upright(part, red, x, z, [[y - .05, .15], [y, .15]], 16);
    mesh.upright(part, red, x, z, [[y - .16, .1], [y - .14, .125], [y - .05, .125]], 6);
    anchors.push([x, y - .15, z]);
  }
  return [
    { name: "Outer bolt", description: "Fastener at the outer corner of the pump cover.",
      anchors: [anchors[0]], offset: [-72, 10] },
    { name: "Long bolt", description: "Longer fastener shown near the center of the cover.",
      anchors: [anchors[1]], offset: [-65, 56] },
    { name: "Side bolt", description: "Mounting bolt beside the pump body.",
      anchors: [anchors[2]], offset: [76, 14] },
    { name: "Oil pump housing", description: "The pump body and its lower mounting face.",
      anchors: [[2.28, .71, .96]], offset: [85, -20] },
  ];
}
