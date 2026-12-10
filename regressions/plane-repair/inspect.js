// Independent readback of all fixture primitives, its native DRC and CAM files.
const doc=await eda.dmt_SelectControl.getCurrentDocumentInfo();
const src=await eda.sys_FileManager.getDocumentSource();
const keep=new Set(["PAD","PAD_NET","VIA","LINE","POLY","FILL","POUR","LAYER_PHYS","NET"]);
const records={};
for (const line of src.split("\n")) {
  if (!line.includes("||")) continue;
  const sep=line.indexOf("||"), key=line.slice(0,sep), row=line.slice(sep+2).trimEnd();
  const header=JSON.parse(key);
  if (!keep.has(header.type)) continue;
  records[header.type+":"+header.id]=JSON.parse(row.endsWith("|")?row.slice(0,-1):row);
}
const runs=await eda.pcb_Drc.checkDetailed();
const drc={total:runs.totalCount,failedItems:runs.failedItems,items:runs.violations.map(v=>({kind:v.errorType,rule:v.ruleName,
  ids:[v.obj1,v.obj2].filter(Boolean).sort(),layers:v.layerIds,position:v.position}))};
const m=eda.pcb_ManufactureData;
const bytes=new Uint8Array(await (await m.getGerberFile("verify")).arrayBuffer());
let raw=""; for(let i=0;i<bytes.length;i+=8192) raw+=String.fromCharCode(...bytes.subarray(i,i+8192));
return {uuid:doc.uuid,records,drc,ipc:await (await m.getIpcD356AFile("verify")).text(),gerber:btoa(raw)};
