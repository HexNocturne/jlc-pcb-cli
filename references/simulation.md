# 电路仿真与验收

## 先定义要验证的问题

把器件位号、模型来源及版本、符号引脚到模型端口映射、供电、激励、负载、温度和判定值写在同一份记录中。参考地、电源轨和电流方向须能从网表定位。缺少开关电源、运放或 MOSFET 的可用模型时，标注仍需模型或实测的指标。标称值拟合通过后，再按电源、负载、温度和容差边界重复检查。

| 要回答的问题 | 激励和分析 | 报告中的量 |
|---|---|---|
| 静态偏置与余量 | 工作点、输入或负载 DC 扫描 | 指定引脚电压、电流、边界条件与裕量 |
| 上电和负载跃变 | 定义斜率、初值及负载边沿，瞬态分析 | 峰值、跌落、恢复时间、过冲 |
| 滤波与小信号响应 | 设 AC 激励与工作点，按频率扫频 | 归一化增益、相位、带宽与阈值交点 |

## 工程配置驱动的电源仿真

安装本地 ngspice 和 `scripts/plane-requirements.txt` 中的依赖。采集在本地专业版工程的隔离副本中执行。对照目标板原理图与 PCB 的原生引脚和网络，再从同一 PCB 读取叠层、走线、焊盘、过孔、Gerber、钻孔及 IPC。ERC 和 DRC 数量随证据保留。网表不一致时，按报错中的位号、引脚和网络修正工程后重新采集。

~~~sh
python3 scripts/simulate-project.py --cli "$eda_cli" \
  --project /path/to/project.eprj3 --config /path/to/simulation.json \
  --out work/power-simulation
~~~

用 `--native work/power-simulation/native` 复用已采集的同版数据，可省去 `--cli` 和 `--project`。回放校验原生文件的 SHA-256 和配置选中的 PCB。换板或改铜后重新采集。优先使用 PATH 中的 ngspice，也可用 `--ngspice` 或 `--libngspice` 指定本地引擎。

### 指定目标板与跨页端口

多 PCB 工程为每次仿真指定一个 `targetBoard`。将以下 UUID 换成 PCB 文档的 UUID。也可用 `{"pcbName": "Power PCB"}` 按原生 PCB 名称精确选择。遇到重名时使用 UUID。若同时填写两项，两者须指向同一块板。单 PCB 工程可省略此项。缺少选择或匹配失败时，终端会列出可用 PCB 的名称和 UUID。

~~~json
"targetBoard": { "pcbUuid": "替换为 PCB 文档 UUID" }
~~~

内置 CLI 按「板子 → PCB 与原理图」关联定位图页，从目标板关联的图页导出整个原理图的原生跨页网表，并逐页记录位号。跨页网络的连通由 EDA 解析。回放沿用同一目标选择。若旧采集缺少目标板目录，需要重新采集后才能使用显式选择。

对跨页设计，可在物理端口的 `ref`、`pin`、`net` 旁加 `pageUuid` 约束页归属。报告的 `targetBoard.pages` 指明关联图页，`ports` 保留实际页 UUID、PCB 焊盘 ID、坐标和铜层。铜阻模型按源端和负载端供回流路径使用目标板实际铜形。

### 编写项目配置

随技能维护的 [工程配置实例](../regressions/project-simulation/) 涵盖双路降压、带载充电和电池切换，以及不同源选择拓扑。从工程或器件资料核对模型和引脚后填入以下字段。

| 字段 | 输入与作用 |
|---|---|
| `schemaVersion`、`name`、`assumptions` | 版本填写 `1`。记录模型出处、适用工况、温度、输入能力，以及寄生、频率、噪声和验证边界。 |
| `targetBoard` | 指定目标 PCB 的 UUID 或精确名称。多 PCB 工程必填。 |
| `referenceNet`、`ports` | 指定原生参考地和端口。端口用 `net` 或 `ref`、`pin`、`net` 核对连接。SPICE 默认将同一原生网络映射至同一节点。用 `split: true` 将某个物理端口建模成独立节点，并在电路模型中加入相应阻抗。 |
| `devices` | 记录位号、引脚到 `ports` 别名的映射及模型出处。可用 `match` 校验现有原生属性，或用 `scalarProperties` 将属性首个 SPICE 标量读进模板。 |
| `benchNodes`、`circuits` | 显式声明测试源、热节点、负载、感测节点和电路。每个电路的 `cards` 逐行填写 SPICE 器件、行为源或内嵌模型卡，用 `${别名}` 引用已定义节点和参数。别名使用 ASCII 字母、数字及下划线，并以字母开头。可用合法的 `.model`、`.subckt`、`.ends`、`.param`、`.func` 和 `.options`。 |
| `copper` | 每组以 `source` 和 `loads` 指定源和各负载的供电与回流端口二元组，并给出铜温度和孔壁镀铜厚。端口需配置 `radiusMm` 和实际铜层 `layer`。依据原生叠层与生产铜形提取多端口直流电阻矩阵，用 `${组名_测量负载_注入负载}` 将欧姆值放入 SPICE。报告保留矩阵、实际端口和网格敏感度。 |
| `cases` | 选择电路、类别、参数覆盖、观测和限值。类别为 `sequence`、`load-step`、`thermal` 或 `charge-switch`。分析类型为 `op` 或 `tran`，瞬态用秒指定 `stepS`、`stopS` 及可选 `maxStepS`。 |

