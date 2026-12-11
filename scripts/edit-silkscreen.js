// The caller opens a disposable copy of the reviewed native project.
const plan = __CLI__.args;
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (doc?.documentType !== 3 || doc.uuid !== plan.pcb || doc.parentProjectUuid !== plan.project)
  throw Error("丝印编辑目标与已确认的副本不符");

const text = eda.pcb_PrimitiveString;
const attributes = eda.pcb_PrimitiveAttribute;
const components = new Map((await eda.pcb_PrimitiveComponent.getAll()).map(p => [p.primitiveId, p]));
const mm = .0254;

async function existing(mark, ref) {
  const standalone = mark.source === "text";
  const row = await (standalone ? text : attributes).get(mark.id);
  if (!row || row.primitiveLock || row.layer !== mark.layer ||
      (standalone ? row.text !== ref : row.key !== "Designator" || row.value !== ref ||
        row.parentPrimitiveId !== mark.owner || !row.valueVisible || row.keyVisible))
    throw Error("丝印图元已变更或锁定 " + ref);
  return row;
}

// Validate all edit targets before issuing the first mutation.
for (const entry of plan.changes) {
  const part = components.get(entry.componentId);
  if (!part || part.designator !== entry.ref || part.layer + 2 !== entry.layer)
    throw Error("元件位号或面别已改变 " + entry.ref);
  for (const mark of entry.remove) await existing(mark, entry.ref);
  if (entry.write?.original) await existing(entry.write.original, entry.ref);
}

const applied = [];
for (const entry of plan.changes) {
  const row = entry.write;
  let id = entry.keepId;
  if (row) {
    const [x, y] = row.at.map(mmValue => mmValue / mm);
    if (row.original) {
      id = row.original.id;
      const changed = await text.modify(id, {
        x, y, layer:entry.layer, fontFamily:row.font, fontSize:row.fontSize,
        lineWidth:row.lineWidth, alignMode:row.align, rotation:row.rotation,
        reverse:false, expansion:0, mirror:row.mirror
      });
      if (!changed) throw Error("丝印更新失败 " + entry.ref);
    } else {
      const created = await text.create(entry.layer, x, y, entry.ref, row.font,
        row.fontSize, row.lineWidth, row.align, row.rotation, false, 0, row.mirror, false);
      if (!created) throw Error("丝印创建失败 " + entry.ref);
      id = created.primitiveId ?? created.getState_PrimitiveId();
    }
    const after = await text.get(id);
    if (!after || after.text !== entry.ref || after.layer !== entry.layer ||
        Math.hypot(after.x - x, after.y - y) > .001)
      throw Error("丝印位置回读失败 " + entry.ref);
  }
  for (const mark of entry.remove) {
    if (mark.source === "text") {
      if (!await text.delete(mark.id)) throw Error("丝印删除失败 " + entry.ref);
    } else {
      if (!await attributes.modify(mark.id, {valueVisible:false, keyVisible:false}))
        throw Error("丝印隐藏失败 " + entry.ref);
      if ((await attributes.get(mark.id)).valueVisible !== false)
        throw Error("丝印隐藏回读失败 " + entry.ref);
    }
  }
  applied.push({reference:entry.ref, labelId:id});
}
if (!await eda.pcb_Document.save()) throw Error("丝印副本保存失败");
return applied;
