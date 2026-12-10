// Read-only. Geometry from the PCB API uses mil; reported positions use millimetres.
const args = __CLI__.args || {};
const current = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (
  current?.documentType !== 3 ||
  (args.documentUuid && current.uuid !== args.documentUuid)
)
  throw Error("当前 PCB 与请求不符");
const mm = (n) => (Number.isFinite(n) ? Number((n * 0.0254).toFixed(8)) : null);
const source = await eda.sys_FileManager.getDocumentSource();
if (typeof source !== "string" || !source.length)
  throw Error("无法读出当前 PCB 源文件");
const rawPads = new Map();
for (const line of source.split("\n")) {
  if (!line.includes('"PAD"') || !line.includes("||")) continue;
  const sep = line.indexOf("||"),
    head = JSON.parse(line.slice(0, sep));
  if (head.type === "PAD")
    rawPads.set(head.id, JSON.parse(line.slice(sep + 2).replace(/\|$/, "")));
}
function heatOf(id) {
  const p = rawPads.get(id);
  if (!p?.connectMode) return null;
  const method = {
    DIVERGENCE: "Divergent",
    DIRECT: "Direct-connected",
    NONE: "Non-connected",
  }[p.connectMode];
  if (!method) return null;
  return {
    connectionMethod: method,
    spacingMm: mm(p.spokeSpace),
    widthMm: mm(p.spokeWidth),
    angleDeg: p.spokeAngle ?? null,
  };
}
const pads = [];
const components = await eda.pcb_PrimitiveComponent.getAll();
const owners = new Map();
for (const c of components) {
  const pins = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(
    c.primitiveId,
  );
  if (!Array.isArray(pins)) throw Error("无法读取器件焊盘 " + c.designator);
  for (const pin of pins) owners.set(pin.primitiveId, { pin, component: c });
}
const standalone = await eda.pcb_PrimitivePad.getAll();
const allPads = new Map(standalone.map((p) => [p.primitiveId, p]));
for (const [id, entry] of owners)
  if (!allPads.has(id)) allPads.set(id, entry.pin);
for (const [id, p] of allPads) {
  const component = owners.get(id)?.component;
  pads.push({
    id,
    net: p.net,
    layer: p.layer,
    xMm: mm(p.x),
    yMm: mm(p.y),
    pin: p.padNumber,
    ref: component?.designator ?? null,
    componentId: component?.primitiveId ?? null,
    locked: !!(p.primitiveLock || component?.primitiveLock),
    writable: !component && !p.primitiveLock && rawPads.has(id),
    shape: p.pad ?? null,
    rotation: p.rotation ?? 0,
    hole: p.hole ?? null,
    heat: heatOf(id),
  });
}
const pours = (await eda.pcb_PrimitivePour.getAll()).map((p) => ({
  id: p.primitiveId,
  net: p.net,
  layer: p.layer,
  sourceMil: p.getState_ComplexPolygon().getSource(),
  pourFillMethod: p.pourFillMethod,
  locked: !!p.primitiveLock,
}));
const checked = await eda.pcb_Drc.checkDetailed();
if (!Array.isArray(checked?.violations))
  throw Error("原生 DRC 未返回可比较的明细");
const violations = checked.violations
  .map((v) => {
    const layers = [...(v.layerIds || [])].sort((a, b) => a - b);
    const objects = [
      [v.obj1Type, v.obj1],
      [v.obj2Type, v.obj2],
    ]
      .filter((o) => o[1] != null)
      .map((o) => o.map((x) => String(x ?? "")).join(":"))
      .sort();
    const atMm = v.position ? [mm(v.position.x), mm(v.position.y)] : null;
    // Native DRC clearance/distance are in units of 10 mil.
    const actualMm = mm(v.minDistance * 10),
      requiredMm = mm(v.clearance * 10);
    const key = JSON.stringify([
      v.errorType,
      v.ruleName,
      layers,
      objects,
      atMm?.map((n) => (n == null ? null : Number(n.toFixed(4)))) ?? null,
      actualMm,
      requiredMm,
    ]);
    return {
      key,
      type: v.errorType,
      rule: v.ruleName,
      layers,
      objects,
      atMm,
      actualMm,
      requiredMm,
    };
  })
  .sort((a, b) => a.key.localeCompare(b.key));
if (
  (await eda.dmt_SelectControl.getCurrentDocumentInfo())?.uuid !== current.uuid
)
  throw Error("读取过程中 PCB 已切换");
return {
  documentUuid: current.uuid,
  source,
  pads,
  pours,
  drc: {
    state: checked.state,
    failedItems: checked.failedItems,
    totalCount: checked.totalCount,
    violations,
  },
};
