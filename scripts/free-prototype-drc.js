// LCEDA-Pro invoke --code-file. Omitting apply (or setting it false) previews changes.
const args = __CLI__.args ?? {};
const offset = args.offset ?? 0;
const limit = args.limit ?? 100;
if (
  !Number.isSafeInteger(offset) ||
  offset < 0 ||
  !Number.isSafeInteger(limit) ||
  limit < 1
)
  throw Error("offset must be nonnegative and limit must be positive integers");
const toleranceMm = 0.00001;
const round = (x) => Math.round(x * 1000000) / 1000000;
const documentInfo = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (documentInfo?.documentType !== 3)
  throw Error("请先在目标会话中激活 PCB 文档");
const stack = await eda.pcb_Layer.getStackup();
const unitScale = { mil: 0.0254, mm: 1, um: 0.001 }[stack.unit];
const copper = stack.layers
  .filter((l) => l.kind === "copper")
  .map((l) => {
    const mm =
      Number.isFinite(l.thickness) && l.thickness > 0 && unitScale
        ? round(l.thickness * unitScale)
        : null;
    const outer = l.layerType === "TOP" || l.layerType === "BOTTOM";
    const targetOz = outer ? 1 : 0.5;
    const label = String(l.material || "").match(/(\d+(?:\.\d+)?)\s*oz\b/i);
    // Stock stackups may represent half-ounce inner copper as 15–18 µm.
    const matches =
      mm !== null &&
      Math.abs(mm / (0.035 * targetOz) - 1) <= 0.16 &&
      (!label || Number(label[1]) === targetOz);
    return {
      id: l.layerId,
      name: l.layerName,
      outer,
      material: l.material,
      thicknessMm: mm,
      labelOz: label ? Number(label[1]) : null,
      estimatedOz: mm === null ? null : round(mm / 0.035),
      expectedOz: targetOz,
      matches,
    };
  });
const layerCount = copper.length;
const report = {
  documentUuid: documentInfo.uuid,
  mode: args.apply === true ? "apply" : "preview",
  layersRequested: args.layers,
  layerCount,
  copper,
  unit: "mm",
  changes: [],
  findings: [],
  limitations: [],
};
const findings = report.findings;
const layerNames = new Map(copper.map((l) => [l.id, l.name]));
const blockers = [];
if (
  ![2, 4, 6].includes(layerCount) ||
  copper.filter((l) => l.outer).length !== 2
)
  blockers.push("叠层不匹配 2/4/6 层硬板");
if (args.layers !== undefined && args.layers !== layerCount)
  blockers.push("手填层数与实际叠层不符");
