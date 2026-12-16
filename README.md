# jlc-pcb-cli

面向嘉立创 EDA 专业版的 Codex 技能。它通过桌面客户端内置 CLI 读取和编辑 PCB，并用实际导出的 Gerber、钻孔和 IPC 网表复核制造结果。适用于 2、4、6 层 FR-4 板的设计与免费打样检查，以及 4、6 层板的受控阻抗和直流压降分析。

## 快速开始

1. 安装嘉立创 EDA 专业版桌面客户端，打开目标工程并激活 PCB 页。已在 macOS 客户端 4.1.126 与 4.1.128 上验证原生 CLI 工作流。
2. 首次安装时，把仓库克隆到 Codex 的技能目录。已有 Git 安装可在其工作目录更新。技能入口是 [SKILL.md](SKILL.md)。

   ```sh
   git clone https://github.com/HexNocturne/jlc-pcb-cli.git "${CODEX_HOME:-$HOME/.codex}/skills/jlc-pcb-cli"
   ```

3. 在 Codex 中调用技能，说明板子、检查目标以及允许的修改范围。可以这样提问。

   > 使用 $jlc-pcb-cli 检查当前四层板的免费打样规则。按网络列出违规坐标、可能收费的尺寸和修复建议，先给我看方案。

也可直接在技能目录运行脚本。下面的 macOS 示例列出 EDA 会话，并对选定的活动 PCB 执行只读打样预检。将 `session_id` 换成目标工程对应的会话 ID；若 CLI 已加入 PATH，可将 `eda_cli` 设为 `lceda-pro`。

```sh
eda_cli='/Applications/嘉立创EDA(专业版).app/Contents/MacOS/LCEDA-Pro'
"$eda_cli" session list
session_id='替换为目标会话 ID'
"$eda_cli" invoke --session "$session_id" --code-file scripts/free-prototype-drc.js
```

## 按任务选入口

