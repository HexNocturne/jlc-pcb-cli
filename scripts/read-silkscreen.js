// Read the original design without editing it. In atlas mode render only in a private fixture.
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (doc?.documentType !== 3) throw Error("请激活目标 PCB");
const gerber = eda.pcb_ManufactureData;

async function encode(file) {
  if (!file?.size) throw Error("Gerber 导出失败");
  const bytes = new Uint8Array(await file.arrayBuffer());
  let raw = "";
  for (let i = 0; i < bytes.length; i += 8192)
    raw += String.fromCharCode(...bytes.subarray(i, i + 8192));
  return btoa(raw);
}

const mm = 0.0254;
const atlas = __CLI__.args.atlas;
if (atlas) {
  if (doc.uuid !== atlas.uuid || doc.parentProjectUuid !== atlas.project)
    throw Error("文字样张必须在独立临时 PCB 上生成");
  const api = eda.pcb_PrimitiveString;
  for (const mark of atlas.marks) {
    const t = await api.create(
      mark.layer, mark.at[0] / mm, mark.at[1] / mm, mark.ref, mark.font,
      mark.fontSize, mark.lineWidth, mark.align, mark.rotation, false, 0,
      mark.mirror, false
    );
    if (!t) throw Error("样张文字写入失败 " + mark.ref);
  }
  return await encode(await gerber.getGerberFile(
    "SilkAtlas", false, "mm", {integerNumber: 4, decimalNumber: 5},
    {metallicDrillingInformation: false, nonMetallicDrillingInformation: false,
     drillTable: false, flyingProbeTestingFile: false},
    [...new Set(atlas.marks.map(m => m.layer))].map(layerId => ({layerId, isMirror: false})),
    ["Text"]
  ));
}

function textRecord(t) {
  return {
    ref:t.ref, id:t.primitiveId, owner:t.owner, source:t.source, layer:t.layer,
    at:[t.x * mm, t.y * mm], font:t.fontFamily, fontSize:t.fontSize,
    lineWidth:t.lineWidth, align:t.alignMode, rotation:t.rotation,
    mirror:t.mirror, reverse:t.reverse, keyVisible:t.keyVisible, locked:!!t.primitiveLock
  };
}

async function readLabels() {
  const withAssembly = __CLI__.args.assembly;
  const parts = await eda.pcb_PrimitiveComponent.getAll();
  const positions = parts.map(c => ({
    ref:c.designator, id:c.primitiveId, layer:c.layer, at:[c.x * mm, c.y * mm],
    ...(withAssembly ? {rotation:c.rotation,
      footprint:{name:c.footprint?.name,uuid:c.footprint?.uuid}} : {})
  }));
  const refs = new Set(positions.map(c => c.ref));
  const ids = [];
  for (const c of positions)
    ids.push(...await eda.pcb_PrimitiveAttribute.getAllPrimitiveId(c.id));
  const marks = ids.length ? (await eda.pcb_PrimitiveAttribute.get(ids))
    .filter(a => a.key === "Designator" && a.valueVisible).map(a => ({
      ...a, ref:a.value, owner:a.parentPrimitiveId, source:"attribute"
    })) : [];
  const standalone = (await eda.pcb_PrimitiveString.getAll()).filter(t => t.layer === 3 || t.layer === 4)
    .map(t => ({...t, ref:t.text, source:"text"})).sort((a,b) => a.primitiveId.localeCompare(b.primitiveId));
  marks.push(...standalone.filter(t => refs.has(t.text)));
  const paths = withAssembly ? (await eda.pcb_PrimitivePolyline.getAll()).filter(p =>
    [3,4].includes(p.getState_Layer())).map(p => ({
      id:p.getState_PrimitiveId(), layer:p.getState_Layer(), source:"path",
      points:p.getState_Polygon().getSource(), widthMm:p.getState_LineWidth() * mm,
      locked:!!p.getState_PrimitiveLock()
    })).sort((a,b) => a.id.localeCompare(b.id)) : undefined;
  return {
    parts: positions.sort((a,b) => a.id.localeCompare(b.id)),
    labels: marks.map(textRecord).sort((a,b) => a.id.localeCompare(b.id)),
    ...(withAssembly ? {texts:standalone.map(textRecord), paths} : {})
  };
}

const captured = await readLabels();
const zip = await encode(await gerber.getGerberFile("Production"));
let repair, assembly;
if (__CLI__.args.repair || __CLI__.args.assembly) {
  const pads = {};
  for (const p of captured.parts) {
    pads[p.id] = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(p.id))
      .map(pad => ({pin:pad.padNumber, net:pad.net ?? "", at:[pad.x * mm, pad.y * mm]}))
      .sort((a,b) => String(a.pin).localeCompare(String(b.pin)) ||
        a.at[0] - b.at[0] || a.at[1] - b.at[1] || a.net.localeCompare(b.net));
  }
  if (__CLI__.args.repair)
    repair = {pads:Object.fromEntries(Object.entries(pads).map(([id, pp]) => [id, pp.map(p => p.at)])),
              ipc:await (await gerber.getIpcD356AFile("Production")).text(),
              drc:await eda.pcb_Drc.checkDetailed()};
  if (__CLI__.args.assembly)
    assembly = {pads, cpl:await encode(await gerber.getPickAndPlaceFile("Placement","csv","mm"))};
}
const end = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (end?.uuid !== doc.uuid || end.parentProjectUuid !== doc.parentProjectUuid ||
    JSON.stringify(captured) !== JSON.stringify(await readLabels()))
  throw Error("采集丝印期间 PCB 已切换或位号已修改");
return {pcb:doc.uuid, ...captured, zip, repair, assembly};