for (const l of copper.filter((l) => !l.matches)) {
  blockers.push(l.name + " 铜厚非标准或无法确认");
  findings.push({
    rule: "铜厚需核价",
    feeRisk: "核对铜厚与订单报价",
    layer: l.name,
    actualMm: l.thicknessMm,
    material: l.material,
    expectedOz: l.expectedOz,
  });
}
report.profile = blockers.length ? null : layerCount + "L-FR4";
const drc = eda.pcb_Drc;
// Preserve the provenance of every non-default binding, including inherited class rows.
const assigned = new Map();
const binding = (net) => {
  if (!assigned.has(net))
    assigned.set(net, { classes: [], reasons: [], trackRules: [] });
  return assigned.get(net);
};
const constraintInput = args.constraints ?? {};
const rawRules = {};
try {
  for (const method of [
    "getNetRules",
    "getAllDifferentialPairs",
    "getAllEqualLengthNetGroups",
    "getAllNetClasses",
    "getNetByNetRules",
    "getRegionRules",
    "getAllPadPairGroups",
  ])
    rawRules[method] = await drc[method]();
  const fields = (row) =>
    Object.entries(row).filter(
      ([k, v]) =>
        !["name", "type", "sub", "targetNet"].includes(k) &&
        v !== null &&
        v !== "default" &&
        v !== "",
    );
  for (const row of rawRules.getNetRules) {
    for (const net of row.sub ?? [row]) {
      const b = binding(net.name);
      const overrides = [...(row.sub ? fields(row) : []), ...fields(net)];
      for (const [field, name] of overrides) {
        if (field === "Track") b.trackRules.push(name);
        else b.reasons.push(field + "=" + name);
      }
    }
  }
  for (const c of rawRules.getAllNetClasses)
    for (const n of c.nets) binding(n).classes.push(c.name);
  for (const pair of rawRules.getAllDifferentialPairs)
    for (const n of [pair.positiveNet, pair.negativeNet])
      binding(n).reasons.push("差分对 " + pair.name);
  for (const group of rawRules.getAllEqualLengthNetGroups)
    for (const n of group.nets) binding(n).reasons.push("等长组 " + group.name);
  if (
    rawRules.getRegionRules.length ||
    rawRules.getAllPadPairGroups.length ||
    Object.values(rawRules.getNetByNetRules).some(
      (rows) => !Array.isArray(rows) || rows.length,
    )
  ) {
    blockers.push("存在区域、焊盘对或网络间规则，需要核对其作用域");
  }
  const cfg = (await drc.getCurrentRuleConfiguration()).config;
  for (const [net, b] of assigned) {
    b.trackRules = [...new Set(b.trackRules)];
    if (b.trackRules.length) {
      const t = cfg.Physics.Track[b.trackRules[0]],
        values = t?.form?.data;
      if (
        b.trackRules.length === 1 &&
        t?.unit === "mm" &&
        Object.keys(values ?? {}).join() === "1" &&
        Number.isFinite(values[1].minValue) &&
        Number.isFinite(values[1].maxValue)
      ) {
        b.minWidthMm = values[1].minValue;
        b.maxWidthMm = values[1].maxValue;
      } else b.reasons.push("线宽规则存在冲突、按层定义或缺失");
    }
  }
  for (const [net, spec] of Object.entries(constraintInput)) {
    if (!assigned.has(net)) throw Error("工程约束指定的网络不存在：" + net);
    const b = binding(net);
    if (!spec || typeof spec !== "object" || Array.isArray(spec))
      throw Error("无效网络约束 " + net);
    for (const [key, v] of Object.entries(spec)) {
      if (
        ![
          "minWidthMm",
          "impedanceOhm",
          "currentA",
          "clearanceMm",
          "maxSkewPs",
          "preserve",
        ].includes(key) ||
        (key === "preserve"
          ? typeof v !== "boolean"
          : !Number.isFinite(v) || v <= 0)
      )
        throw Error("无效网络约束 " + net + " " + key);
      if (key === "minWidthMm") b.minWidthMm = Math.max(b.minWidthMm ?? 0, v);
      else if (v) b.reasons.push(key + "=" + v);
    }
  }
} catch (error) {
  blockers.push("网络约束读取不完整：" + error);
}
report.netConstraints = Object.fromEntries(
  [...assigned].filter(
    ([, v]) =>
      v.classes.length ||
      v.reasons.length ||
      v.trackRules.length ||
      v.minWidthMm,
  ),
);
const customBindings = Object.values(report.netConstraints).some(
  (v) => v.reasons.length || v.trackRules.length || v.minWidthMm,
);
async function configure() {
  const snapshot = await drc.getCurrentRuleConfiguration();
  const config = JSON.parse(JSON.stringify(snapshot.config));
  function defaultKey(group, label) {
    const entries = Object.entries(group ?? {}).filter(([, rule]) => rule?.isSetDefault === true);
    if (entries.length !== 1 || entries[0][1].unit !== "mm")
      throw Error(label + " 没有唯一可识别的毫米默认规则");
    return entries[0][0];
  }
  const trackKey = defaultKey(config.Physics?.Track, "线宽");
  const viaKey = defaultKey(config.Physics?.["Via Size"], "过孔");
  const spacingKey = defaultKey(config.Spacing?.["Safe Spacing"], "安全间距");
  const track = config.Physics.Track[trackKey];
  const via = config.Physics["Via Size"][viaKey];
  const spacing = config.Spacing["Safe Spacing"][spacingKey];
  const trackRows = track.form.data;
  const tables = spacing.tables;
  if (
    Object.keys(trackRows).join() !== "1" ||
    Object.keys(tables).join() !== "1"
  ) {
    throw new Error(
      "Layer-specific rules present. Inspect the configuration before editing.",
    );
  }
  const changes = [];
  function floorAt(obj, key, floor, label) {
    const before = obj[key];
    if (!Number.isFinite(before) || before < 0)
      throw new Error("Unexpected value: " + label);
    if (before + toleranceMm < floor) {
      changes.push({ label, before, after: floor });
      obj[key] = floor;
    }
  }
  function range(row, min, normal, max, low, preferred, label) {
    floorAt(row, min, low, label + " min");
    floorAt(row, normal, Math.max(row[min], preferred), label + " default");
    if (!Number.isFinite(row[max]) || row[normal] > row[max])
      throw new Error(label + " exceeds maximum");
  }
  range(
    trackRows["1"],
    "minValue",
    "defaultValue",
    "maxValue",
    0.15,
    0.2,
    "Track",
  );
  const v = via.form;
  range(
    v,
    "viaInnerdiameterMin",
    "viaInnerdiameterDefault",
    "viaInnerdiameterMax",
    0.3,
    0.3,
    "Via drill",
  );
  range(
    v,
    "viaOuterdiameterMin",
    "viaOuterdiameterDefault",
    "viaOuterdiameterMax",
    Math.max(0.6, v.viaInnerdiameterMin + 0.15),
    Math.max(0.6, v.viaInnerdiameterDefault + 0.15),
    "Via pad",
  );
  function clearance(row, column, value) {
    const r = spacing.row.indexOf(row);
    const c = spacing.column.indexOf(column);
    const cells = tables["1"].content[r];
    if (!Array.isArray(cells) || c < 0)
      throw new Error("Missing matrix entry: " + row + "/" + column);
    floorAt(cells, c, value, row + "/" + column);
  }
  clearance("Track", "Track", 0.15);
  for (const boundary of ["Board Outline", "Slot Region"]) {
    for (const copper of [
      "Track",
      "SMD Pad",
      "TH Pad",
      "SMD Test Point",
      "TH Test Point",
      "Via",
      "Fill Region/Teardrop",
      "Copper/Plane Zone",
    ])
      clearance(boundary, copper, 0.3);
  }
  const apply = args.apply === true && !customBindings;
  if (args.apply === true && customBindings)
    report.globalWriteSkipped = "含网络专属约束，保留当前默认规则";
  if (apply && changes.length) {
    if (!(await drc.overwriteCurrentRuleConfiguration(config)))
      throw new Error("DRC write failed");
    const after = (await drc.getCurrentRuleConfiguration()).config;
    const equivalent = (a, b) => {
      if (typeof a === "number")
        return Number.isFinite(b) && Math.abs(a - b) <= toleranceMm;
      if (!a || typeof a !== "object") return a === b;
      return (
        b &&
        typeof b === "object" &&
        Object.keys(a).every((k) => equivalent(a[k], b[k]))
      );
    };
    if (
      !equivalent(track, after.Physics.Track[trackKey]) ||
      !equivalent(via, after.Physics["Via Size"][viaKey]) ||
      !equivalent(spacing, after.Spacing["Safe Spacing"][spacingKey])
    ) {
      throw new Error("DRC readback differs. Inspect current configuration.");
    }
  }
  report.changes = changes;
}
if (!blockers.length) {
  try {
    await configure();
  } catch (error) {
    if (args.apply === true) throw error;
    blockers.push(String(error));
  }
}
report.configuration = {
  requested: args.apply === true ? "apply" : "preview",
  blockers,
};
// Compare routed copper to the prototype targets independently of the active DRC profile.
const mil = 0.0254;
const point = (x, y) => [x * mil, y * mil];
const location = (p) => ({ x: round(p[0]), y: round(p[1]) });
const refs = (o) => ({
  id: o.primitiveId,
  net: o.net || "",
  layer: layerNames.get(o.layer) || (o.layer === 11 ? "板框" : "跨层"),
});
const delta = (a, b) => [a[0] - b[0], a[1] - b[1]];
const dot = (a, b) => a[0] * b[0] + a[1] * b[1];
const cross = (a, b) => a[0] * b[1] - a[1] * b[0];
const along = (a, v, t) => [a[0] + v[0] * t, a[1] + v[1] * t];
function nearest(a, b, c, d) {
  const u = delta(b, a),
    v = delta(d, c),
    w = delta(c, a);
  const den = cross(u, v);
  if (Math.abs(den) > 1e-14) {
    const t = cross(w, v) / den,
      s = cross(w, u) / den;
    if (t >= 0 && t <= 1 && s >= 0 && s <= 1)
      return { distance: 0, at: along(a, u, t) };
  }
  let best;
  for (const [p, q, vec] of [
    [a, c, v],
    [b, c, v],
    [c, a, u],
    [d, a, u],
  ]) {
    const t = Math.max(
      0,
      Math.min(1, dot(delta(p, q), vec) / (dot(vec, vec) || 1)),
    );
    const foot = along(q, vec, t),
      gap = delta(p, foot),
      distance = Math.hypot(...gap);
    if (!best || distance < best.distance)
      best = { distance, at: along(foot, gap, 0.5) };
  }
  return best;
}
// Signed sweep in the PCB coordinate system. Limit chord sagitta to 0.0002 mm.
const sag = 0.0002;
function appendArc(points, end, angle) {
  const a = points[points.length - 1],
    chord = delta(end, a),
    length = Math.hypot(...chord);
  const sweep = (angle * Math.PI) / 180;
  if (!length || !Number.isFinite(sweep) || !sweep || Math.abs(angle) >= 360)
    throw Error("unsupported arc");
  const k = 0.5 / Math.tan(sweep / 2);
  const center = [
    (a[0] + end[0]) / 2 - chord[1] * k,
    (a[1] + end[1]) / 2 + chord[0] * k,
  ];
  const d = delta(a, center),
    radius = Math.hypot(...d),
    start = Math.atan2(d[1], d[0]);
  const n = Math.ceil(
    Math.abs(sweep) /
      Math.min(Math.PI / 2, 2 * Math.acos(Math.max(-1, 1 - sag / radius))),
  );
  if (!Number.isFinite(n) || n > 100000)
    throw Error("arc subdivision out of range");
  for (let i = 1; i < n; i++) {
    const theta = start + (sweep * i) / n;
    points.push([
      center[0] + radius * Math.cos(theta),
      center[1] + radius * Math.sin(theta),
    ]);
  }
  points.push(end);
}
function path(o) {
  if (o.primitiveType === "Line" || o.primitiveType === "Arc") {
    const points = [point(o.startX, o.startY)],
      end = point(o.endX, o.endY);
    if (o.primitiveType === "Arc") appendArc(points, end, o.arcAngle);
    else points.push(end);
    return points;
  }
  const data = o.polygon.polygon;
  if (data[0] === "CIRCLE" && data.length === 4 && data[3] > 0) {
    const [_, x, y, r] = data;
    const points = [point(x + r, y)];
    appendArc(points, point(x - r, y), 180);
    appendArc(points, points[0], 180);
    return points;
  }
  if (data[0] === "R" && data[5] === 0 && !data[6]) {
    const [_, x, y, w, h] = data;
    return [
      point(x, y),
      point(x + w, y),
      point(x + w, y - h),
      point(x, y - h),
      point(x, y),
    ];
  }
  const points = [point(data[0], data[1])];
  let command,
    i = 2;
  while (i < data.length) {
    if (typeof data[i] === "string") command = data[i++];
    if (command === "L") {
      points.push(point(data[i], data[i + 1]));
      i += 2;
    } else if (command === "ARC") {
      appendArc(points, point(data[i + 1], data[i + 2]), data[i]);
      i += 3;
    } else throw Error("unknown path command " + command);
  }
  if (points.length < 2 || points.some((p) => !p.every(Number.isFinite)))
    throw Error("invalid path");
  return points;
}
const tracks = [],
  edges = [],
  vias = [],
  rings = [];
