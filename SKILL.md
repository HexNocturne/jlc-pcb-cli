---
name: jlc-pcb-cli
description: 使用嘉立创 EDA 专业版内置 CLI 设计、修改和核验 2/4/6 层 PCB。适用于原理图按功能分页、跨页网络与 PCB 关联核验、布线、RMII 时序预算、RGMII 布线、USB-C 正反插与通孔反射、TDR 跨版对比、切面回算、差分阻抗与换层回流仿真、ADC 噪声及采样精度分析、同步总线约束、免费打样 DRC、按网络修复、Gerber 与 IPC 生产 DFM、FPC 方向、商城选型、SMT BOM/CPL、3D 预览、归档一致性和丝印检查。支持四层与六层板的受控阻抗、供电与回流压降分析，以及电源时序、负载阶跃、热预算和充电切换仿真。
---

# 用嘉立创 EDA CLI 绘制 PCB

## 先确定制造规则

绘板前先读本地[PCB 设计与验收规范](references/pcb-design.md)。从工程提取板型、层数、铜厚、叠层、网表、锁定器件和机械约束。用规范中的工艺表建立项目规则，并按设计阶段检查布局、布线和生产资料。缺少决定连接或机械配合的输入时询问用户。

要求免费打样时，先按规范中的「FR-4 免费打样选型」核对 2、4、6 层的目标板厚、板框、阻焊和券种，再运行[打样检查脚本](scripts/free-prototype-drc.js)自动识别铜层与铜厚，定位走线、过孔和退铜问题。先读预览、收费提示及检查范围，需应用规则时传入 apply 并检查回读。命令与翻页方法见规范中的 DRC 快查表。

本地规范整合了嘉立创文档。遇到未覆盖的工艺组合、临界尺寸、来源差异或需要确认最新下单条件时，从规范末尾的官方出处复核相关条目，记录所选条件及数值。

需要自动修复时，按本地规范的「确认后修复 PCB」运行 [repair-pcb.py](scripts/repair-pcb.py)。先生成完整方案，向用户列出每组修改的位置、网络、尺寸或坐标前后值、联动修改及待人工处理项，展示方案摘要。收到用户对该版方案的明确确认后再执行。用差异报告交付已解决、剩余、新增和恶化项，并说明最终是否保存或已恢复。

## 通过桌面客户端绘板

优先使用 PATH 中的 lceda-pro 或 easyeda-pro。此 Mac 的入口如下。可通过当前安装版本查询参数与 API 签名。

~~~sh
eda_cli='/Applications/嘉立创EDA(专业版).app/Contents/MacOS/LCEDA-Pro'
"$eda_cli" --help
"$eda_cli" session list
"$eda_cli" open --help
"$eda_cli" invoke --help
"$eda_cli" doc api --help
~~~

1. 匹配目标工程路径与会话，确认活动 PCB 文档。新工程使用独立会话；打开本地工程用 open --path，解析返回的 value.sessionId。保留用户其他窗口和未保存内容。
2. 使用 doc api 查询当前版本中的板框、封装、网络、布线、过孔、铺铜、保存及 DRC 接口。实际编辑通过下列命令执行。脚本运行在编辑器内，await 异步调用，显式 return 图元 ID、对象属性或检查结果。同步检查 CLI 的 ok/error 和业务返回值。
   
   ~~~sh
   "$eda_cli" invoke --session "$session_id" --code-file "$step_js"
   ~~~
