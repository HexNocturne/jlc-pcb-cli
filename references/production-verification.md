# 按网络修复与生产文件验收

## 把网络的设计要求带进修复方案

从 PCB 读取网络类、差分对、等长组、网络绑定的规则和线宽范围。把只在接口规格、电源预算或图纸上写明的要求补入项目 JSON，键必须与 PCB 中的完整网络名一致。下例假定这三个网络确实存在，数值仅用于说明格式。

~~~json
{
  "USB_DP": {"impedanceOhm": 90},
  "USB_DN": {"impedanceOhm": 90},
  "VDD_LED": {"minWidthMm": 0.35}
}
~~~

以毫米填写 minWidthMm、clearanceMm，以欧姆、安培、皮秒分别填写 impedanceOhm、currentA、maxSkewPs。差分阻抗的定义来自对应差分对和接口资料。需要保持已核准的几何时可设 preserve 为 true。将 JSON 随对应的工程版本保存。

~~~sh
python3 scripts/repair-pcb.py --cli "$eda_cli" --session "$session_id" plan --constraints network.json --out plan.json
python3 scripts/repair-pcb.py --cli "$eda_cli" --session "$session_id" apply --plan plan.json --confirm "$confirmed_sha256" --report comparison.json
~~~

第一条命令只生成方案。向用户展示每处的位置、原因、联动图元及实测值与目标值，取得对该摘要的确认后再执行第二条。普通网络可按可解析的最小线宽生成修复方案，写入前核对规则上限和编辑器网格。差分、等长、阻抗、电流或专用间距网络保留几何并列出原因。原生配置存在区域、焊盘对、网络间约束，或无法确定其作用域时，报告列出阻止自动写入的条件。对项目有影响的自定义绑定也会阻止整板覆盖默认规则。

工程变更后重新生成方案。apply 会重新读取板件、几何和原生规则，以原方案内的项目约束复验摘要。如果修改了外部约束文件，也须重新生成方案并确认。对受控线的阻抗验收还需要实际叠层、介质、参考面、铜厚和目标公差。修复保留几何只证明该步骤未扰动已约束线路。

## 验证送厂的那一版文件

在目标 PCB 活动时运行下列命令。导出目录、报告和预览目录均使用新的路径。CAM 环境建议使用 Python 3.9–3.12 和锁定依赖。

~~~sh
python3 -m venv .venv
.venv/bin/python -m pip install -r scripts/dfm-requirements.txt
.venv/bin/python scripts/export-production.py --cli "$eda_cli" --session "$session_id" --out release
.venv/bin/python scripts/production-dfm.py --gerber release/gerber.zip --ipc release/board.356 --layers 4 --fpc contact-drawing.json --out cam.json --preview-dir cam-preview
~~~

1. 在 export.json 查 pinCheck。导出器读取关联原理图的 JLCEDA 网表并返回原 PCB，按位号、引脚号逐项比较网络名，列出缺失端子、重复位号和错网。空图页、未关联原理图或数据不全会得到 incomplete。外部网表工程要另存原始端点并按该网表核对。文件摘要绑定本次导出的 Gerber、钻孔及 IPC 数据。
   原生网表可能为 USB 等连接器的塑料定位柱导出脚号与网络均为空的条目。此类条目出现在 `unnumberedNetlessEntries`，在同版钻孔中核对数量和位置。带网络却无脚号的条目导致电气比对不完整。有编号且网名为空的 NC 仍逐项比对。
2. CAM 从 Gerber 正负片、铜层、闭合板框与内槽构建铜区，用 Excellon 区分镀铜孔与非镀孔，按镀孔孔壁连接不同层的铜。用 IPC-D-356A 对可见端点检查开路、短路、缺铜和缺失的非镀孔。另检查层数、铣边退铜 0.20 mm 及丝印与开窗铜重叠。不同成型工艺的退让需单独复核。无钻孔的纯贴片夹具可按零孔检查。
3. 遇到 OPEN，先查看网络、分离的测试端点和 nearestGapCandidate。同一层两块铜的最近边界可帮助找到断口，分支或多处开路需继续追查。位置单位为毫米。SVG 展示局部铜图。没有 IPC 端点的孤铜、单端支线上的断点、合法 net tie 和射频几何需要结合设计复核。
4. 使用带 FPC 的板时，从**独立的连接器或对接件图纸**确认观察面、锁扣方向、顶底接触与编号。按实际安装旋转，将从首脚指向末脚的方向换算为 PCB 顶视全局坐标。JSON 格式见[对接图示例](../regressions/production/contact-drawing.json)。不涉及此项时省略 --fpc。仅凭封装自身生成的引脚表无法检出自洽的镜像。
5. 检查 cam.json 中的 coverage、issues、limitations 和 parserNotes。passed 表示本次可执行检查通过；issues 附问题和可定位的证据；partial 或 incomplete 要查缺失输入、格式或解析记录。当前独立 CAM 支持本工具识别命名的常规贯通孔 FR-4 生产资料。圆形贯通过孔的孔位、孔径、镀孔标志与孔边距见下节。孔环、线宽/线距及收费提示另看编辑器 DRC 和下单工艺表。盘中孔、盲埋孔、特殊叠层、阻焊桥、钢网开口及制造商补偿需专门核验。需要时在厂商工程审查中确认报价和实际生产能力。
6. 发布时留存原理图与 PCB 网表比较、原生 DRC、生产文件摘要和 CAM 报告。对实际提交的 ZIP 重跑检查。若发货版本与核验摘要不同，前一版结果不能用于该批文件。

