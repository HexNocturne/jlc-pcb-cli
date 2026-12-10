// All fixture coordinates are LCEDA mil. The public check accepts millimetres.
const { pcbUuid, layers, openReturn }=__CLI__.args;
const tab=await eda.dmt_EditorControl.openDocument(pcbUuid);
if (!await eda.dmt_EditorControl.waitForDocumentReady(tab,20000)) throw Error("PCB not ready");
function polygon(points) {
  const [first,...rest]=points;
  return eda.pcb_MathPolygon.createPolygon([...first,"L",...rest.flat(),...first]);
}
async function fill(net,layer,points) {
  await eda.pcb_PrimitiveFill.create(layer,polygon(points),net,0);
}
const planes= [
  {net:"VCC",cy:165,layer:15,left:300,right:550},
  {net:"GND",cy:420,layer:layers===4?16:17,left:585,right:785}
];
for (const {net,cy,layer,left,right} of planes) {
  const low=cy-72,high=cy+72,under=cy-12,over=cy+12;
  if (openReturn && net==="GND") {
    // Remove the neck, keeping exactly the same ports and independent IPC labels on each side.
    for (const [x1,x2] of [[85,left],[right,915]]) {
      await fill(net,layer,[[x1,low],[x2,low],[x2,high],[x1,high]]);
    }
  } else {
    await fill(net,layer,[[85,low],[left,low],[left,under],[right,under],[right,low],[915,low],
                          [915,high],[right,high],[right,over],[left,over],[left,high],[85,high]]);
  }
  for (const [pin,x,viaX,y] of [["S",110,160,cy],["A",890,840,cy-32],["B",890,840,cy+32]]) {
    await eda.pcb_PrimitiveVia.create(net,viaX,y,18,44);
    await eda.pcb_PrimitiveLine.create(net,1,x,y,viaX,y,35);
    await eda.pcb_PrimitivePad.create(1,pin,x,y,0,["RECT",44,44,0],net,null,0,0,0,false,1);
  }
}
if (!await eda.pcb_Document.save()) throw Error("save failed");
const mm=0.0254;
const stack=await eda.pcb_Layer.getStackup();
const vias=(await eda.pcb_PrimitiveVia.getAll()).map(v=>({id:v.primitiveId,net:v.net,x:v.x*mm,y:v.y*mm,holeMm:v.holeDiameter*mm}));
const fills=(await eda.pcb_PrimitiveFill.getAll()).map(f=>({id:f.primitiveId,net:f.net,layer:f.layer}));
const ipc=await eda.pcb_ManufactureData.getIpcD356AFile("power-planes");
const gerber=await eda.pcb_ManufactureData.getGerberFile("power-planes");
let bytes=new Uint8Array(await gerber.arrayBuffer()),raw="";
for(let i=0;i<bytes.length;i+=8192) raw+=String.fromCharCode(...bytes.subarray(i,i+8192));
return {stack,vias,fills,ipc:await ipc.text(),gerber:btoa(raw)};
