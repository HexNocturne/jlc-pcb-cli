# 单节锂电充电终止和电源切换

夹具来自一块两层 TLC555 呼吸灯板。J1 的 5 V 经 D1 供给 VSYS，MCP73831T-2ACI/OT 的 BAT 引脚接电芯；P 沟道 Q1 的源极接 VSYS、漏极接 VBAT、栅极接 VBUS。USB 稳定时灯负载与充电器的电流检测支路分开。迁移到其他电路前，先核清芯片后缀、终止条件、每一支路的方向、栅极的关断和放电路径以及实际负载波形。

## 运行

从技能目录执行。夹具包含可编辑的原生原理图和已用 ngspice 求解的四档 LED 电流波形，可在本地独立回归。运行器在临时目录冷启动嘉立创 EDA，执行原理图 ERC，导出当前页 JLCEDA 网表。它会按全部器件、封装和引脚连接核对电路签名，并校验波形摘要。

~~~sh
python3 regressions/power-path/run.py --cli "$eda_cli" --out rerun-power
~~~

用呼吸灯工程自身的网表复验时，把同一次运行的网表、LED 波形和求解报告传给下列入口。新输出目录保留充电与切换两组独立结果。使用其他板或芯片时，修改相应模型、连接检查、负载以及验收门限，再建立该板的基准。

~~~sh
python3 regressions/power-path/run.py \
  --netlist rerun/production/schematic-netlist.json \
  --waveform rerun/simulation/last-cycle.csv \
  --waveform-report rerun/simulation/results.json \
  --out checked-power
~~~

## 判读结果

- **带载充电**　按芯片实际感测的电流判定恒流、恒压、终止和再充电。将充电器 BAT 引脚电流、电芯净电流和系统电流分别记录。比较灯开、灯关、脉动灯误接电池和持续电池负载。即使 LED 峰值大于终止门限，低谷也可能持续足够久而触发判停。所用示例电芯的容量、阻抗、极化和初始 SOC 均应随报告保存。
- **插入和拔出**　注明电池电压、负载所处相位、输入电源阻抗、VBUS 及 VSYS 电容、插拔边沿和端口负载。区分拔掉线缆的高阻端口与仍相连但已失电的上游端口。记录 VSYS 最小值、相对 VBAT 的跌落以及跌破功能电压的持续时间。
- **反向电流**　说明正方向和观察点。分别报告充电器正常向电池充电、经功率路径意外流入电池、以及电池向 USB 端口回送的电流。端口刚掉电时 C1 的存储电荷可产生显著脉冲，须结合路径电流、电荷积分和稳态尾值判断来源。
- **适用边界**　20 kΩ 对应约 50 mA 标称充电电流。厂家终止电流比的范围在 2–10 kΩ 给出，这块板的 3.75 mA 仅为典型值外推。端口断电时的漏电对温度和外部阻抗敏感。将模型的设计筛查结果、夹具回归通过情况及实物测量分别记录。[Microchip MCP73831/2 数据表](https://ww1.microchip.com/downloads/en/DeviceDoc/MCP73831-Family-Data-Sheet-DS20001984H.pdf)

完整的[充电状态机、示例电芯和对照工况](../regressions/power-path/charging.md)与[切换模型、16 项敏感性工况和测量定义](../regressions/power-path/switching.md)随夹具维护。外层入口的 `regressionStatus` 表示是否复现已知正常行为及故障，`nominalSwitchScreen` 与 `sensitivitySwitchScreen` 分别记录标称和参数敏感性筛查。单独运行 `switch.py` 时，设计超限返回 1。报告保留超限工况和数值。