## 接口壳脚的长槽

嘉立创专业版可在镀孔 Excellon 中用 G85 表示 USB 母座壳脚。解析器对有明确绝对起点、终点的 G85 记录保留原有钻刀、单位和镀孔属性，按刀宽扫出完整槽，再参与跨层连通检查。若输入使用未实现的坐标写法，报告为 incomplete。验收固定件时，另按器件机械图对照每一槽的中心、方向、孔宽及总长。直槽总长等于起终点距离加刀径。对比工厂长宽比时使用成品槽总长。

## 在生产文件中核对贯通过孔

上述 DFM 命令会自动比较 IPC-D-356A 的 VIA 记录与 Excellon 中的圆孔。报告保留实际钻孔文件名、网络、毫米坐标和孔径。先查看 `coverage.viaDrills` 中的 IPC 孔数、唯一核验成功数和参与间距检查的孔数。嘉立创总钻孔文件和 Via 子文件都可能包含同一个孔；检查按中心、钻径和镀孔属性合并相同记录。文件间的孔径或位置冲突会单独列出。

| 报告项 | 如何定位和判断 |
|---|---|
| `VIA_DRILL_UNMATCHED`、`VIA_DRILL_DIAMETER`、`VIA_DRILL_PLATING` | 对照 IPC 期望位置、孔径及钻孔文件。缺少匹配时给出最近圆孔及其中心偏差供排查。孔心距离与直径差各允许 0.003 mm，以容纳文件坐标量化；该值仅用于两份设计输出的比对。 |
| `VIA_DRILL_FILE_CONFLICT`、`VIA_DRILL_AMBIGUOUS`、`VIA_IPC_MISSING`、`VIA_IPC_DUPLICATE` | 核对总表与子表、同中心的多种钻径、缺失或重复的 VIA 记录。孔身份不唯一时，应回到同一版 PCB 重新导出。 |
| `VIA_HOLE_GAP` | 用实际中心距减两孔半径之和，比较所有已识别的圆形镀通过孔，包括同网孔。查看 `drills`、`nets`、`actualMm`、`requiredMm` 和最近两侧孔壁坐标 `edgePointsMm`。负值表示名义孔形重叠。 |

