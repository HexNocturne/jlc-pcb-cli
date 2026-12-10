# CH224A 和双 TPS62130A 配电板仿真

用同一份冷启动的原生原理图和 PCB 快照驱动时序、开关和热筛查。夹具为已验证的三轨板 Rev A，PG 低有效开漏，经反相使能 TPS259474A，eFuse PG 开启 U2（5 V），U2 PG 开启 U3（3.3 V）。受保护的 VPD 也引到 J3。三档按 9、12、15 V 各 3 A 的参考适配器建模。实际 PDO、线缆电阻和端子接触应以测量替换。

## 运行

~~~sh
.venv/bin/python regressions/dual-buck/run.py --cli "$eda_cli" --out work/dual-buck-001
.venv/bin/python regressions/dual-buck/run.py --cli "$eda_cli" --project /path/to/PDU.eprj3 --out work/pdu-001
~~~

依赖见 `scripts/plane-requirements.txt`。两个入口使用独立本地工程副本，有图纸错误、PCB DRC 失败、网表逐脚不符或关键铜形读回缺失时中止。开放板型或芯片更换时，更新组件、引脚、网络、布局规则和模型参数。长时间求解时依次查看 native、layout、copper、budget、sequence 和 transient 的输出。复算同一采集可用 `--native`，复用铜阻需再传 `--copper` 且输入摘要完全相符。

## 测量方法和适用边界

- 从同一 PCB 读取实际铜厚、钻孔和铜层，同时导出 Gerber 与 IPC-D-356A。以 20 °C 铜、25 µm 孔壁及有限焊盘接触求静态电阻矩阵。USB 插座的两个触点对按均分处理，机壳的并联接地镀槽孔壁未计入。输入从 eFuse 的输出和本地地到两个输入大电容及第三轨端子，输出从两个滤波电容到 J3。报告保留跨支路互阻、各端点、网格变化和输入摘要。几何边界取 2 µm 网格，双分辨率及 KCL 用于排除数值错误。
- 时序模型区分 eFuse 的 VPD 检测阈值、充分导通、稳态过流断路及重试。检查 CH224A PG 保持和释放的六向切档、丢失请求档和 9 V 满载负例。PG 释放窗口和母线斜率是独立场景参数，计算不解码 USB PD 报文。分开标出实际引出的 PG 与根据模型推算的内部就绪状态。
- 开关模型求两个同步降压环路、公共输入纹波和 J3 端子响应。比较同时和独立阶跃、相同和半周期错位、不同有效电容和供电阻抗。保留原始波形和 20 MHz 带宽读数。行为模型采用固定频率及假设的反馈动态，结果用于工程筛查。轻载 PFM、厂家专有补偿、寄生振铃、器件磁互感和探头接地回路另做样机测量。[TPS62130A 数据表](https://www.ti.com/lit/ds/symlink/tps62130a.pdf)
- 热预算闭合输出功率、两路开关损耗、电感损耗、电源和地铜损、eFuse 与线缆损耗。对照 PDO、3 A 连接器、eFuse 断路阈值及结温，给出第三轨余量和两路等电流上限。使用数据表曲线校准损耗，θ 参数和板间耦合均为假设。过温工况的计算值只用于筛查，样机测量需覆盖环境温度、气流、壳体和铜厚。[TPS25947 数据表](https://www.ti.com/lit/ds/symlink/tps25947.pdf) · [XAL5030-222](https://www.coilcraft.com/en-us/products/power/high-voltage-inductors/xal/xal50xx/xal5030-222/)

`checks.json` 的通过表示数值和故障回归成立。降档暂态掉电、纹波或阶跃超线、过流和温升由各自工程报告保留。按网络表记录负载位置、当前 PDO、电流预算和实际电压，后续把样机数据与同一条件的模型输出关联。

补充阅读 [PG/EN 与 PD 切档](../regressions/dual-buck/sequence.md)、[开关纹波与负载阶跃](../regressions/dual-buck/transient.md)及[持续负载和温升](../regressions/dual-buck/thermal.md)。

## Rev B 对比回归

~~~sh
.venv/bin/python regressions/dual-buck/rev-b.py --cli "$eda_cli" --out work/pdu-rev-b-001
~~~

默认从两个随 skill 维护的工程冷打开，核对原理图与 PCB 的原生网表、ERC/DRC、Gerber、钻孔和 IPC。传入 `--project` 可用同拓扑的 Rev B 工程取代夹具。离线复算传入 `--a-native`、`--b-native`，也可按采集文件哈希复用各自的铜阻报告。

Rev B 由 PG 撤销触发 470 Ω VPD 泄放，最短关断由单稳态保持，泄放同时钳低 eFuse EN。脚本从原生网表验证比较器、单稳态、逻辑门和两个 MOSFET 逐脚连接，读取定时 RC、电阻、输出电容及软启动值。六向切档覆盖 PG 保持和释放。15→9 V 另覆盖 5/20/50 ms PG 空窗、电容和电阻容差。布局有三套盘中热孔局部规则。生产文件仍通过完整铜连通与孔位检查。

阶跃从 0.5 A 同时切入各档，比较 Rev A/B 的相同负载，再覆盖 Rev B 标称和保守降额、两种 PWM 相位、输出设定偏差、单路 3 A 及保守超载。热分析分别输出改板后实铜搭配原热阻与目标热阻的值。热阻、PD 过渡、器件控制环路和 MLCC 有效电容需用首板校准。完整用例和两种角点的固定条件见[回归说明](../regressions/dual-buck/rev-b.md)。
