// Only the confirmed project copy is active here.
const request = __CLI__.args;
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (doc?.documentType !== 3 || doc.uuid !== request.pcb || doc.parentProjectUuid !== request.project)
  throw Error("活动 PCB 与确认的装配副本不匹配");

const mm = .0254;
const texts = eda.pcb_PrimitiveString;
const paths = eda.pcb_PrimitivePolyline;
const attrs = eda.pcb_PrimitiveAttribute;
const parts = new Map((await eda.pcb_PrimitiveComponent.getAll()).map(c => [c.designator,c]));
for (const row of request.changes) {
  const part = parts.get(row.ref);
  if (!part || part.primitiveId !== row.componentId || part.layer + 2 !== row.new.layer)
    throw Error("封装位号或贴装面改变 " + row.ref);
  const prior = row.prior;
  if (!prior) continue;
  if (![3,4].includes(prior.layer) || prior.locked) throw Error("锁定或非丝印图元 " + row.ref);
  const api = prior.source === "path" ? paths : prior.source === "attribute" ? attrs : texts;
  const found = await api.get(prior.id);
  const layer = found?.layer ?? found?.getState_Layer();
  const locked = found?.primitiveLock ?? found?.getState_PrimitiveLock();
  if (!found || locked || layer !== prior.layer ||
      (prior.source === "attribute" && (found.key !== "Designator" || found.value !== prior.ref ||
        found.parentPrimitiveId !== row.componentId || !found.valueVisible || found.keyVisible)) ||
      (prior.source === "text" && found.text !== prior.ref))
    throw Error("丝印目标改变 " + row.ref);
}

const receipts = {};
for (const row of request.changes) {
  const {prior, new:next} = row;
  let id;
  if (next.source === "path") {
    const points = next.pointsMm.map(p => p.map(v => v / mm));
    const [first,...rest] = points;
    const polygon = eda.pcb_MathPolygon.createPolygon([...first,"L",...rest.flat()]);
    const width = next.widthMm / mm;
    const path = prior ? await paths.modify(prior.id, {layer:next.layer, polygon, lineWidth:width})
                       : await paths.create("", next.layer, polygon, width, false);
    if (!path) throw Error("丝印图形写入失败 " + row.ref);
    id = path.primitiveId ?? path.getState_PrimitiveId();
  } else {
    const [x,y] = next.at.map(v => v / mm);
    if (prior?.source === "text") {
      id = prior.id;
      const changed = await texts.modify(id, {x,y,layer:next.layer,text:next.ref,fontFamily:next.font,
        fontSize:next.fontSize,lineWidth:next.lineWidth,alignMode:next.align,
        rotation:next.rotation,mirror:next.mirror,reverse:false,expansion:0});
      if (!changed) throw Error("丝印文字更新失败 " + row.ref);
    } else {
      const created = await texts.create(next.layer,x,y,next.ref,next.font,next.fontSize,next.lineWidth,
        next.align,next.rotation,false,0,next.mirror,false);
      if (!created) throw Error("丝印文字创建失败 " + row.ref);
      id = created.primitiveId ?? created.getState_PrimitiveId();
      if (prior && !await attrs.modify(prior.id, {valueVisible:false,keyVisible:false}))
        throw Error("封装位号隐藏失败 " + row.ref);
    }
    const check = await texts.get(id);
    if (check?.text !== next.ref || check.layer !== next.layer || Math.hypot(check.x-x,check.y-y) > .001)
      throw Error("丝印文字回读失败 " + row.ref);
  }
  receipts[row.key] = id;
}
if (!await eda.pcb_Document.save()) throw Error("装配丝印副本保存失败");
return receipts;