默认最小孔边距为 0.20 mm，取自嘉立创常规 FR-4 的过孔能力表。项目采用更严的 0.30 mm 时，在 DFM 命令加 `--via-gap-mm 0.30`。项目门限和工厂下单工艺应分别核对。[嘉立创工艺参数](https://www.jlc.com/portal/vtechnology.html)

没有独立 Via 子文件时，使用 IPC 的 VIA 标记识别圆孔；仅在总钻孔文件出现、又没有 IPC VIA 标识的孔，无法判断是器件孔还是过孔。本规则覆盖圆形机械贯通过孔。槽孔、盲埋孔、半孔、孔环宽度及成品孔径公差须按对应工艺核验。压降分析遇到目标网络的孔身份或钻径冲突时会标记结果不完整。

## 复核定制锡膏窗口

封装使用定制锡膏图形时，导出的自动焊盘开口可能与手绘窗口叠加。检查最终成像，不能只数闪绘或只看封装预览。单独保留原生包。若修正了锡膏层，记录修正原因、板面、钢网厚度与窗口依据，避免制网时二次缩窗。

[check-paste-windows.py](../scripts/check-paste-windows.py) 只读比较同一版的两个 Gerber ZIP，每次允许一个锡膏层变化。适用于轴对齐、互不重叠的矩形焊盘，每盘一个内含矩形窗口。按原厂图纸和独立焊盘表生成 UTF-8 CSV，单位 mm。xMm 和 yMm 是与 Gerber 对齐的焊盘中心，dxMm 和 dyMm 是窗口相对焊盘的有符号偏移。底面也用同一板坐标。示例为单个焊盘。

~~~csv
id,xMm,yMm,padWidthMm,padHeightMm,dxMm,dyMm,widthMm,heightMm
X.1,2,3,1,2,0,0.2,0.8,1.6
~~~

~~~sh
.venv/bin/python scripts/check-paste-windows.py native.zip final.zip windows.csv --side top --expect 1
~~~

- 选 top 检查 GTP，选 bottom 检查 GBP。按图纸独立指定预期总数。可用相同 ZIP 作两次输入，预查原生成像。nativeFullPads 表示原图完全覆盖焊盘的数量，不据此直接判定重复闪绘。
- 报告列出输入和目标层哈希、变化成员及每个异常窗口的缺失和多余面积。按极性合成后比较目标窗口、焊盘以外区域、其余全部成员的解压字节。几何面积仅容许 1e-9 mm² 浮点误差。通过退出 0，有偏差退出 1，输入或解析无效退出 2。
- 不写入工程或生产文件。分窗、异形开口、多层同时修改及首焊子集钢网应单独核对。重新铺铜或导出后复做此项，并在最终生产包上重跑 DFM。

## 丝印到过孔的净距

项目要求丝印避开过孔时，给 [production-dfm.py](../scripts/production-dfm.py) 增加 `--via-silk-mm 0` 检查接触和覆盖，或传入项目要求的非负净距，单位 mm。省略时维持原有检查。此规则同时覆盖盖油孔，与露铜检查分开。

按已核验的 IPC VIA 与贯通钻孔，在同面铜层找唯一匹配的圆盘闪绘，孔心与盘心距离、IPC 盘径与闪绘直径差分别允许 0.003 mm 导出误差。按正负极性合成 GTO、GBO 图形，从盘心和孔心分别量到最近墨迹再扣各自半径。保留板坐标，底面不再次镜像。

- 按 `coverage.viaSilk.sides` 下的 .gto、.gbo 分别核对 checked、landContacts、drillContacts、belowGap 和 minLandGapMm。穿过孔口的墨迹也会覆盖孔盘，两个接触数不可相加。measurements 给出盘心、孔心、最近盘侧墨迹点以及两种净距。
- SILK_ON_VIA 表示覆盖或接触孔盘，SILK_VIA_GAP 表示未接触但净距不足。VIA_SILK_PAD_UNVERIFIED 表示没有可靠的圆盘匹配。复核异形盘、区域绘制的孔盘和导出差异，不能用钻径替代盘径。
- 缺丝印层会记录检查限制，存在但确实空白的图层标记 emptyArtwork。靠近曲线离散误差边界时查看 limitations。缺层、无法识别或未核验全部预期孔时不能只报零接触。

## 维护用例

在技能根目录运行全部验收，需要本机嘉立创专业版、上述 CAM 环境、scripts/plane-requirements.txt 中的数值依赖（包含阻抗和 CAM 依赖）和 ngspice 可执行程序或共享库。输出目录须为新目录。运行器依次创建工程副本，每一组有独立日志和退出码。预置故障用例只有在检出预期问题时才通过。另准备[接口回归所需的两个测试板提交](interface-analysis.md#回归)，缺少原生输入时该组会失败。

~~~sh
export JLC_INTERFACE_REPO="/path/to/stm32h7-eth-daq"
.venv/bin/python regressions/run-all.py --cli "$eda_cli" --out work/acceptance-001
~~~

| 用例 | 回归必须观察到的结果 |
|---|---|
| 普通细线与电源最小线宽 | 逐项列出计划，确认后保存，在实际 PCB 回读新宽度并比较修复前后 DRC |
| 受控差分对 | EDA 网络类、规则 Z90、差分对和项目 90 Ω 约束均生效；两根线保留原宽 |
| 正常与镜像 FPC | 正常生产资料通过；反向封装定位到 J1，错误类型 FPC_MIRROR |
| Gerber 断铜 | 保留干净 IPC，只改导出文件的局部铜；须报 TRACE_A 开路并定位真实铜边间隙 |
| 生产钻孔 | 四层、六层板通过原生 CLI 在现有过孔旁新增同网孔，定位到两侧真实孔壁；另从导出物注入钻径、孔心、镀孔标记和文件冲突，核对夹具的已知尺寸 |
| 布局与装配 | 普通网络完成布线、固定器件保持、BOM/CPL 逐位号匹配，能检出人为的 1 mm 锚点偏移 |
| 同步接口与 ADC | 用内置 CLI 重读两版原生工程，复现旧版超限，检查新版必检项及诊断情景，核对数值与位置。见[工程配置与回归](interface-analysis.md) |
| 4/6 层 SI/PI | 标称阻抗、参考面缺铜、不同层铜厚的压降、超限位置、材料和未知参考的退化路径，见[检查指南](si-pi.md) |
| 电源平面回路 | 从最终铜形验证各负载端电压、正向与回流窄颈及孔壁分流，见[平面供电指南](plane-power.md) |
| 原理图仿真 | 从实际原理图网表绑定 R/C 模型，检验直流、截止频率、阶跃时间和无效接地 |


### 盘中孔与复合引脚的 IPC 探针

贴片焊盘中心恰有通孔时，钻孔后的 Gerber 铜在 IPC 探针中心是空的。检测器先核对 IPC VIA 记录与两份钻孔数据可用信息，按表层接触面匹配对应的孔壁铜，再从 IPC 长宽与旋转角生成内接椭圆。扣除所有钻孔开口后，检验同一铜岛覆盖实际采样区的比例。验证过的数量见 `coverage.verifiedViaInPadProbes`。缺少对应镀孔、盘面缺铜、访问层不对或同一铜岛存在不同网标时，仍给出相应的缺铜或短路错误。盘中孔塞孔研磨、盖铜平整度及焊膏体积须由制板和装配工艺确认。

同一 IC 的同一无连接引脚可能由多个相接的物理焊盘表达。比较时按位号和引脚编号识别该引脚，其他无连接脚仍各自独立。已有引脚编号和位号缺失时保留坐标以区分记录。
