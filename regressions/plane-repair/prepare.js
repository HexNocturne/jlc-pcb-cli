// Add broad top landing copper for manufacturing-feasible, off-contact parallel vias.
for (const [net,y] of [["VCC",165],["GND",420]]) {
  for (const [xa,xb,cy] of [[88,202,y],[805,915,y-32],[805,915,y+32]]) {
    const corners=[xa,cy-26,"L",xb,cy-26,xb,cy+26,xa,cy+26,xa,cy-26];
    const polygon=eda.pcb_MathPolygon.createPolygon(corners);
    await eda.pcb_PrimitiveFill.create(1,polygon,net,0);
  }
}
return await eda.pcb_Document.save();
