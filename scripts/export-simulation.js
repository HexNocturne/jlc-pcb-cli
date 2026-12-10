// Run with LCEDA-Pro invoke. Activate the simulation page before calling.
const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
if (!doc) throw Error("请先激活待导出的仿真图页");
const file = await eda.sch_ManufactureData.getSimulationNetlistFile("analysis", "Ngspice");
if (!file || !file.size) throw Error("当前图页未导出 Ngspice 仿真网表；核对图页类型、模型和引脚映射");
const deck = await file.text();
if (!deck.trim()) throw Error("仿真网表为空");
return { documentUuid: doc.uuid, name: file.name, netlist: deck };
