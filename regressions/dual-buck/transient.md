# 两路开关纹波与负载阶跃

本回归从嘉立创 EDA 的 JLCEDA 网表读取 U2/U3 的物理引脚、FSW 接地、输入去耦、输出电容、电感、反馈电阻和 eFuse ILM。铜形报告确认这些元件属于实际换流单元，列出 PVIN、PGND 和 SW 的实际铜路径。按 Gerber、叠层和已验证的 IPC 镀孔计算得到的直流供电和回流电阻作为输入。输出反馈取本地电容处，报告中的输出电压取 J3 负载端，计入铜与回流的压降。

从本目录执行。实际工程先通过技能入口获取活动 EDA 会话的三份输入。用 `--limits` 传入预算给出的标称同档等载电流。9 V 留出稳态余量，12 V 和 15 V 采用预算核准的 3 A 或限流结果。

~~~sh
python3 transient.py --netlist live/schematic-netlist.json --layout live/layout.json \
  --copper live/copper.json --limits live/step-limits.json --out pwm-run
python3 check_transient.py --netlist live/schematic-netlist.json --layout live/layout.json \
  --copper live/copper.json
~~~

## 模型和筛查条件

- 使用每周期采样的外压 PI 与限幅电流控制器近似供电响应，PWM 频率固定为 2.5 MHz，MOSFET 采用导通电阻与线性重叠损耗。基准模型用约 25 kHz 的外环带宽，敏感性用 18 kHz。模型包含 80 ns 近似最短导通、峰值限流、低压区的电流折返和输入欠压停机。实际 TPS62130A 的内部 DCS-Control 补偿和轻载脉冲模式需外部模型或测量。
- 各路 10.2 µF 标称输入与 44 µF 标称输出由网表求和。标称有效值均取 65%，敏感性分别取 45% 和 42%，另外改变电感容差、导通电阻、等效 ESR 和电缆电阻。实际 15 V 输入和 5 V 输出的 MLCC 降容取决于生产料号。引线与接地弹簧的寄生电感、边沿振铃、共享地高频耦合和磁耦合留给实测。
- 正常运行模型采用正电阻供电。用保护器 ILM 近似输入电流的上限，超限时间作为设计告警。模型发生欠压时暂停本路 PWM，达到输入恢复门限时重新计算。实际 TPS259474A 的限流判定、短路期间关断与自动重试，以及电源自身的保护状态，需要上电/切档验证和样板测量。发生供电塌陷时，输出不出具稳态纹波值。
- 每档在 0.5 A 基础负载下改变一个或两个支路，阶跃沿 5 µs、高载保持 360 µs。名义测试覆盖同相和半周期偏相，压力测试使用同相。实际振荡器频差会扫过中间相位。两路满载目标随预算设置，第三轨设空载。比较升载最低值、卸载最高值、未阶跃路的附加扰动，以及高载稳定后 22 个周期的 J3 电压峰峰值。表中的 20 MHz 读数由单极低通探头模型获得，不包含开关振铃。±5% 瞬态、±3% 高载稳态是工程筛查，输入源和器件温度必须另列。
- 用显式中点法从开关边沿切分时间积分。16 与 32 个子步的对照评估离散误差。该误差只描述本等效模型的数值收敛。控制环假设和装配料号主导与实测的差异。

器件边界见 [TI TPS62130A 数据表 §7.5 与 §8.4](https://www.ti.com/lit/ds/symlink/tps62130a.pdf)、[TPS25947 数据表](https://www.ti.com/lit/ds/symlink/tps25947.pdf) 与 [Coilcraft XAL5030-222](https://www.coilcraft.com/en-us/products/power/high-voltage-inductors/xal/xal50xx/xal5030-222/)。
