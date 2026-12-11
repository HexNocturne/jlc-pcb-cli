// Read the current, open PCB. Geometry returned by primitive APIs uses mil.
const { nets, powerNets, needCam, nativePairNames = [] } = __CLI__.args;
const wanted = new Set(nets),
  rails = new Set(powerNets);
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (doc?.documentType !== 3) throw Error("请先激活目标 PCB 文档");
async function stableSource() {
  const src = await eda.sys_FileManager.getDocumentSource();
  if (typeof src !== "string" || !src.length)
    throw Error("无法核对 PCB 快照版本");
  const stable = [];
  const padNets = new Map();
  for (const line of src.split("\n")) {
    if (!/^\{"type":"(?:DOCHEAD|COMPONENT|PAD_NET)"[,}]/.test(line)) {
      stable.push(line);
      continue;
    }
    const split = line.indexOf("||");
    const header = JSON.parse(line.slice(0, split));
    const data = JSON.parse(line.slice(split + 2).trimEnd().replace(/\|$/, ""));
    if (header.type === "DOCHEAD") {
      // The editor regenerates these fields when reading the same document.
      delete data.client;
      delete data.updateTime;
      delete data.version;
    } else if (header.type === "PAD_NET") {
      // CAM export can reorder independent pad assignments and reticket them.
      if (padNets.has(header.id)) throw Error("发现重复的 PCB 焊盘网络记录");
      delete header.ticket;
      padNets.set(header.id, JSON.stringify([header, data]));
      continue;
    } else if (data.pinSwapInfo) {
      data.pinSwapInfo = Object.fromEntries(
        Object.keys(data.pinSwapInfo).sort().map((key) => [key, data.pinSwapInfo[key]]),
      );
    }
    stable.push(JSON.stringify([header, data]));
  }
  for (const id of [...padNets.keys()].sort()) stable.push(padNets.get(id));
  return stable.join("\n");
}
const before = await stableSource();
const stack = await eda.pcb_Layer.getStackup();
const nativePairs = needCam ? await eda.pcb_Drc.getAllDifferentialPairs() : [];
for (const pair of nativePairs) {
  if (nativePairNames.includes(pair.name)) {
    wanted.add(pair.positiveNet);
    wanted.add(pair.negativeNet);
  }
}
const layers = new Set(
  stack.layers.filter((l) => l.kind === "copper").map((l) => l.layerId),
);
const mm = (n) => (Number.isFinite(n) ? n * 0.0254 : null);
const point = (x, y) => [mm(x), mm(y)];
const lines = [],
  vias = [],
  unsupported = [],
  pads = [];