const seen = new Map();
function segment(o, a, b, radius, curved) {
  return {
    o,
    a,
    b,
    radius,
    curved,
    left: Math.min(a[0], b[0]) - radius,
    right: Math.max(a[0], b[0]) + radius,
    low: Math.min(a[1], b[1]) - radius,
    high: Math.max(a[1], b[1]) + radius,
  };
}
const routed = [
  ...(await eda.pcb_PrimitiveLine.getAll()),
  ...(await eda.pcb_PrimitiveArc.getAll()),
  ...(await eda.pcb_PrimitivePolyline.getAll()),
];
const multilayer = [4, 6].includes(layerCount);
function fee(value) {
  return multilayer && value + toleranceMm < 0.0889
    ? "可能触发多层细线工艺费"
    : undefined;
}
function issue(o, at, rule, actual, limit, cost) {
  return {
    ...refs(o),
    positionMm: location(at),
    rule,
    actualMm: round(actual),
    limitMm: limit,
    feeRisk: cost,
  };
}
for (const o of routed) {
  const boundary = o.layer === 11;
  if (!boundary && !layerNames.has(o.layer)) continue;
  try {
    const points = path(o),
      width = o.lineWidth * mil;
    const curved =
      o.primitiveType === "Arc" ||
      !!o.polygon?.polygon?.some((v) => v === "ARC" || v === "CIRCLE");
    const b = assigned.get(o.net);
    const target = b?.minWidthMm ?? 0.15;
    if (!boundary && width + toleranceMm < target)
      findings.push(issue(o, points[0], "线宽", width, target, fee(width)));
    else if (!boundary && fee(width))
      findings.push(
        issue(o, points[0], "细线费用复核", width, 0.0889, fee(width)),
      );
    for (let i = 1; i < points.length; i++)
      (boundary ? edges : tracks).push(
        segment(o, points[i - 1], points[i], boundary ? 0 : width / 2, curved),
      );
    if (
      boundary &&
      Math.hypot(...delta(points[0], points[points.length - 1])) < toleranceMm
    )
      rings.push(points);
    else if (boundary)
      report.limitations.push("非独立闭合板框仅检查边距：" + o.primitiveId);
  } catch (error) {
    report.limitations.push(o.primitiveId + " " + error);
  }
}
for (const o of await eda.pcb_PrimitiveVia.getAll()) {
  const p = point(o.x, o.y),
    drill = o.holeDiameter * mil,
    pad = o.diameter * mil;
  vias.push(segment(o, p, p, pad / 2, false));
  if (drill + toleranceMm < 0.3)
    findings.push(issue(o, p, "过孔孔径", drill, 0.3, "小孔可能收费"));
  if (pad + toleranceMm < 0.6)
    findings.push(issue(o, p, "过孔焊盘直径", pad, 0.6));
  if (pad - drill + toleranceMm < 0.1)
    findings.push(issue(o, p, "过孔单边环宽", (pad - drill) / 2, 0.05));
  if (o.viaType === 1)
    findings.push({
      ...refs(o),
      positionMm: location(p),
      rule: "盲埋孔",
      feeRisk: "特殊工艺需核价",
    });
}
function compare(a, b, limit, rule) {
  const margin = limit + 2 * sag;
  if (
    a.right + margin < b.left ||
    b.right + margin < a.left ||
    a.high + margin < b.low ||
    b.high + margin < a.low
  )
    return;
  const near = nearest(a.a, a.b, b.a, b.b),
    gap = near.distance - a.radius - b.radius;
  const uncertainty = (Number(a.curved) + Number(b.curved)) * sag;
  if (gap - uncertainty + toleranceMm >= limit) return;
  const key = [rule, ...[a.o.primitiveId, b.o.primitiveId].sort()].join("|");
  if (seen.has(key) && seen.get(key).actualMm <= gap) return;
  const hit = issue(
    a.o,
    near.at,
    rule,
    gap,
    limit,
    rule === "异网线距" ? fee(gap - uncertainty) : undefined,
  );
  hit.other = refs(b.o);
  if (uncertainty) hit.approximationMm = uncertainty;
  if (rule === "铣边退铜" && gap - uncertainty + toleranceMm < 0.2)
    hit.manufacturingLimitMm = 0.2;
  seen.set(key, hit);
}
tracks.sort((a, b) => a.left - b.left);
for (let i = 0; i < tracks.length; i++) {
  const a = tracks[i];
  for (
    let j = i + 1;
    j < tracks.length && tracks[j].left < a.right + 0.15 + 2 * sag;
    j++
  ) {
    const b = tracks[j];
    if (
      a.o.layer !== b.o.layer ||
      a.o === b.o ||
      (a.o.net && a.o.net === b.o.net)
    )
      continue;
    compare(a, b, 0.15, "异网线距");
  }
}
if (!edges.length) report.limitations.push("缺少可解析板框，无法确定退铜");
function insideRing(p, ring) {
  let inside = false;
  for (let i = 1; i < ring.length; i++) {
    const a = ring[i - 1],
      b = ring[i];
    if (
      a[1] > p[1] !== b[1] > p[1] &&
      p[0] < ((b[0] - a[0]) * (p[1] - a[1])) / (b[1] - a[1]) + a[0]
    )
      inside = !inside;
  }
  return inside;
}
const outside = new Set();
const closed = rings.length && !report.limitations.length;
for (const s of [...tracks, ...vias]) {
  for (const e of edges) compare(s, e, 0.3, "铣边退铜");
  if (
    closed &&
    !outside.has(s.o.primitiveId) &&
    rings.filter((r) => insideRing(s.a, r)).length % 2 === 0
  ) {
    outside.add(s.o.primitiveId);
    findings.push({
      ...refs(s.o),
      positionMm: location(s.a),
      rule: "位于板框外或开槽内",
    });
  }
}
// Estimate the board-level density for one unambiguous closed outer contour.
if (closed && rings.length === 1) {
  const ring = rings[0];
  let twiceArea = 0;
  for (let i = 1; i < ring.length; i++)
    twiceArea += cross(ring[i - 1], ring[i]);
  const areaMm2 = Math.abs(twiceArea) / 2;
  const pads = await eda.pcb_PrimitivePad.getAll();
  const drilledPads = pads.filter(
    (p) => p.hole && p.hole[0] === "ROUND" && p.hole[1] > 0,
  );
  if (areaMm2 > 0) {
    const holes = vias.length + drilledPads.length;
    const perM2 = Math.round((holes * 1000000) / areaMm2);
    report.drillDensity = {
      holes,
      areaMm2: round(areaMm2),
      perM2,
      basis: "过孔和圆形焊盘孔，按板框面积估算",
    };
    if (holes * 1000000 > 150000 * areaMm2)
      findings.push({
        rule: "整板钻孔密度",
        feeRisk: "可能产生超量钻孔费",
        perM2,
        limitPerM2: 150000,
        scope: "整板",
      });
  }
} else {
  report.drillDensity = { status: "需用钻孔文件及计价面积核对" };
}
for (const hit of seen.values()) findings.push(hit);
report.coverage = {
  routeObjects: new Set(tracks.map((s) => s.o.primitiveId)).size,
  vias: vias.length,
  outlineObjects: new Set(edges.map((e) => e.o.primitiveId)).size,
};
try {
  const native = await drc.checkDetailed();
  report.nativeDrc = {
    state: native.state,
    failedItems: native.failedItems,
    total: native.totalCount,
    violations: native.violations.slice(offset, offset + limit).map((v) => ({
      rule: v.errorType,
      config: v.ruleName,
      layers: v.layerIds,
      object: v.obj1,
      other: v.obj2,
      objectType: v.obj1Type,
      otherType: v.obj2Type,
      actualMm: Number.isFinite(v.minDistance)
        ? round(v.minDistance * 10 * mil)
        : null,
      requiredMm: Number.isFinite(v.clearance)
        ? round(v.clearance * 10 * mil)
        : null,
      positionMm: v.position
        ? location(point(v.position.x, v.position.y))
        : null,
      detail: v.explanation,
    })),
  };
} catch (error) {
  report.limitations.push("编辑器 DRC 检查未完成：" + error);
}
report.findingCount = findings.length;
findings.sort(
  (a, b) =>
    Number(!!b.feeRisk) - Number(!!a.feeRisk) ||
    String(a.id ?? a.layer).localeCompare(String(b.id ?? b.layer)) ||
    a.rule.localeCompare(b.rule) ||
    String(a.other?.id ?? "").localeCompare(String(b.other?.id ?? "")),
);
report.countsByRule = {};
for (const f of findings)
  report.countsByRule[f.rule] = (report.countsByRule[f.rule] ?? 0) + 1;
