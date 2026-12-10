// "batch" is supplied by repair-pcb.py from a freshly regenerated, confirmed plan.
const apis = {
  Line: eda.pcb_PrimitiveLine,
  Arc: eda.pcb_PrimitiveArc,
  Polyline: eda.pcb_PrimitivePolyline,
  Via: eda.pcb_PrimitiveVia,
};
const toleranceMm = 0.00001;
async function verifyDocument() {
  const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
  if (doc.uuid !== batch.pcb || doc.documentType !== 3)
    throw Error("目标 PCB 已切换");
}
async function read(edit) {
  await verifyDocument();
  const object = await apis[edit.type].get(edit.id);
  if (
    !object ||
    object.primitiveLock ||
    object.net !== edit.net ||
    (object.layer ?? null) !== edit.layerId
  )
    throw Error("图元状态已变 " + edit.id);
  return object;
}
function matches(object, fields) {
  return Object.entries(fields).every(
    ([key, mm]) =>
      Number.isFinite(object[key]) &&
      Math.abs(object[key] * 0.0254 - mm) <= toleranceMm,
  );
}
async function change(edit) {
  const object = await read(edit);
  if (batch.restore && matches(object, edit.afterMm)) return "already-restored";
  const recoverableRounding =
    batch.restore &&
    Object.entries(edit.beforeMm).every(
      ([k, expected]) =>
        matches(object, { [k]: edit.afterMm[k] }) ||
        Math.abs(object[k] * 0.0254 - expected) <=
          (["holeDiameter", "diameter", "lineWidth"].includes(k)
            ? 0.00255
            : toleranceMm),
    );
  if (!matches(object, edit.beforeMm) && !recoverableRounding)
    throw Error("图元尺寸或坐标已变 " + edit.id);
  const patch = Object.fromEntries(
    Object.entries(edit.afterMm).map(([k, v]) => [k, v / 0.0254]),
  );
  await apis[edit.type].modify(edit.id, patch);
  if (!matches(await read(edit), edit.afterMm))
    throw Error("回读不符 " + edit.id);
  return "verified";
}
const touched = [];
try {
  for (const edit of batch.edits) {
    touched.push(edit.id);
    await change(edit);
  }
  await verifyDocument();
  const pours = await eda.pcb_PrimitivePour.getAll();
  if (pours.length) await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
  return { ok: true, touched };
} catch (error) {
  return { ok: false, touched, error: String(error) };
}
