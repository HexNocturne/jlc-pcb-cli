# 从原生工程检查同步接口、差分线、换层回流与 ADC

本流程用于已有布线和生产铜形的设计复核。只检查网络、铜长和换层次数时，先运行[接口布线分组检查](si-pi.md#接口布线分组检查)。需要时序余量、工艺敏感度、回流路径或采样误差时，按下列步骤读取同一版工程。

## 运行

从技能根目录运行。使用 Python 3.11 和 [plane-requirements.txt](../scripts/plane-requirements.txt) 中的依赖。将[完整配置示例](../regressions/interface-analysis/rev-b.json)复制到待检查的工程，按实际手册、固件与制板条件替换。工程目录只放该工程的文件，输出选在目录外。

~~~sh
.venv/bin/python scripts/check-interface.py --cli "$eda_cli" \
  --project /path/to/eda/board.eprj3 --config /path/to/interface.json \
  --out work/interface-001
~~~

脚本从临时副本打开目标板及关联原理图各页，比较跨页网表和 PCB 网表，采集线段、过孔、焊盘、叠层及同版 Gerber、钻孔、IPC。复核原生 DRC 与生产 DFM，分析前后核对输入摘要。仅关闭自己打开的会话。

- `native/acquisition.json` 保留采集范围、目标板、页归属、引脚对比和采购属性告警。检查这些告警后再处理装配选型。
- `report.json` 包含配置、输入 SHA-256、模型假设、逐网结果、坐标与判据。坐标采用 PCB 原生坐标系，单位 mm。退出码 0 表示所选必检条件通过，1 表示 `issues` 有超限，2 表示输入、采集、几何或计算不完整。先处理不完整的报告。
- `diagnostics` 记录非必检情景的超限。交付时列出这些条件、实际器件批次与下单叠层的待确认项。计算结果不能代替板厂阻抗确认或上板实测。

## 工程配置

| 字段 | 填写方法 |
|---|---|
| `targetBoard` | 用 `pcbUuid` 或唯一的 `pcbName` 指定 PCB。多个修订可共用 UUID，需分别配置型号、标称值、引脚和判据。 |
| `parts` | 按位号提供 `mpn`、`value` 和 `pins`，引脚号使用字符串，值为精准网名。逐项对照两份原生网表。元件的数值模型填在对应的 `model` 内，按手册确认与料号相符。 |
| `routes` | 填铜层数 `layers`、完整 `nets` 和可选 `groups`。每网列出所有引脚、允许的 EDA 层 ID、`maxMm` 和 `maxVias`。组内以 `maxSpreadMm` 限制总铜长差。含支路的总长只用于几何预算。 |
| 分析项 | 顶层按需选择 `timing`、`differential`、`returns`、`adc` 中的一项或多项。各项写明 `model`、参数、`limits`，在 `assumptions` 中注明手册版本、适用条件和待实测参数。 |
| 情景 | 时序的 `scenarios`、差分的 `corners` 每项指定布尔值 `required`，每类至少一个必检项。实际采用的硅版本、板厂公差应列入必检。 |

缺少目标板、型号、引脚、参考层或几何证据时，不要自行代入示例中的器件与限值。优先查找源文件、手册及实际固件设置。对不支持的拓扑，另建模型和对照用例。

### 共用时钟与 RMII

`timing.model` 取 `common-clock`，适用于同一时钟源、同沿、单周期的同步路径。显式填写 `frequencyMHz`、`oscillatorPpm`、`uncertaintyNs`、`psPerMm` 与 `viaPs`，后两项为最小和最大值。按工程叠层、驱动、负载和时钟抖动给出范围。

1. 在 `clocks` 中把每个分支写成有序的 `[网络, 起点引脚, 终点引脚]` 列表。所有分支从同一引脚出发，相邻两段经同一串联器件的不同引脚相连。引脚用「位号.引脚号」表示。
2. 在 `paths` 中按数据网指定 `pins` 的发送与接收顺序、`launchClock`、`captureClock`、`launch` 和 `capture`。每个情景在 `launchNs` 中按键给出最早与最晚输出延迟，在 `setupHoldNs` 中按键给出建立与保持要求。
3. 用 IPC 焊盘中心与原生层定位路径端点。沿树状走线统计实际路径长度和贯穿孔数量，排除其他分支。时钟与对应数据端必须落在同一器件。仅支持端点落在表贴焊盘中心、分支已在线段端点拆分的走线。未连接、回环或有歧义的路径会停止计算。

建立余量等于最短周期加捕获早沿，减去发送晚沿、最晚输出、最慢数据飞行、建立要求及不确定度。保持余量等于发送早沿加最早输出与最快飞行，减去捕获晚沿、保持要求和不确定度。必须分别严格大于 `minSetupNs` 和 `minHoldNs`。共用时钟部分独立取极值，未仿真封装、串阻波形或异步断言。

### 差分阻抗

`differential.model` 取 `surface-pair`。在 `pairs` 中给每组命名并提供正、负网络。用 `layer`、`referenceLayer` 和 `referenceNet` 指定外层、相邻铜层和参考网。支持等宽、无换层、单介质外层。读取铜厚、介质厚度、Dk 与阻焊，阻焊缺失时按已确认的 `surfaceCoating` 提供 `thicknessMm`、`dk` 或明确填 `bare`。

从两网线段计算最近中心距，检查该截面的参考铜，记录图元和坐标。每个工艺角用 `widthDeltaMm`、`heightDeltaMm`、`dkDelta` 施加绝对偏差。固定中心距，分别求最近间距的平行截面和两倍孤立线阻抗。按 `mesh` 中的粗、细两种分辨率求解。数值余量取细网格结果乘 `minimumRelativeMargin` 与两网格差值乘 `meshMultiplier` 中较大者。两个截面加减余量后均须落在 `minOhm` 至 `maxOhm` 内。

两个截面只用于工艺敏感度分析。另按 [SI/PI 指南](si-pi.md)检查整段参考连续性、焊盘、非平行扇出及其他三维不连续。

### 换层回流

`returns.model` 取 `parallel-vias`。列出 `nets`、`referenceNet` 与从上到下的 `referenceLayers`。模型覆盖顶底层换层、两侧均有相邻参考层的贯穿孔。按铜层实际顺序取参考层中心距 h。将钻孔总表和过孔子表去重，与 IPC、原生孔位及孔径匹配，核对孔壁是否连接两层参考铜。

- 找最近的双层连通回流孔，要求与信号孔等孔径。按 `signalRadiusMm` 和 `returnRadiusMm` 截去两端避空及孔口，分别测量连线上缺少最大连通参考铜岛的长度。按 `maxDistanceMm` 和 `maxGapMm` 判断。根据实际避空与钻径设置半径，禁止扩大半径掩盖断铜。
- 两孔中心距 d、孔径 D、h 均用 mm，外部电感约为 0.4 × h × acosh(d/D) nH。以 `currentMA` 和 `edgeNs` 估算感应电压。把电感平分在并联电容两侧，按 `portOhms`、`capPf`、`frequencyMHz` 扫描反射与传输幅度。可增加 `maxInductiveMv`、`maxReflectionPercent`。
- 直线缺铜提示绕行风险。模型忽略扩散电感、其他回流孔并联和封装，绕行时可能低估感应电压。

### ADC 噪声与采样精度

`adc.model` 取 `ratiometric-divider`。适用于共享基准的电位器、串联电阻、并联电容和单端采样输入。配置 `input`、`reference`、`ground`，依次给出 `divider` 的低端、滑臂、高端，`series` 的源端、输入端，`shunt` 的输入端、地端。器件模型分别填 `potOhms`、`seriesOhms`、`capNF`。滑臂与输入网有其他负载时需要扩展模型。

- 由 `bits`、`vref` 求 LSB，由 `clockMHz`、`sampleCycles`、`conversionCycles` 求采集窗和忙时间。按 `rate`（样本/秒）检查周期。按 `samples` 求均值群延迟。
- 扫描含中点的 `wipers` 和各角的 `potFactor`、`seriesFactor`、`capFactor`、`contactOhms`，给出等效源阻抗、截止频率、半 LSB 建立时间和 `leakNA` 引起的偏移。用 `switchOhms`、`sampleCapPf` 与外部 RC 构建双电容状态方程，求每周期满量程失配的稳态残差。
- `temperatureC` 用于 kT/C，`snrDB` 按满幅正弦换算宽带噪声，独立白噪声均值按样本数平方根衰减。量化与热噪声分列，避免与 SNR 重复相加。用 `typicalErrorLsb`、`refTolerance` 给出误差量级。按 `refPeakMv` 和 `refSweepHz` 检验中点共享基准纹波及均值响应，关注采样频率整数倍干扰。
- 必填 `maxSourceOhms`、`maxRecurringLsb`。可加 `maxSettleMs`、`maxLeakMv`、`maxAvgProxyUv`、`maxRippleUv`。核对 `worstCases` 的具体滑臂位置与工艺角。实板仍需验证参考电压、噪声、有效位数、混叠和温漂。

## 回归

[Rev A](../regressions/interface-analysis/rev-a.json) 和 [Rev B](../regressions/interface-analysis/rev-b.json) 的原生工程通过本地测试板 Git 仓库的固定提交读取。设 `JLC_INTERFACE_REPO` 为该仓库的绝对路径，默认查找技能仓库同级的 `stm32h7-eth-daq`。需有 `aa43151` 和 `4dfaa2c` 两个提交的完整对象。用例不联网，不修改板仓库，不读取工作区中未提交的工程。

~~~sh
export JLC_INTERFACE_REPO="/path/to/stm32h7-eth-daq"
.venv/bin/python regressions/interface-analysis/run.py --cli "$eda_cli" --out work/interface-test-001
~~~

每次重新打开两版原生工程，逐路径、工艺角、过孔、扫频点和 ADC 工况对照固定发布报告。Rev A 必须定位两组阻抗、三处换层和一组 ADC 超限。Rev B 的必检项应全部通过，保留另一硅版本与压力角的诊断。另测引脚漂移、错版、铜文件变化、参考层错误、额外负载、超采样速率、收紧限值和更名后的单段时钟拓扑。