report.findings = findings.slice(offset, offset + limit);
report.page = {
  offset,
  limit,
  nextOffset:
    offset + limit < Math.max(findings.length, report.nativeDrc?.total ?? 0)
      ? offset + limit
      : null,
};
if (args.repairContext === true) {
  // Supply the repair planner with the same flattened geometry used by the audit.
  const pack = (s) => [s.o.primitiveId, s.a, s.b, s.radius];
  const objects = [...new Set([...tracks, ...vias].map((s) => s.o))];
  report.geometry = {
    ruleConfig: (await drc.getCurrentRuleConfiguration()).config,
    nativeNetRules: rawRules,
    projectConstraints: constraintInput,
    objects: objects.map((o) => ({
      id: o.primitiveId,
      type: o.primitiveType,
      net: o.net,
      layer: o.layer,
      locked: o.primitiveLock,
      lineWidth: o.lineWidth,
      holeDiameter: o.holeDiameter,
      diameter: o.diameter,
      x: o.x,
      y: o.y,
      startX: o.startX,
      startY: o.startY,
      endX: o.endX,
      endY: o.endY,
      viaType: o.viaType,
    })),
    tracks: tracks.map(pack),
    edges: edges.map(pack),
    rings,
    closed: !!closed,
    pads: (await eda.pcb_PrimitivePad.getAll()).map((p) => ({
      id: p.primitiveId,
      net: p.net,
      layer: p.layer,
      x: p.x,
      y: p.y,
      pad: p.pad,
    })),
  };
}
return report;
