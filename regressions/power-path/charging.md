# 边充边亮与终止判据

本回归针对已绘制的 TLC555 单灯电路。它读取嘉立创 EDA 导出的 JLCEDA 原理图网表和基于该网表仿真的 LED 电流，检查充电器在灯持续呼吸时是否能进入终止状态。运行只用 Python 3 标准库。

从仓库根目录冷打开归档工程，并运行充电与切换两组用例。此联合入口还需要 ngspice 可执行文件或共享库。

~~~sh
python3 regressions/power-path/run.py --cli "$eda_cli" --out rerun-power
~~~

已取得同次原生网表、负载波形和求解报告时，可给联合入口传入 `--netlist`、`--waveform`、`--waveform-report` 离线复算。

```sh
python3 charge.py --netlist production/schematic-netlist.json --waveform simulation/last-cycle.csv --out charge
python3 check-entry.py --netlist production/schematic-netlist.json --waveform simulation/last-cycle.csv --out negative
```

退出码 0 表示全部定量判据通过，1 表示设计或工况存在差异，2 表示输入不足。每次选用独立输出目录。`results.json` 含两个输入的 SHA-256、检查过的实际引脚、条件、模型、各工况的 CC/CV 转换与终止事件。`charge-traces.csv` 每 60 秒记录一次充电器输出、电芯电流和电压。`lamp-cycle.csv` 将电芯接受电流固定在各自终止瞬间，逐点比较一完整灯周期的峰谷对充电器判停的影响。电芯电流以充入为正。

## 电路和器件依据

- J1 的 CC1 与 CC2 各有一只 5.1 kΩ 对地电阻。U1 的 VDD 接 VBUS，VBAT 接电芯，PROG 经 20 kΩ 到地。D1 从 VBUS 向 VSYS 导通。Q1 的栅、源、漏分别接 VBUS、VSYS、VBAT。USB 供电时假定 Q1 截止，R10 与呼吸灯由 VSYS 供电。
- MCP73831T-2ACI/OT 的 “2” 对应 4.20 V，AC 选项的终止电流典型为恒流的 7.5%，再充电阈值典型为 96.5% × 4.20 V。20 kΩ 对应 50 mA 恒流、3.75 mA 典型终止电流和 4.053 V 典型再充电阈值。数据表对终止电流比例上下限的测试条件为 2–10 kΩ，当前 20 kΩ 的模型按典型值求解。终止滤波的典型值为 1.3 ms，规格范围 0.4–3.2 ms。见原厂数据表第 3–5、14–15、26 页。[Microchip DS20001984H](https://www.microchip.com/content/dam/mchp/documents/APID/ProductDocuments/DataSheets/MCP73831-Family-Data-Sheet-DS20001984H.pdf)

## 电芯和求解

示例单节电芯为 100 mAh，初始 SOC 为 40%，初始开路电压为 3.48 V，初始极化电压为 0。USB 为稳定 5.0 V，灯波形取 VSYS 4.7 V，温度为 25 °C。电流取 A，时间取 s，采用以下一阶等效电路。

```text
OCV = 3.0 + 1.2 × SOC
dSOC/dt = Icell / 360
dVpol/dt = (2.5 × Icell − Vpol) / 540
VBAT = OCV + Vpol + 0.25 × Icell
Icell = Icharger − Iload_on_battery
```

CC 时限制 Icharger ≤ 50 mA，CV 时调节 VBAT 至 4.20 V。电流连续低于阈值达到滤波时间时进入终止状态，放电使 VBAT 降至再充电阈值时恢复供电。比较器采用连续驻留时间近似，其跨阈值时刻在步长内作线性插值。全程主步长 50 ms，25 ms 复算后，正常与误接电路的终止时间分别变化 0.014 s 与 0.00013 s 以内。输入灯波形有 200 个点，周期 3.053 s，USB 下 LED 电流为 0.192–8.226 mA，平均 4.212 mA。

## 可核对的结果

| 工况 | 仿真结果 |
|---|---|
| USB 供灯、电芯正常充电 | 58.27 min 从 CC 转 CV。104.83 min 终止，两支路测得的充电电流和电芯电流均约 3.750 mA，当时 LED 为 6.928 mA。终止后继续呼吸 1 h，模型中充电器与电芯电流均为零。 |
| 关闭 LED | 与正常供灯在同一时刻终止，差异小于 0.01 s。 |
| R10 的供电由 VSYS 误接 VBAT | 110.72 min 在暗谷终止。LED 为 0.199 mA，充电器为 3.749 mA，真正充入电芯为 3.550 mA。将同一电芯接受电流推算至峰值，充电器需输出约 11.78 mA。 |
| 在上述误接基础上向电池支路持续增加 5.75 mA | 6 h 内保持 CV，电芯电流已接近零，充电器仍须承担支路负载，持续高于 3.75 mA。 |
| 终止后维持 USB，再让独立测试负载从电芯取 10 mA | 正常保持 1 h 后接入负载。在 216.28 min、VBAT 4.053 V 时启动再充电。移除测试负载后，充电电流恢复到 50 mA。 |

六种网表故障注入覆盖灯供电接错支路、PMOS 源漏调换、充电器连到系统端、CC2 缺失、PROG 断开以及额外电池负载。命令行还会识别终止电流比例不同的错误芯片后缀和波形缺列。

实际电芯的容量、OCV 曲线与内阻决定充电时长。本模型自中等 SOC 启动，按受控室温和理想 USB 输入求解，未建模弱 USB、电芯保护、芯片结温限流和关断漏电。报告中的充电时间用于复算本夹具；真实电芯的终止电流和温升需要样机测量。