3. 从设计网表转换或更新 PCB，核对位号、封装焊盘编号及网络。按机械尺寸建立闭合板框、开槽、安装孔和禁布区；放置固定接口后再布局其他器件。PCB API 常用 mil，按签名转换（1 mil = 0.0254 mm）；读回板框尺寸及一个已知坐标验证单位、原点和方向。
4. 分批布线、加过孔、铺铜并重建铜区。对每批操作读回图元的网络、层和几何属性；超时后先核对已有对象，再补做缺项。依据原始网表核对未布线数及意外短接。运行 DRC，修正问题后重新保存并检查。
5. 交付可继续编辑的工程，列明实测的未布线数、DRC 错误和未决项。需要打样时导出 RS-274-X Gerber 和钻孔文件，复查各铜层、板框及孔槽在同一原点对齐。需贴片时交付同版 BOM、CPL 及实装顶视、斜视和底视预览。仅将实际执行且通过的检查标记为通过。

CLI 操作和项目格式随版本变化。以本机命令帮助和 doc api为准。使用客户端自带的桥接服务，无需为此流程另装网关扩展。

## 按交付阶段选择检查

从目标工程和选定器件的资料绑定引脚功能、拓扑、模型、限值和制造参数。将具体料号、封装引脚表、测试工况和预期值保存在对应的工程规格或回归夹具中。

