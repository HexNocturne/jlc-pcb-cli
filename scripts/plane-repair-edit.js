// One native edit per call. Saving is a separate, explicit operation.
const a = __CLI__.args;
const scale = 0.0254;
const q = (n) => (Number.isFinite(n) ? Number((n * scale).toFixed(8)) : null);
const mil = (n) => {
  if (!Number.isFinite(n)) throw Error("毫米参数无效");
  return n / scale;
};
const sorted = (v) =>
  Array.isArray(v)
    ? v.map(sorted)
    : v && typeof v === "object"
      ? Object.fromEntries(
          Object.keys(v)
            .sort()
            .map((k) => [k, sorted(v[k])]),
        )
      : v;
const equal = (x, y) => JSON.stringify(sorted(x)) === JSON.stringify(sorted(y));
async function doc() {
  const current = await eda.dmt_SelectControl.getCurrentDocumentInfo();
  if (
    !a.documentUuid ||
    current?.documentType !== 3 ||
    current.uuid !== a.documentUuid
  )
    throw Error("活动 PCB 已切换");
}
async function source() {
  await doc();
  const text = await eda.sys_FileManager.getDocumentSource();
  if (!text || typeof text !== "string") throw Error("当前 PCB 源不可读");
  return text;
}
function stable(text) {
  return text
    .split("\n")
    .map((line) => {
      const at = line.indexOf("||");
      if (at < 0 || !line.slice(0, at).includes('"DOCHEAD"')) return line;
      const v = JSON.parse(line.slice(at + 2).replace(/\|$/, ""));
      delete v.client;
      delete v.updateTime;
      delete v.version;
      return line.slice(0, at + 2) + JSON.stringify(sorted(v));
    })
    .join("\n");
}
function record(text, kind, id) {
  for (const line of text.split("\n")) {
    const split = line.indexOf("||");
    if (split < 0 || !line.slice(0, split).includes(JSON.stringify(id)))
      continue;
    const head = JSON.parse(line.slice(0, split));
    if (head.type === kind && head.id === id)
      return JSON.parse(line.slice(split + 2).replace(/\|$/, ""));
  }
  return null;
}
function heat(p) {
  if (p?.connectMode !== "DIVERGENCE") return null;
  return {
    connectionMethod: "Divergent",
    spacingMm: q(p.spokeSpace),
    widthMm: q(p.spokeWidth),
    angleDeg: p.spokeAngle,
  };
}
function validHeat(h) {
  return (
    h?.connectionMethod === "Divergent" &&
    Number.isFinite(h.widthMm) &&
    h.widthMm > 0 &&
    Number.isFinite(h.spacingMm) &&
    h.spacingMm > 0 &&
    Number.isFinite(h.angleDeg)
  );
}
function restPad(p) {
  const copy = { ...p };
  for (const k of ["spokeWidth", "spokeSpace", "spokeAngle", "connectMode"])
    delete copy[k];
  return copy;
}
async function setPad(id, baseline, desired) {
  // For retrieved pads 4.1.126 may return {} for heatWelding and expand inherited
  // mask values if omitted. Carry the four native mask values explicitly.
  const names = {
    topSolderMask: "topSolderExpansion",
    bottomSolderMask: "bottomSolderExpansion",
    topPasteMask: "topPasteExpansion",
    bottomPasteMask: "bottomPasteExpansion",
  };
  const mask = Object.fromEntries(
    Object.entries(names).map(([k, v]) => [k, baseline[v] ?? null]),
  );
  const p = await eda.pcb_PrimitivePad.modify(id, {
    heatWelding: {
      connectionMethod: "Divergent",
      divergenceSpacing: mil(desired.spacingMm),
      divergenceLineWidth: mil(desired.widthMm),
      divergenceAngle: desired.angleDeg,
    },
    solderMaskAndPasteMaskExpansion: Object.values(mask).every(
      (x) => x === null,
    )
      ? null
      : mask,
  });
  const fresh = record(await source(), "PAD", id);
  if (
    !p ||
    !fresh ||
    !equal(heat(fresh), desired) ||
    !equal(restPad(fresh), restPad(baseline))
  )
    throw Error("焊盘属性回读不符，请按撤销记录恢复");
}
async function rebuild() {
  await doc();
  const pours = await eda.pcb_PrimitivePour.getAll();
  if (!pours.length) return { pourCount: 0, pouredCount: 0 };
  const result = await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
  if (!Array.isArray(result)) throw Error("原生重新铺铜未返回结果");
  return { pourCount: pours.length, pouredCount: result.length };
}
function linePoints(src) {
  if (
    !Array.isArray(src) ||
    src.some((v) => typeof v !== "number" && v !== "L")
  )
    return [];
  const vals = src.filter((x) => x !== "L");
  if (vals.length % 2 || !vals.every(Number.isFinite)) return [];
  const pts = [];
  for (let j = 0; j < vals.length; j += 2) pts.push([vals[j], vals[j + 1]]);
  if (pts.length && equal(pts[0], pts[pts.length - 1])) pts.pop();
  return pts;
}
function sameRing(actual, expected) {
  if (actual.length !== expected.length || !actual.length) return false;
  const near = (p, v) => Math.hypot(p[0] - v[0], p[1] - v[1]) < 0.0002;
  return actual.some(
    (point, start) =>
      near(point, expected[0]) &&
      [1, -1].some((direction) =>
        expected.every((v, i) =>
          near(
            actual[(start + i * direction + actual.length) % actual.length],
            v,
          ),
        ),
      ),
  );
}
function inRing(pt, src) {
  if (Array.isArray(src) && Array.isArray(src[0])) return false;
  const pts = linePoints(src);
  if (src?.[0] === "R" && src.length >= 5 && !src[5] && !src[6]) {
    const [_, x, y, w, h] = src;
    return (
      pt[0] > Math.min(x, x + w) &&
      pt[0] < Math.max(x, x + w) &&
      pt[1] > Math.min(y, y + h) &&
      pt[1] < Math.max(y, y + h)
    );
  }
  let yes = false;
  for (let k = 0, j = pts.length - 1; k < pts.length; j = k++) {
    const [x, y] = pts[k],
      [u, v] = pts[j];
    if (
      y > pt[1] !== v > pt[1] &&
      pt[0] < ((u - x) * (pt[1] - y)) / (v - y) + x
    )
      yes = !yes;
  }
  return yes;
}
const kindApi = {
  FILL: eda.pcb_PrimitiveFill,
  VIA: eda.pcb_PrimitiveVia,
  LINE: eda.pcb_PrimitiveLine,
};
const pointMm = (p) =>
  Array.isArray(p) && p.length === 2 && p.every(Number.isFinite);