每个工况用 `vectors` 命名电压或支路电流，再用 `checks` 指定观测及上下限。可选测量为 `last`、`min`、`max`、`peakToPeak`、`mean`、`integral`、`firstRise`、`firstFall`、`timeBelow`、`difference`。瞬态可指定 `windowS`，阈值交点和停留时长通过相邻波形点线性插值。`difference` 按指定次序用第二项减第一项，便于约束两级使能的时间差。热预算可用热电类比，温度用电压表示、损耗用电流表示、热阻用电阻表示，在工程配置中给出电气损耗和环境条件。

输出的 `simulation.json` 记录配置哈希、原生证据哈希、端口模型、测量和限值。各工况同时输出 `bench.cir`、`vectors.csv`、`ngspice.log`。退出码 `0` 表示通过，`1` 表示有判据未满足，`2` 表示输入或求解异常。用于签核的动态纹波、切档时长、充电终止和温升取决于配置中显式覆盖的模型与边界条件。铜形求解提供直流网络，频变寄生与热场须另行建模。

### 复跑工程配置回归

~~~sh
python3 regressions/project-simulation/run.py --cli "$eda_cli" --out work/power-regression
~~~

默认使用仓库夹具。可分别传入 `--pdu-project` 及 `--battery-project` 采集测试工程当前版本。回归包含三档降压的冷启动、双路阶跃、热预算与降档恢复，带载充电终止、再充电和 USB 切换，以及同一原生采集下仅改工程 JSON 的双二极管源选择拓扑。还会注入一项限值失败和一处错误引脚。降压原生工程来自 `11b7620`，电池原生工程来自 `a2f753a`。历史回归继续保留针对原测试板的时序状态机、PWM 纹波与充电终止细化模型。

验证多页、多板采集时运行下列命令。回归从上述原生夹具生成三页双 PCB 工程，分别按名称和 UUID 选板，用两页间的电源网络验证引脚、回流铜阻和波形。随后验证缺少目标、错页、跨页网络变化、另一板采集和另一板铜文件这些错误能被识别。

~~~sh
python3 regressions/project-simulation/multi-board.py --cli "$eda_cli" --out work/multi-board-regression
~~~

## 嘉立创原生仿真页

在真实仿真图页完成器件和模型绑定后，运行以下命令获取原生 Ngspice 网表。结果中 `value.netlist` 是实际导出的 deck。检查模型定义、端口顺序、地节点、激励和外部模型路径，再使用相应引擎。工具查询到的 `SCH_SimulationEngine.pushData` 用于引擎事件收发，其返回值不能作为数值求解证据。

~~~sh
"$eda_cli" invoke --session "$session_id" --code-file scripts/export-simulation.js > simulation-export.json
~~~

普通 SCH 图页在实测客户端中未返回原生仿真网表。对此可从 `getNetlistFile("名称","JLCEDA")` 提取电连接，再按经过核实的器件清单绑定模型。记录采用的路径、外部模型和求解器版本。含射频、封装寄生、IBIS、热或 PCB 场求解要求的验证须单独定义叠层、边界及适用求解器。

## 随技能维护的 CLI 回归

从技能目录执行。脚本自建临时工程副本、打开隔离会话、读取实际 JLCEDA 电连接、关闭会话，再用本机 ngspice 进行工作点、AC 与瞬态计算。它只接受用例的三个器件、两端引脚、物料值和 RC 拓扑。移植到实际工程时，应为相应模型和测量编写适配，复用前核对引脚及载荷条件。

~~~sh
python3 regressions/simulation/check-rc.py --cli "$eda_cli"
~~~

优先使用 PATH 中的 ngspice 可执行程序，亦可用 `--ngspice` 指定；缺少可执行程序时，支持 `--libngspice` 指定共享库。在本机 macOS 上已验证 KiCad 附带的 libngspice 44.2。夹具为 1 kΩ、100 nF 一阶低通，J1 输入 1 V，AC 使用输入幅值 1 V，瞬态上升沿 1 ns。判定要求 DC 输出距 1 V 小于 10 µV，半功率截止频率与 63.2% 阶跃时间分别距解析值小于 1%。输出包含波形点数和实测结果。

本机验证路径为 EDA CLI 导出普通原理图电连接、显式理想 R/C 模型、外部 ngspice。原生 GUI 引擎在本次流程中未运行。官方示例的仿真页 UUID 用本机公开 openDocument 接口返回空值，已有仿真页的导出须在活动会话实际验证。夹具内未使用器件厂商宏模型。

[嘉立创 EDA 原理图与板子关联](https://prodocs.lceda.cn/cn/schematic/file-new-schematic-page/index.html) · [嘉立创 EDA 仿真分析](https://prodocs.lceda.cn/cn/simulation/simulation-analysis/)
