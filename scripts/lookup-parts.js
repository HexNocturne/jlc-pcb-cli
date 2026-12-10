// Query the LCSC catalog through the active LCEDA Pro client, without modifying its project.
const args = __CLI__.args;
const queries = args.queries;
if (!Array.isArray(queries) || queries.length < 1 || queries.length > 20)
  throw Error("queries requires 1–20 entries");
const keywords = new Set();
for (const query of queries) {
  if (typeof query.keyword !== "string" || !query.keyword.trim() || query.keyword.length > 120)
    throw Error("Each query needs a non-empty keyword");
  if (keywords.has(query.keyword)) throw Error("Repeated keyword: " + query.keyword);
  keywords.add(query.keyword);
  if (!Number.isInteger(query.limit ?? 5) || (query.limit ?? 5) < 1 || (query.limit ?? 5) > 20)
    throw Error("limit must be an integer in 1–20");
}
const api = eda.lib_Device;
const libraryUuid = await eda.lib_LibrariesList.getSystemLibraryUuid();
if (!libraryUuid) throw Error("The native system library is unavailable");

function item(x) {
  const props = x.otherProperty ?? x.property?.otherProperty ?? x.attributes ?? {};
  return {
    title: x.name ?? x.displayTitle ?? null,
    manufacturer: x.manufacturer ?? x.property?.manufacturer ?? props.Manufacturer ?? null,
    mpn: x.manufacturerId ?? x.property?.manufacturerId ?? props["Manufacturer Part"] ?? null,
    supplier: x.supplier ?? x.property?.supplier ?? props.Supplier ?? null,
    code: x.supplierId ?? x.property?.supplierId ?? props["Supplier Part"] ?? null,
    deviceUuid: x.uuid ?? null,
    libraryUuid: x.libraryUuid ?? libraryUuid,
    footprint: x.footprint?.name || x.footprint?.displayTitle || x.footprintName || props["Supplier Footprint"] || null,
    footprintUuid: x.footprint?.uuid ?? x.footprintUuid ?? null,
    model: x.model3D?.name ?? x.model3DName ?? props["3D Model Title"] ?? null,
    modelUuid: x.model3D?.uuid ?? x.model3DUuid ?? props["3D Model"] ?? null,
    datasheet: props.Datasheet ?? null,
    smtClass: props["JLCPCB Part Class"] ?? null,
    description: x.description ?? null,
    properties: props,
  };
}
const codes = queries.filter(q => /^C\d+$/i.test(q.keyword));
const textQueries = queries.filter(q => !/^C\d+$/i.test(q.keyword));
const results = new Map();
const warnings = [];
if (codes.length) {
  const hits = await api.getByLcscIds(codes.map(q => q.keyword.toUpperCase()), libraryUuid, true);
  if (!Array.isArray(hits)) throw Error("Native C-code lookup returned no result array");
  const normalized = hits.map(item);
  for (const q of codes) {
    const matching = normalized.filter(entry => entry.code?.toUpperCase() === q.keyword.toUpperCase());
    results.set(q.keyword, {keyword: q.keyword, method: "getByLcscIds", total: matching.length,
      candidates: matching.slice(0, q.limit ?? 5)});
  }
}
if (textQueries.length) {
  try {
    const hits = await api.batchSearchDevices({
      uid: "lcsc",
      queries: textQueries.map(q => ({wd: q.keyword, limit: q.limit ?? 5})),
    });
    if (!Array.isArray(hits)) throw Error("Native batch lookup returned no result array");
    const groups = new Map(hits.map(group => [group.wd, group]));
    for (const q of textQueries) {
      const group = groups.get(q.keyword);
      if (group && !Array.isArray(group.devices)) throw Error("Native batch lookup returned an invalid group");
      const candidates = (group?.devices ?? []).map(item);
      if (candidates.some(c => !c.code || !c.mpn))
        throw Error("Native batch lookup lacks manufacturer or supplier identifiers");
      results.set(q.keyword, {keyword: q.keyword, method: "batchSearchDevices",
        total: group?.total ?? 0, candidates});
    }
  } catch (err) {
    warnings.push("batchSearchDevices: " + String(err));
    // Limit concurrent online requests. Preserve an individual failure as evidence.
    for (let i = 0; i < textQueries.length; i += 4) {
      await Promise.all(textQueries.slice(i, i + 4).map(async q => {
        try {
          const rows = await api.search(q.keyword, libraryUuid, undefined, undefined, q.limit ?? 5, 1);
          if (!Array.isArray(rows)) throw Error("Native search returned no result array");
          results.set(q.keyword, {keyword: q.keyword, method: "search", total: null, candidates: rows.map(item)});
        } catch (error) {
          results.set(q.keyword, {keyword: q.keyword, method: "search", total: null,
            error: String(error), candidates: []});
        }
      }));
    }
  }
}
return {
  editorVersion: eda.sys_Environment.getEditorCurrentVersion(),
  libraryUuid, warnings, results: queries.map(q => results.get(q.keyword)),
};