function addLine(o, a, b, sub) {
  lines.push({
    id: sub === undefined ? o.primitiveId : o.primitiveId + "#" + sub,
    primitiveId: o.primitiveId,
    net: o.net,
    layer: o.layer,
    a,
    b,
    widthMm: mm(o.lineWidth),
  });
}
function unmodeled(o, reason, loc) {
  unsupported.push({
    type: o.primitiveType,
    id: o.primitiveId,
    net: o.net,
    layer: o.layer,
    reason,
    x: loc?.[0],
    y: loc?.[1],
  });
}
for (const o of await eda.pcb_PrimitiveLine.getAll()) {
  if (wanted.has(o.net) && layers.has(o.layer))
    addLine(o, point(o.startX, o.startY), point(o.endX, o.endY));
}
for (const o of await eda.pcb_PrimitivePolyline.getAll()) {
  if (!wanted.has(o.net) || !layers.has(o.layer)) continue;
  const p = o.polygon?.polygon;
  // LCEDA encodes straight paths as [x,y,"L",x,y,x,y,...].
  if (Array.isArray(p) && p[2] === "L" && p.length >= 5) {
    const coords = p.filter((n) => n !== "L");
    if (!(coords.length % 2) && coords.every(Number.isFinite)) {
      for (let i = 2; i < coords.length; i += 2)
        addLine(
          o,
          point(coords[i - 2], coords[i - 1]),
          point(coords[i], coords[i + 1]),
          i / 2 - 1,
        );
      continue;
    }
  }
  unmodeled(o, "非直线折线路径", p && point(p[0], p[1]));
}
for (const o of await eda.pcb_PrimitiveArc.getAll()) {
  if (wanted.has(o.net) && layers.has(o.layer))
    unmodeled(o, "圆弧走线", point(o.startX, o.startY));
}
// Geometry getters can be rounded to whole mil in 4.1.126. Keep the native
// primitive identity and take its precise drill coordinates from the same snapshot.
const rawVias = new Map();
for (const line of before.split("\n")) {
  const split = line.indexOf("||");
  if (split < 0 || !line.slice(0, split).includes('"VIA"')) continue;
  const header = JSON.parse(line.slice(0, split));
  if (header.type === "VIA")
    rawVias.set(header.id, JSON.parse(line.slice(split + 2).replace(/\|$/, "")));
}
for (const o of await eda.pcb_PrimitiveVia.getAll()) {
  const raw = rawVias.get(o.primitiveId);
  if (raw && raw.netName !== o.net) throw Error("过孔原生记录和图元网络不一致");
  if (wanted.has(o.net))
    vias.push({
      id: o.primitiveId,
      net: o.net,
      x: mm(raw?.centerX ?? o.x),
      y: mm(raw?.centerY ?? o.y),
      holeMm: mm(raw?.holeDiameter ?? o.holeDiameter),
      viaType: o.viaType,
      ...(__CLI__.args.powerLayout ? {diameterMm: mm(raw?.viaDiameter ?? o.diameter)} : {}),
    });
}
for (const api of [eda.pcb_PrimitiveFill, eda.pcb_PrimitivePour]) {
  for (const o of await api.getAll()) {
    if (wanted.has(o.net) && layers.has(o.layer)) {
      const p = o.complexPolygon?.polygon;
      unmodeled(o, "同网覆铜或填充区域", p && point(p[0], p[1]));
    }
  }
}
if (rails.size) {
  const seenPads = new Set();
  function readPad(p, ref) {
    if (!rails.has(p.net) || seenPads.has(p.primitiveId)) return;
    seenPads.add(p.primitiveId);
    pads.push({
      id: p.primitiveId,
      ref,
      pin: p.padNumber,
      ...(__CLI__.args.powerLayout ? {shapeMil: p.pad, angleDeg: p.rotation ?? 0} : {}),
      net: p.net,
      layer: p.layer,
      x: mm(p.x),
      y: mm(p.y),
    });
    if (p.layer === 12 || p.hole)
      unmodeled(p, "跨层或带孔焊盘", point(p.x, p.y));
  }
  for (const c of await eda.pcb_PrimitiveComponent.getAll()) {
    const pins = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(
      c.primitiveId,
    );
    if (!Array.isArray(pins)) throw Error("无法读取器件焊盘 " + c.designator);
    for (const p of pins) readPad(p, c.designator);
  }
  for (const p of await eda.pcb_PrimitivePad.getAll()) readPad(p, null);
}
let cam = null,
  camError = null;
if (needCam) {
  try {
    const m = eda.pcb_ManufactureData;
    const gerber = await m.getGerberFile("integrity"),
      ipc = await m.getIpcD356AFile("integrity");
    if (!gerber?.size || !ipc?.size) throw Error("缺少 Gerber 或 IPC-D-356A");
    const bytes = new Uint8Array(await gerber.arrayBuffer());
    let raw = "";
    for (let i = 0; i < bytes.length; i += 8192)
      raw += String.fromCharCode(...bytes.subarray(i, i + 8192));
    cam = { gerber: btoa(raw), ipc: await ipc.text() };
  } catch (error) {
    camError = String(error);
  }
}
const endDoc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (endDoc?.uuid !== doc.uuid || before !== (await stableSource()))
  throw Error("采集期间 PCB 已改变");
return {
  documentUuid: doc.uuid,
  stack,
  nativePairs,
  lines,
  vias,
  pads,
  unsupported,
  cam,
  camError,
};