- **原理图功能分页**　按[功能分组与分页复核](references/schematic-pages.md)规划图页和位号归属。让配套电路跟随主器件，每页使用独立原生文件。按候选原生网表核对 Channel ID，用 [check-schematic-pages.py](scripts/check-schematic-pages.py) 比较分图前后的网表、未连接标记、ERC 和 PCB，再逐页复核文字与边框。
- **选型与 SMT**　按[器件标准化与发布选型对账](references/layout-assembly.md#器件标准化与发布选型对账)用内置 CLI 对照商城、原理图、PCB 和原生 BOM 按位号核验。替代料先核对引脚、工况降额及相关功能，确认后回填，重跑 DRC、生产 DFM，重新生成同版 BOM/CPL 和装配预览。
- **布局布线**　按同一指南从原理图或外部网表核对端点、固定件和禁布区，再调用内置路由器。
- **字符丝印**　按[字符丝印排版与验收](references/layout-assembly.md#字符丝印排版与验收)运行 [check-silkscreen.py](scripts/check-silkscreen.py)，用同版 Gerber 按位号检查漏标、重标、面别、实际字高、笔画和露铜净距，再核对首脚、极性和实装后可读性。
- **定制锡膏窗口**　按[窗口复核说明](references/production-verification.md#复核定制锡膏窗口)用 [check-paste-windows.py](scripts/check-paste-windows.py) 对照原生包、送厂包和目标开口表，查叠加的全盘开口和窗口之外的变化。
- **丝印与过孔**　要求避开过孔时，在 [production-dfm.py](scripts/production-dfm.py) 传入 `--via-silk-mm` 和项目净距，按[成品丝印和孔盘](references/production-verification.md#丝印到过孔的净距)逐面检查，包含盖油孔。
- **字符丝印修复**　用 [repair-silkscreen.py](scripts/repair-silkscreen.py) 生成逐位号方案和修改前后预览。取得用户对该版方案的确认后，才在工程副本通过内置 CLI 写入，并冷启动复查丝印、DRC 与生产 DFM。[确认后修复字符丝印](references/layout-assembly.md#确认后修复字符丝印)
- **实装遮挡与方向**　用 [assembly-silkscreen.py](scripts/assembly-silkscreen.py) 将原生封装、CPL 和最终 Gerber 与工程的实体投影及方向标记规则对照。检查顶底面，展示按位号的预览并取得确认后，再修改工程副本。[实装丝印核验](references/assembly-silkscreen.md)
- **接口与电源极性**　按[接口与电源连接验收](references/circuit-intent.md)把独立资料中的关键引脚、物料属性、应悬空脚和专用网络端点分别与原理图和 PCB 的原生导出比对。
- **已有板修复**　先按[网络约束与生产核验](references/production-verification.md)读取网络类、差分对、等长组及原生规则绑定，再补上项目明示的限制。将受控网络及其处理原因和普通网络的修复建议一并展示。
- **送厂前**　按同一指南逐脚比较原理图与 PCB，用最终 Gerber、Excellon 和 IPC-D-356A 复查实际铜连通、圆形贯通过孔的孔位、孔径和孔边距。有 FPC 时引入独立对接图纸。
- **以太网与同步接口**　按[接口布线分组检查](references/si-pi.md#接口布线分组检查)运行 [check-route-groups.py](scripts/check-route-groups.py)，核对端点、允许层、过孔预算、铜长和组内差值。分别报告几何、参考面、阻抗与上板验证结果。
- **时序、回流与采样精度**　按[接口与采样分析](references/interface-analysis.md)用 [check-interface.py](scripts/check-interface.py) 读取目标板的跨页网表、布线、叠层与生产铜形。按工程配置求共用时钟建立与保持余量、差分截面工艺角、换层孔回流及 ADC 误差。分开列出必检超限、非必检情景和缺失证据。
- **四层和六层 SI/PI**　按[受控阻抗与直流压降检查](references/si-pi.md)从活动 PCB 读取叠层、铜厚、走线，用同版生产铜图核验参考面，按目标网络定位超限段、负载和模型未覆盖的位置。
- **大面积铺铜供电**　按[电源平面与地回流检查](references/plane-power.md)从实际生产铜形联合建模，分别取每个负载的电源脚与地脚，给出实得电压、供电与回流窄颈，以及跨层孔壁的电流和耗散。
- **供电与回流修复**　按[压降修复流程](references/plane-repair.md)在副本试算每个候选，按负载说明两端电压、改善量和数值分辨率。取得用户对具体方案的确认后，在原板应用一项并复验。
- **功能指标**　按[电路仿真与验收](references/simulation.md)把实际器件引脚、端口、工作模型和判据写入工程 JSON。用 [simulate-project.py](scripts/simulate-project.py) 按 `targetBoard` 读取目标 PCB 关联的原生跨页网表及同版生产铜形，运行时序、阶跃、热预算与充电切换的工作点或瞬态分析，再报告数值、引擎及适用边界。
- **开关电源与多轨供电**　按[功率回路与热孔验收](references/buck-layout.md)从工程绑定功率引脚、开关节点、铜路径及盘中孔。按[电源时序、动态与热预算](references/dual-buck-simulation.md)定义上电、切换、纹波、负载阶跃和热降额工况，改板前后按同一判据复验。
- **带载充电和供电切换**　按[充电和电源切换](references/charge-switch.md)定位检测及功率支路，分别检查终止、再充电、切换压降和反向电流。
- **高速接口迭代**　按[高速接口迭代和交付复核](references/channel-release.md)冻结面板与装配基准，分方向核对 RGMII、MDI 和卡接口。对可切换路径用 [check-channel-matrix.py](scripts/check-channel-matrix.py) 比较插向、支路、激励端和边沿。用 [check-si-evidence.py](scripts/check-si-evidence.py) 对账原生报告与逐段补算，分列覆盖、偏差和实测状态。
- **高速改版复核**　按[三版对比和切面回算](references/si-history.md)用 [check-sweep-history.py](scripts/check-sweep-history.py) 分列相对基准、相对上一版的逐工况与峰值变化。用 [check-probe-history.py](scripts/check-probe-history.py) 分开核对旧点、新网格与加密结果，结合[参考面连续缺口](references/si-pi.md#看结果与定位)定位风险。
- **3D 与归档**　按[三维预览和归档](references/channel-release.md#三维预览和归档)复查板面闪烁、翻面和装配方向。用 [check-release.py](scripts/check-release.py) 核对清单、工作目录和离线模型。按根目录发布时加 `--flat`，提交前用 `--git-index` 核对暂存内容。仅改预览时对照旧包限制变动文件，保留本地工程修改。
- **维护技能**　修改规则、修复或生成脚本后，按生产核验指南执行[整组 CLI 回归](regressions/run-all.py)。保留各组日志、注入故障的预期结果及覆盖范围。