| 任务 | 输入与结果 |
|---|---|
| [原理图按功能分页](references/schematic-pages.md) | 用独立的位号清单核对各图页，比较原版与候选版的引脚、跨页网络、Channel ID、未连接标记、ERC 和 PCB。输出位号与网络的图页索引。 |
| [制造规则与打样预检](references/pcb-design.md) | 自动识别层数和铜厚，检查线宽线距、孔径与盘径、板边退铜，并区分几何违规和潜在加价项。实际优惠资格按下单时的工艺组合核对。 |
| [布局布线与贴装](references/layout-assembly.md) | 核对封装、引脚、网络和机械约束。通过 EDA CLI 查询并回填已确认的商城料号，从同版 BOM、CPL 和 CAM 生成订单文件、贴装预览及分工清单，按目标服务复核库存和贴装资格。 |
| [字符丝印](references/layout-assembly.md#用内置-cli-自动检查位号)与[确认后修复](references/layout-assembly.md#确认后修复字符丝印) | 按位号和坐标报告漏标、重标、面别、字高、笔画及露铜净距。预览修改并确认后，在工程副本写入并复验生产文件。 |
| [实装丝印](references/assembly-silkscreen.md) | 用原生封装、贴装坐标、实体投影和生产 Gerber 核对顶底位号遮挡、镜像、首脚、极性及接口标记。 |
| [电源时序、动态与热预算](references/dual-buck-simulation.md) | 按工程的拓扑、模型和限值，使用原生网表及生产铜形核验上电、切档、纹波、负载阶跃和热降额。 |
| [接口与电源连接验收](references/circuit-intent.md) | 逐脚验证 Type-C 两个独立下拉、电池端子极性、充电电流设置和电源切换器件的方向，可用于其他项目指定的电路连接。 |
| [按网络修复与生产 DFM](references/production-verification.md) | 将普通细线和受控网络分别处理。结合 Gerber、Excellon、IPC-D-356A 和对接图纸检查开短路、断铜及 FPC 镜像，逐孔核对圆形过孔的钻径、位置、镀孔属性与孔边距，并解析接口壳脚的绝对坐标 G85 长槽。 |
| [接口布线分组检查](references/si-pi.md#接口布线分组检查) | 从指定 PCB 读取实线和焊盘，逐网检查引脚、换层孔、允许层、铜长及组内差值。 |
| [RMII、差分阻抗、换层回流与 ADC](references/interface-analysis.md) | 按工程配置绑定型号、引脚与判据，逐网检查时序、阻抗工艺角、地孔回流及采样残差，保留非必检情景的超限。 |
| [四层与六层板 SI/PI](references/si-pi.md) | 从实际叠层、铜厚、走线和参考面检查受控阻抗及供电路径，按网络输出超限位置和模型假设。 |
| [高速接口迭代](references/channel-release.md) | 核对面板、MDI、RGMII 和卡接口，逐工况核验切换路径与边沿，按原生截面和过孔追踪补算覆盖。 |
| [高速改版复核](references/si-history.md) | 比较基准、上一版与候选版，区分逐工况和峰值回退，跟踪原坐标超限点、新网格和细化后的判定变化。 |
| [过孔与丝印](references/production-verification.md#丝印到过孔的净距) | 按顶底层最终图形量取丝印到孔盘和钻孔的净距，包含盖油孔。 |
| [三维预览和归档](references/channel-release.md#三维预览和归档) | 核对 ZIP、工作目录、Git 暂存内容与内嵌 GLB，定位重复板面，检查预览修复是否误改生产文件。 |
| [铺铜压降分析](references/plane-power.md)与[瓶颈修复](references/plane-repair.md) | 给定源电压、供电和地端口及各负载电流，联合计算铜面与孔壁压降。先在副本试算加宽铜颈、调整热焊辐条或增加并联孔的收益；确认具体方案后才改板，重跑 DRC 并对比负载端电压。 |
| [开关电源布局](references/buck-layout.md) | 按工程映射核验换流回路、开关节点、电感端子轴角、地平面和热孔阵列。 |
| [工程配置驱动的电路仿真](references/simulation.md) | 从同版原生网表和铜形绑定工程 JSON，使用 ngspice 检查电源时序、负载阶跃、热预算、带载充电和电源切换。 |
| [充电终止与 USB 电源切换](references/charge-switch.md) | 用实际连接、选用的模型和负载波形检验带载充电终止、再充电、供电切换压降和反向电流。 |

工程配置写好后，从技能目录执行。仿真在隔离副本中读取工程。多 PCB 工程通过 `targetBoard` 选择一块板，自动读取该板关联的跨页原理图网表。输出保留目标板和页归属、焊盘、铜形、仿真 deck、波形和判定报告。

```sh
.venv/bin/python scripts/simulate-project.py --cli "$eda_cli" \
  --project /path/to/project.eprj3 --config /path/to/power-simulation.json \
  --out work/simulation-001
```

## 运行回归

从仓库根目录执行。完整套件需要可用的 EDA 内置 CLI、Python 数值与 CAM 依赖，以及 ngspice 可执行文件或共享库。[接口回归](references/interface-analysis.md#回归)另需本地测试板仓库，保留 Rev A 和 Rev B 的 Git 历史。下例使用 Python 3.11，在新建的输出目录中保留各组日志和 JSON 结果。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r scripts/plane-requirements.txt
export JLC_INTERFACE_REPO="/path/to/stm32h7-eth-daq"
.venv/bin/python regressions/run-all.py --cli "$eda_cli" --out work/acceptance-001
```

回归覆盖普通细线与受控阻抗线、镜像 FPC、Gerber 断铜、四层和六层供回流修复，以及保存回执丢失后的撤销。工程仿真回归用同一入口验证两份原生工程和仅改配置的第三种拓扑，并覆盖限值超标和引脚漂移。三页双 PCB 回归另行校验跨页网络、目标板及铜文件归属。压降结果是给定工况下的静态计算值，报告同时保留最低电压门限和网格敏感度。

单独运行原理图分页回归时使用 `python3 regressions/project-simulation/pages.py --cli "$eda_cli" --out work/pages-001`。该组用内置 CLI 验证从单页到双页的分组，以及多板工程中的目标选择。另以错页、重复位号、改网、关联编号错误和布局变化测试检查器。

以下各组均已纳入完整回归，也可以独立离线运行。通道和切面检查只用 Python 标准库，归档检查还需要 Git，过孔丝印和[锡膏窗口检查](references/production-verification.md#复核定制锡膏窗口)使用上面的 CAM 环境。

~~~sh
python3 regressions/channel-matrix.py
python3 regressions/sweep-history.py
python3 regressions/probe-history.py
python3 regressions/release.py
.venv/bin/python regressions/via-silk.py
.venv/bin/python regressions/paste-windows.py
~~~

许可证见 [MIT License](LICENSE)。