const nearMm = (a, b) =>
  pointMm(a) && pointMm(b) && Math.hypot(a[0] - b[0], a[1] - b[1]) <= 0.00001;
async function removeMembers(u) {
  const members = u.members || [u];
  if (!members.length || members.some((x) => !kindApi[x.kind] || !x.id))
    throw Error("撤销图元清单无效");
  const snapshot = await source();
  function check(text, item) {
    const now = record(text, item.kind, item.id);
    if (now && (!item.afterRecord || !equal(now, item.afterRecord)))
      throw Error("新增图元状态已变，撤销中止 " + item.id);
    return now;
  }
  for (const x of members) check(snapshot, x);
  for (const x of [...members].reverse()) {
    if (check(await source(), x)) {
      if (
        !(await kindApi[x.kind].delete([x.id])) ||
        record(await source(), x.kind, x.id)
      )
        throw Error("删除新增图元失败 " + x.id);
    }
  }
}
async function verifyViaNet(link) {
  const file = await eda.pcb_ManufactureData.getIpcD356AFile("via-link-check");
  if (!file?.size) throw Error("无法导出过孔 IPC-D-356A");
  const text = await file.text();
  const units = /^P\s+UNITS\s+CUST(?:\s+([012]))?\s*$/m.exec(text);
  if (!units) throw Error("IPC-D-356A 单位未知");
  const scaleIpc = units[1] === "1" ? 0.001 : 0.00254;
  const aliases = new Map();
  const hits = [[], []];
  for (const line of text.split(/\r?\n/)) {
    const alias = /^P\s+(NNAME\d+)\s+(.+)$/.exec(line);
    if (alias) aliases.set(alias[1], alias[2].trim());
    if (
      !line.startsWith("317") ||
      line.slice(20, 26).trim() !== "VIA" ||
      line[37] !== "P" ||
      line[41] !== "X" ||
      line[49] !== "Y"
    )
      continue;
    const coords = [line.slice(42, 49).trim(), line.slice(50, 57).trim()];
    if (!coords.every((v) => /^[+-]?\d+$/.test(v))) continue;
    const p = coords.map((v) => Number(v) * scaleIpc);
    [link.fromMm, link.toMm].forEach((target, i) => {
      if (Math.hypot(p[0] - target[0], p[1] - target[1]) <= 0.003)
        hits[i].push(line.slice(3, 17).trim());
    });
  }
  if (
    hits.some(
      (names) =>
        names.length !== 1 || (aliases.get(names[0]) || names[0]) !== a.net,
    )
  )
    throw Error("原孔或并联孔在 IPC-D-356A 未被唯一标记为指定网络 " + a.net);
  return { net: a.net, fromMm: link.fromMm, toMm: link.toMm };
}
let undo = null;
try {
  const before = await source();
  const unchanged = async () => {
    if (stable(await source()) !== stable(before))
      throw Error("图元写入前 PCB 已有其他修改");
  };
  if (
    a.expectedSource !== undefined &&
    (typeof a.expectedSource !== "string" ||
      stable(before) !== stable(a.expectedSource))
  )
    throw Error("PCB 源与已确认快照不符");
  if (a.op === "save") {
    if (!(await eda.pcb_Document.save())) throw Error("原生保存失败");
    return { ok: true, documentUuid: a.documentUuid, saved: true };
  }
  if (a.op === "rebuild")
    return { ok: true, documentUuid: a.documentUuid, rebuild: await rebuild() };
  if (a.op === "rollback") {
    const u = a.undo;
    if (!u || u.documentUuid !== a.documentUuid || !u.id)
      throw Error("撤销记录无效");
    const now = record(before, u.kind, u.id);
    if (u.kind === "PAD") {
      if (!now || now.locked || !equal(restPad(now), restPad(u.beforeRecord)))
        throw Error("焊盘的其他属性已变");
      if (!equal(heat(now), heat(u.beforeRecord))) {
        if (!equal(heat(now), u.afterHeat))
          throw Error("热焊参数已被其他操作改动");
        await setPad(u.id, now, heat(u.beforeRecord));
      }
    } else if (kindApi[u.kind]) {
      await removeMembers(u);
    } else throw Error("撤销类型不支持");
    return {
      ok: true,
      documentUuid: a.documentUuid,
      rolledBack: true,
      rebuild: await rebuild(),
    };
  }
  if (!["widen", "via", "thermal"].includes(a.op) || !a.net)
    throw Error("缺少操作或网络");
  if (!(await eda.pcb_Net.getAllNetsName()).includes(a.net))
    throw Error("目标网络不存在");
  const layerIds = (await eda.pcb_Layer.getStackup()).layers
    .filter((l) => l.kind === "copper")
    .map((l) => l.layerId);
  if (a.op === "thermal") {
    const p = record(before, "PAD", a.padId);
    if (
      !p ||
      p.netName !== a.net ||
      p.layerId !== a.layer ||
      p.locked ||
      !layerIds.includes(p.layerId) ||
      !validHeat(a.beforeHeat) ||
      !validHeat(a.afterHeat) ||
      !equal(heat(p), a.beforeHeat)
    )
      throw Error("热焊焊盘不可编辑或基线不符");
    const pours = (await eda.pcb_PrimitivePour.getAll()).filter(
      (r) =>
        r.layer === a.layer &&
        r.net === a.net &&
        inRing([p.centerX, p.centerY], r.getState_ComplexPolygon().getSource()),
    );
    if (!pours.length) throw Error("该焊盘没有可验证的同网同层动态铺铜");
    if (
      !(await eda.pcb_PrimitivePad.getAll()).some(
        (pad) => pad.primitiveId === a.padId && !pad.primitiveLock,
      )
    )
      throw Error("只支持原生可定位且独立可写的焊盘");
    await unchanged();
    undo = {
      documentUuid: a.documentUuid,
      kind: "PAD",
      id: a.padId,
      beforeRecord: p,
      afterHeat: a.afterHeat,
    };
    await setPad(a.padId, p, a.afterHeat);
  } else if (a.op === "via") {
    if (!(a.holeMm > 0 && a.diameterMm > a.holeMm))
      throw Error("贯通孔尺寸无效");
    const link = a.link;
    if (
      !link ||
      !layerIds.includes(link.layer) ||
      !pointMm(link.fromMm) ||
      !pointMm(link.toMm) ||
      !Number.isFinite(link.widthMm) ||
      link.widthMm <= 0 ||
      !nearMm(link.toMm, [a.xMm, a.yMm]) ||
      nearMm(link.fromMm, link.toMm)
    )
      throw Error("并联孔缺少有效的原孔中心连接线");
    if (typeof link.originalViaId !== "string" || !link.originalViaId)
      throw Error("缺少原孔 ID");
    const original = record(before, "VIA", link.originalViaId);
    // The proposed old centre came from Excellon; use the native centre for
    // the electrical endpoint after the same 3 µm registration check as CAM.
    const originalCenter = [q(original?.centerX), q(original?.centerY)];
    if (
      !original ||
      original.netName !== a.net ||
      original.viaType !== "NORMAL" ||
      !pointMm(originalCenter) ||
      Math.hypot(
        originalCenter[0] - link.fromMm[0],
        originalCenter[1] - link.fromMm[1],
      ) >= 0.003
    )
      throw Error("原孔或其网络、中心已改变");
    await unchanged();
    const v = await eda.pcb_PrimitiveVia.create(
      a.net,
      mil(a.xMm),
      mil(a.yMm),
      mil(a.holeMm),
      mil(a.diameterMm),
      0,
    );
    if (!v?.primitiveId) throw Error("新过孔没有原生 ID");
    undo = { documentUuid: a.documentUuid, kind: "VIA", id: v.primitiveId };
    const viaMember = { kind: "VIA", id: v.primitiveId };
    undo.members = [viaMember];
    undo.nativeFromMm = originalCenter;
    viaMember.afterRecord = record(await source(), "VIA", v.primitiveId);
    undo.afterRecord = viaMember.afterRecord;
    const vsrc = undo.afterRecord;
    if (
      !vsrc ||
      vsrc.netName !== a.net ||
      vsrc.viaType !== "NORMAL" ||
      [
        [vsrc.centerX, a.xMm],
        [vsrc.centerY, a.yMm],
        [vsrc.holeDiameter, a.holeMm],
        [vsrc.viaDiameter, a.diameterMm],
      ].some(
        ([v, expected]) =>
          !Number.isFinite(v) || Math.abs(q(v) - expected) > 0.00001,
      )
    )
      throw Error("新增贯通孔回读不符");
    await doc();
    const wire = await eda.pcb_PrimitiveLine.create(
      a.net,
      link.layer,
      original.centerX,
      original.centerY,
      vsrc.centerX,
      vsrc.centerY,
      mil(link.widthMm),
    );
    if (!wire?.primitiveId) throw Error("新增过孔连接线未返回原生 ID");
    const lineMember = { kind: "LINE", id: wire.primitiveId };
    undo.members.push(lineMember);
    const newSource = await source();
    const actual = record(newSource, "LINE", wire.primitiveId);
    lineMember.afterRecord = actual;
    const endsMatch =
      actual &&
      [
        [
          [q(actual.startX), q(actual.startY)],
          [q(actual.endX), q(actual.endY)],
        ],
        [
          [q(actual.endX), q(actual.endY)],
          [q(actual.startX), q(actual.startY)],
        ],
      ].some(([p, r]) => nearMm(p, originalCenter) && nearMm(r, link.toMm));
    if (
      !actual ||
      actual.netName !== a.net ||
      actual.layerId !== link.layer ||
      !endsMatch ||
      !Number.isFinite(actual.width) ||
      Math.abs(q(actual.width) - link.widthMm) > 0.00001 ||
      !equal(record(newSource, "VIA", link.originalViaId), original)
    )
      throw Error("过孔连接线或原孔回读不符");
  } else {
    if (!layerIds.includes(a.layer) || !Array.isArray(a.polygonMm))
      throw Error("加宽铜面输入无效");
    const pts = a.polygonMm.map((p) => {
      if (!Array.isArray(p) || p.length !== 2) throw Error("顶点无效");
      return p.map(mil);
    });
    if (pts.length && equal(pts[0], pts[pts.length - 1])) pts.pop();
    if (
      pts.length < 3 ||
      new Set(pts.map((p) => p.join(","))).size !== pts.length
    )
      throw Error("铜面轮廓无效");
    const shape = eda.pcb_MathPolygon.createPolygon([
      ...pts[0],
      "L",
      ...pts.slice(1).flat(),
      ...pts[0],
    ]);
    await unchanged();
    const f = await eda.pcb_PrimitiveFill.create(a.layer, shape, a.net, 0);
    if (!f?.primitiveId) throw Error("新增铜面未返回原生 ID");
    undo = { documentUuid: a.documentUuid, kind: "FILL", id: f.primitiveId };
    undo.afterRecord = record(await source(), "FILL", f.primitiveId);
    const fsrc = undo.afterRecord;
    if (
      !fsrc ||
      fsrc.netName !== a.net ||
      fsrc.layerId !== a.layer ||
      fsrc.fillStyle !== "SOLID" ||
      fsrc.path.length !== 1 ||
      !sameRing(linePoints(fsrc.path[0]), pts)
    )
      throw Error("新增铜面回读不符");
  }
  const rebuilt = await rebuild();
  const ipc =
    a.op === "via"
      ? await verifyViaNet({
          ...a.link,
          fromMm: undo.nativeFromMm,
          toMm: [q(undo.afterRecord.centerX), q(undo.afterRecord.centerY)],
        })
      : null;
  return {
    ok: true,
    documentUuid: a.documentUuid,
    undo,
    rebuild: rebuilt,
    ipcViaNet: ipc,
  };
} catch (e) {
  let recoveryError = null;
  if (a.op === "via" && undo?.members?.length) {
    try {
      await removeMembers(undo);
      await rebuild();
    } catch (failure) {
      recoveryError = String(failure?.message || failure);
    }
  }
  return {
    ok: false,
    documentUuid: a.documentUuid,
    undo,
    error: String(e?.message || e),
    rolledBack: !!undo?.members?.length && !recoveryError,
    recoveryError,
  };
}
