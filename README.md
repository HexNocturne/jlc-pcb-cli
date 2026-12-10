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
| [制造规则与打样预检](references/pcb-design.md) | 自动识别层数和铜厚，检查线宽线距、孔径与盘径、板边退铜，并区分几何违规和潜在加价项。实际优惠资格按下单时的工艺组合核对。 |
| [布局布线与贴装](references/layout-assembly.md) | 从原理图或网表核对封装、引脚及网络，处理固定接口、机械约束、BOM 和贴片坐标，按商城料号配准已贴件预览。 |
| [双路同步降压仿真](references/dual-buck-simulation.md) | 从原生网表与生产铜形回归 Rev A / Rev B 的 PG/EN、PD 切档、开关纹波、双路阶跃和热降额。 |
| [接口与电源连接验收](references/circuit-intent.md) | 逐脚验证 Type-C 两个独立下拉、电池端子极性、充电电流设置和电源切换器件的方向，可用于其他项目指定的电路连接。 |
| [按网络修复与生产 DFM](references/production-verification.md) | 将普通细线和受控网络分别处理。结合 Gerber、Excellon、IPC-D-356A 和对接图纸检查开短路、断铜及 FPC 镜像，逐孔核对圆形过孔的钻径、位置、镀孔属性与孔边距，并解析接口壳脚的绝对坐标 G85 长槽。 |
| [四层与六层板 SI/PI](references/si-pi.md) | 从实际叠层、铜厚、走线和参考面检查受控阻抗及供电路径，按网络输出超限位置和模型假设。 |
| [铺铜压降分析](references/plane-power.md)与[瓶颈修复](references/plane-repair.md) | 给定源电压、供电和地端口及各负载电流，联合计算铜面与孔壁压降。先在副本试算加宽铜颈、调整热焊辐条或增加并联孔的收益；确认具体方案后才改板，重跑 DRC 并对比负载端电压。 |
| [双路降压布局](references/buck-layout.md) | 从原生焊盘和生产铜图检查两路输入换流回路、SW、电感端子轴角、地平面与 4 × 4 热孔。 |
| [电路仿真](references/simulation.md) | 从原理图提取电连接，明确模型、激励和判据，通过 ngspice 核验工作点、交流或瞬态响应。 |
| [充电终止与 USB 电源切换](references/charge-switch.md) | 用单节锂电 555 实板原理图和实际灯波形检验 CC/CV 终止、再充电、Type-C 插拔压降和反向电流。 |

## 运行回归

从仓库根目录执行。完整套件需要可用的 EDA 内置 CLI、Python 数值与 CAM 依赖，以及 ngspice 可执行文件或共享库。下例使用 Python 3.11，在新建的输出目录中保留各组日志和 JSON 结果。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r scripts/plane-requirements.txt
.venv/bin/python regressions/run-all.py --cli "$eda_cli" --out work/acceptance-001
```

回归覆盖普通细线与受控阻抗线、镜像 FPC、Gerber 断铜、四层和六层供回流修复，以及保存回执丢失后的撤销。压降结果是给定工况下的静态计算值，报告同时保留最低电压门限和网格敏感度。

许可证见 [MIT License](LICENSE)。
