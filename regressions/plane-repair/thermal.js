const tab=await eda.dmt_EditorControl.openDocument(__CLI__.args.uuid);
if (!await eda.dmt_EditorControl.waitForDocumentReady(tab,20000)) throw Error("PCB not ready");
// A finite copper pour makes all four spokes part of the return-current path.
const thermal={connectionMethod:"Divergent",divergenceSpacing:20,divergenceLineWidth:6,divergenceAngle:0};
for (const [name,x,heat] of [["HOT",400,thermal],["COLD",820,{connectionMethod:"Direct-connected"}]]) {
  await eda.pcb_PrimitivePad.create(1,name,x,330,0,["RECT",80,80,0],"GND",null,0,0,0,false,1,undefined,null,heat);
  await eda.pcb_PrimitivePad.create(1,name,x,115,0,["RECT",80,80,0],"VCC",null,0,0,0,false,1);
}
await eda.pcb_PrimitiveLine.create("VCC",1,400,115,820,115,50);
const area=eda.pcb_MathPolygon.createPolygon([270,220,"L",915,220,915,480,270,480,270,220]);
await eda.pcb_PrimitivePour.create("GND",1,area,"solid",true,"Return",0,1,false);
// A ground stitching via gives the native exporter physical artwork on all four layers.
await eda.pcb_PrimitiveVia.create("GND",730,350,16,36);
await eda.pcb_PrimitiveLine.create("GND",1,730,350,820,330,15);
await eda.pcb_PrimitivePour.rebuildAllCopperRegions();
return await eda.pcb_Document.save();
