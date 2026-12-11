# 从网表完成普通信号首版布局、布线与装配核验

## 入口与输入

在独立工程副本中打开目标 PCB。来源为原理图时，先在编辑器中完成原理图转 PCB 或更新 PCB，核对器件、封装和引脚映射。来源为外部网表时，保存独立的预期“网络 → 位号、脚号”清单。已有板上布局与布线的修改沿用修复方案的确认流程。

可运行的布局输入见 [layout/netlist.json](../regressions/layout/netlist.json)。在技能目录执行：

~~~sh
python3 scripts/layout-route.py --cli "$eda_cli" --session "$session_id" --spec layout.json --constraints net-constraints.json --out placement-preview.json
python3 scripts/layout-route.py --cli "$eda_cli" --session "$session_id" --spec layout.json --constraints net-constraints.json --out layout-result.json --apply
~~~

- `nets` 给出本次普通信号的逐脚原始连接。程序先从实际器件焊盘核对完整的端点集合。 `components` 中固定器件给定 `placedMil`。有机械位置要求的器件按图纸定位，再锁定。可移动器件提供已考虑旋转的保守矩形占位 `bodyMil`。
- 对缺少指定坐标的器件，在声明的矩形可用区内按网格采样，依同网邻居的曼哈顿距离、占位和禁布矩形选择位置。布局预览给出实际坐标和目标坐标。该方法适合小型硬板首版摆件。曲线板边、螺钉、异形连接器、电池和插拔路径应通过机械图尺寸折算为保守的矩形限制；立体碰撞需另外用真实 STEP 模型检查。
- `routing.classes` 指定网络与 mil 线宽，`routing.layers` 指定可走铜层。程序调用内置 ULTRA_FAST 路由器并查询作业至结束。仅对声明的普通网络布线，其余网络加入 skipNets。 `projectConstraints` 可写在 spec 中，或通过同一份 `--constraints` JSON 传给修复与布线入口。含阻抗、电流、时序、专用间距、差分或等长要求的网络先单独规划。程序检查指定普通线宽满足项目的 minWidthMm；区域和网络间规则需专门布线处理。
- 去耦按电源引脚、电容、地过孔的完整回路校核。估算长度时取 PCB 的实际连线长度及换层位置。高 di/dt 环路、连续参考平面、散热通路需要叠层、铜面和器件热参数；本入口的端点距离评分与 DRC 均未测量这些电气或热指标。专用电源/高速网络的布局、阻抗和温升须单列验证项。

比较报告里的锁定锚点、端点集合、实际走线宽度、未连接标记和全板 DRC 分类。未连接标记按编辑器的违规对象计数，一个开路可能报两个焊盘。路由器的 completed 仅表示作业结束。执行过程中直接编辑副本，失败后以报告列出的失败项和副本状态为准。

## 装配与机械尺寸

~~~sh
python3 scripts/assembly-preflight.py --cli "$eda_cli" --session "$session_id" --spec assembly-spec.json --out assembly-review
~~~

脚本调用当前文档的原生 BOM 和贴片坐标导出，保留原始字节，按实际 UTF-16 表头解码后逐位号联查数量、封装、坐标、角度和面别。本版适配专业版默认英文导出字段。坐标取 Ref X/Y 与 PCB 封装原点比较，放置偏心器件时 Mid X/Y 可以与之不同。 `dnp` 为不贴位号，`handPlaced` 为仅进 BOM 的手焊位号。导出物与声明的装配变体不符时报告对应位号。

独立的 [机械输入示例](../regressions/layout/mechanical.json) 包含基准点、顶/底面、角度、锁定和坐标公差，可来自结构图或已审核的对插尺寸。未提供机械基准时，报告会给出锚点检查数为零。高度、外壳间隙、插拔行程、器件实体重叠和钢网开口均需相应图纸或实体模型，装配表匹配只验证数据一致性。

## 离线真机回归

~~~sh
python3 regressions/layout/run.py --cli "$eda_cli" --out work/layout-regression
~~~

运行器创建新的本地 .eprj3 工程，离线生成两个同型双脚器件及对应输入网表，再通过内置 CLI 完成摆件、布线、BOM、CPL 和锚点检查。它故意保留一页空原理图，以覆盖外部网表交付。验收记录中的一个 Netlist Error 属于该空图页；两个指定网络的四个端点在布线前后按外部网表逐脚比较。回归另外验证受控网络不能混入普通布线、固定锚点可检测 1 mm 偏移。输出目录须为新目录。

## 原理图同步后的冷启动验收

对自己创建的本地工程，需确认符号、器件和封装 UUID 在原理图与 PCB 间指向同一版本。原理图的严格 DRC 能发现缺失封装导致的 PIN2PAD 错误，以及偏离接线网格的图元。若原生 PCB DRC 报 Import Changes，先在副本执行原理图同步。核对所有放置坐标、旋转、物理焊盘网络和已布走线，再保存，关闭会话，从磁盘重新打开并再次执行 DRC。若冷启动后出现错网，排查两个文档内同 UUID 的旧器件或符号记录。反复同步可能让旧的封装引脚映射覆盖正确的板上焊盘。

遇到同编号的多个壳脚，应在 IPC 或原生焊盘列表按坐标逐一核对接网。位号文字修改后同样需要检查 Gerber；有些版本在属性回读中接受修改，但实际坐标仍为空。原生固定坐标文字可用于新增丝印，须逐个比对显示的位号与实体器件，并检查成品丝印与开窗铜是否重叠。

## 元器件选型与商城查询

先为每组位号写清电气工况、封装和采购约束，再筛候选。保留原始设计值和拟选料号，方便检查替代与降额。

| 工程问题 | 核对内容 |
|---|---|
| 电气余量 | 按稳态和过渡工况核对电压、电流、功耗、结温与容差。MLCC 查直流偏压下的容量，电感查饱和与温升电流，功耗电阻查脉冲和降额，反馈与配置电阻查精度和温漂。 |
| 封装兼容 | 用原厂引脚图核对脚号、节距、裸露焊盘、首脚、极性和连接器开口。含不同脚长、安装脚、镀槽和包装后缀时按完整订货号比较。 |
| 采购与装配 | 同时记录制造商、完整 MPN、C 编号、板上封装、安装方式及数据手册。商城可采购性和嘉立创 SMT 可贴装性分别复核。遇到基础库/扩展库、缺货、交期和费用，按当前下单界面记录。 |

优先用专业版客户端内置 CLI。已知 C 编号时做精确查询。已知 MPN 时按完整型号搜索，并逐一核对返回的制造商、型号和参数。模糊排序用于发现候选。同名跨品牌、相近封装尺寸和包装后缀须按设计条件筛选。

~~~sh
"$eda_cli" invoke --session "$session_id" --code-file scripts/lookup-parts.js \
  --args '{"queries":[{"keyword":"完整制造商订货号","limit":5},{"keyword":"容值 耐压 封装","limit":8}]}'
~~~

脚本优先批量查询，C 编号使用 `getByLcscIds`。批量查询在 4.1.128 实机返回响应格式错误时自动降级到 `lib_Device.search`。结果按搜索词保留使用的原生方法、失败信息、候选 MPN、C 编号、库 UUID、封装、可用模型和属性。空结果可复核用词、切换 C 编号或查商城商品页，记录证据来源。库中的贴片类别是查询时的属性，价格、库存和代贴资格在嘉立创 SMT 下单时核实。 [商城与贴片选型说明](https://prodocs.lceda.cn/cn/schematic/export-order-parts/)

## 字符丝印排版与验收

| 字符工艺 | 成品字高 | 最小笔画 |
| --- | ---: | ---: |
| 常规线性字符 | ≥1.00 mm | ≥0.15 mm |
| 高精字符，按订单选择 | ≥0.80 mm | ≥0.10 mm |
| 镂空字符 | ≥1.50 mm | ≥0.20 mm |

从笔画边缘量到露铜焊盘或露铜面的净距至少 0.15 mm，字符间隙尽量达到 0.15 mm。厂方会对可能上盘的字符裁切。采用线性字体并核对开窗后的焊盘、露铜、过孔和孔槽。高精字符的下限随订单工艺使用。[嘉立创字符设计规范](https://www.jlc.com/portal/server_guide_10417.html)

1. 用原生 PCB 位号与 BOM/CPL 建立应印清单，覆盖贴片、通孔和混合安装件。把封装位号属性的可见文本及普通丝印文字一起核对。每个实装位号在器件装配面有一处明确标记。对有方向的器件检查首脚或极性，对连接器检查首脚及接口功能标记。
2. 先预留板框、装配体、开窗铜、孔槽及已有文字区域，再排版位号。优先在器件旁放置字符，密集区可旋转字符或移到清楚的周边位置。相邻器件容易误读时，调整就近关系或增加可印刷的引线。必要的省略或跨面标记在位号清单中逐项记录。
3. 调整字号后用同字体和笔画设置试导出 Gerber，测量笔画外缘形成的实际字高。线性字体查看实际绘制指令使用的光圈直径，填充轮廓字体在代表性字形的直笔和曲笔上量测宽度。在 4.1.128 实测，`default` 输出单线绘制，`DEFAULT` 输出填充轮廓，两者的实际笔画不同。字体和软件版本变化后重新试导出。
4. 优先通过内置 CLI 更新封装绑定的 `Designator` 属性。保存后冷启动核对文字内容、面别、坐标和角度。若重新打开后封装属性坐标复位，可隐藏该属性的显示并写入独立丝印文字，记录位号、器件位置和文字位置。移动或更换封装时用清单复查对应标记。对丝印层折线引线也核对导出后的实际笔画及净距。
5. 用同版丝印、阻焊、铜层和板框核对实际印刷范围，定位断字、贴近阻焊开窗和越界字符。再在实装顶视和底视图检查装配体是否遮住字符。交付位号覆盖数、未覆盖项和生产预览。

### 用内置 CLI 自动检查位号

激活目标 PCB，安装与生产 DFM 相同的 `scripts/dfm-requirements.txt`，用下列命令导出并核验。

~~~sh
python3 scripts/check-silkscreen.py --cli "$eda_cli" --session "$session_id" \
  --out work/silkscreen-001
~~~

默认核验此次导出的 Gerber。用 `--gerber /path/to/gerber.zip` 核验最终交付归档，脚本对照原生板框、外层铜及阻焊确认坐标及面别。按实际订单用 `--profile high-precision` 或 `--profile hollow` 切换下限。DNP 或裸铜测试点等确实无需位号时，可重复传入 `--exclude-ref`，报告保留排除清单。

脚本在隔离的临时 PCB 原生渲染文字样张，按位号关联顶底丝印的封装属性和同名独立文本，检查最终绘制的字形。报告保留元件和标记坐标、字形边界、问题点、最近露铜点和原始 Gerber SHA-256。直线和圆弧笔画使用实际绘制光圈，填充轮廓使用逐连通笔画的滚圆宽度估计并注明方法。坐标使用 Gerber 毫米原点。遇到反白、无法重建或无法匹配的字形，报告未核验项。矢量轮廓被替换且无法归属的新增图形以位置报告，接口文字、首脚、极性、图形化字标和实装遮挡仍用实装图核对。

`silkscreen.json` 按位号列出测量值及问题。退出码 0 表示通过，1 表示有待处理项，2 表示采集或输入不完整。运行 `python3 regressions/silkscreen/run.py --cli "$eda_cli" --out work/silkscreen-regression` 可用随技能维护的发布版工程和生产归档做原生回归。

### 确认后修复字符丝印

用已保存的原生工程运行 `plan`。多板工程用 `--pcb` 指定唯一 PCB 名称或 UUID。默认执行常规丝印限值，其他下单工艺用 `--profile` 选取。原先批准省略的 DNP 或裸铜测试点用 `--exclude-ref` 保留在计划中。

~~~sh
python3 scripts/repair-silkscreen.py plan --cli "$eda_cli" \
  --project "$project" --out work/silk-plan
~~~

方案按位号给出缺陷、原有文字、保留或删除项及新文字位置。需要重排时用原生 Gerber 样张验证字号与笔画，在器件附近避让露铜、其他丝印、板边和同面焊盘包络。包络是装配体的近似，预览仍应检查实体遮挡。锁定文字、无法归属的图形及附近无可用位置的位号保留为人工项。留存 `plan.json` 和实际面别的前后对照 SVG，请用户确认这版方案及人工项。

~~~sh
python3 scripts/repair-silkscreen.py apply --cli "$eda_cli" \
  --project "$project" --plan work/silk-plan/plan.json \
  --confirm "$approved_plan_sha256" --out work/silk-approved
~~~

执行时用完整计划 SHA-256 和原生工程摘要核对确认版本。副本保存后冷启动，重新导出 Gerber 和 IPC-D-356A，并复跑丝印、原生 DRC、生产 DFM。核验已确认位号的问题消失、各检查无新增问题、其他位号未变，且铜层、阻焊、钢网、钻孔及 IPC 记录一致。通过时 `result.json` 给出修复后的工程路径和前后问题数，`before/` 与 `after/` 保留证据。验证失败时保留报告供诊断。若缺陷仅存在于外部 Gerber，先用原生工程重导文件，再用检查命令复核交付归档。

用 `python3 regressions/silkscreen/repair.py --cli "$eda_cli" --out work/silk-repair-regression` 复跑修复回归。

涉及实体遮挡、装配面镜像、首脚、极性和接口功能字样时，继续执行[实装丝印核验](assembly-silkscreen.md)。

## SMT 贴装与预览

交付贴片工程或 SMT BOM/CPL 时，同批交付实装顶视图、斜视图、底视图和逐位号模型来源清单。单面装配也交付底视图，用于检查底层丝印、露铜、孔槽、通孔件及混合安装件的引脚和壳脚。交付说明应直接链接三种预览及模型清单。

1. 在选定工程变体中复核 BOM 与 CPL 的位号、用量、面别、角度和坐标原点。`--spec` 的 `boardOnly` 记录裸铜测试点等板上特征，`mixedMount` 记录同时存在贴片焊端及通孔或壳脚的器件。报告保留原生 `SMD` 字段的分类，并以项目的两个声明覆盖歧义。结合 DNP、手焊清单和服务方接受的安装方式整理 SMT BOM/CPL。对底面按目标服务的坐标约定确认镜像。
2. 用同一 PCB 的生产铜、阻焊、丝印、板框和钻孔作底图。传入 `--with-cam` 时，[assembly-preflight.py](../scripts/assembly-preflight.py) 同次取出 BOM、CPL、Gerber、IPC-D-356A 和叠层，检查 PCB 导出前后版本并保存输入哈希。出现锚点、面别或旋转差异时先复核原点、参考焊盘和单位。
3. 优先使用实际 SKU 的商城或制造商 3D 模型，按原点、放置角度和 PCB 参考焊盘对位。模型缺失时采用经核对的同封装模型或按尺寸图构建的近似外形，在清单注明来源、近似项及无法渲染的位号。覆盖 BOM/CPL 中所有本次装配的位号，混合安装与通孔件可一并绘制，按分工清单区分工序。以焊盘、首脚和极性核对方向，连接器同时核对开口和壳脚。从板底观察同一装配模型，以不对称的板边、连接器或丝印核对翻面方向，并复核底面零件、焊端和孔槽。保存三种预览共用的 BOM、CPL 和 Gerber 哈希，打开成品图检查缺件、遮挡和裁切。焊膏、通孔工序和外壳间隙继续按制造与机械验收。
4. 提交订单前，在编辑器「工具 → 嘉立创 SMT 选型」及制造页面对照实际 BOM、CPL、位号数量、料号、客户样品或代贴范围。检查高热量焊盘的钢网分窗、盘中孔处理、连接器支撑和首件方向。 [嘉立创 SMT 选型工具](https://prodocs.lceda.cn/cn/pcb/tools-jlcpcb-smt-part-selection-tool/index.html)

~~~sh
python3 scripts/assembly-preflight.py --cli "$eda_cli" --session "$session_id" \
  --spec assembly-spec.json --with-cam --out assembly-review
~~~

## 回填已选料号并导出 SMT 下单文件

工程维护选型 JSON 数组。每组包含 `references`、`boardValue`、`boardFootprint` 和 `mount`，按设计值与板上封装分组。同一 C 编号可以对应多个设计值分组。采购项提供 `manufacturer`、完整 `mpn` 和已核验的 `code`。装配分类包括 `smd`、`mixedMount`、`throughHole`、`boardOnly`、`dnp`。混合安装、通孔件可记录 `note` 和未取得商城编号时的制造商订货号，裸铜特征保留空采购字段。

1. 在新版输出目录生成隔离副本。由 CLI 核对当前图页和位号，用原生 API 写入制造商、制造商型号及供应商编号。保存原理图，重新打开后同步 PCB，再冷启动校验原理图、PCB、逐脚连接和 PCB 图元。多板工程用 `--pcb-uuid` 或唯一的 `--pcb-name` 指定目标。
2. 复核 `backfill.json`，核验 PCB DRC、引脚和任何原理图 ERC 告警。只有原生 `ATTRMATCHCODE` 警告且涉及带 C 编号的位号才列为采购属性告警，原始规则和受影响位号保留在报告。器件标准化时核对完整订货号、引脚和封装；保持已验证的自建封装。 [器件标准化](https://prodocs.lceda.cn/cn/schematic/side-panel-left-device-standardization/)
3. 打开已回填副本，激活目标 PCB，导出同版原生 BOM、CPL 和 CAM。用输出校验通过且哈希吻合的原生文件生成 UTF-8 CSV。下单 BOM 的 `Comment` 使用完整 MPN，数量按单板，CPL 保留原生面别、角度和毫米坐标。混合安装、通孔件、裸铜特征和 DNP 单列在 `separate-process.csv`。对混合安装分别确认 SMT 焊端与通孔壳脚的工序，对需要代贴的通孔件确认插装和焊接能力。 [嘉立创 BOM 与坐标规范](https://www.jlc.com/portal/server_guide_48022.html)
4. 按目标 SMT 区域和下单数量复核精确 C 编号、完整型号、库类别、库存及采购或寄料资格。`check-smt-stock.py` 查询 JLCPCB 国际公开贴装库，保留时标，按 C 编号合计裸需求。实际下单再核对损耗、最小贴装数量、单双面服务、客户私有库和具体工单的代贴资格。国内 SMT 工单用国内贴片库核验；商城库存、国际贴装库存和国内贴装库存分别记录。空结果、访问限制和缺料均记录到未通过项。替代料先重新完成电气、引脚和封装选型。

~~~sh
python3 scripts/backfill-smt.py --cli "$eda_cli" --project "$project" \
  --selection parts.json --out vendor-roundtrip

# 打开 vendor-roundtrip/project 下的工程并激活已选 PCB，使用该会话 ID。
python3 scripts/assembly-preflight.py --cli "$eda_cli" --session "$session_id" \
  --spec assembly-spec.json --with-cam --out assembly-review
python3 scripts/export-smt-order.py --native assembly-review --selection parts.json --out smt-order
python3 scripts/check-smt-stock.py --selection parts.json --board-count 5 --out smt-order/stock.json
python3 scripts/production-dfm.py --gerber assembly-review/gerber.zip --ipc assembly-review/board.356 \
  --out smt-order/production-dfm.json
~~~

归档写入后的原生工程、下单 BOM/CPL、装配预览、分工清单、库存证据及预检和 DFM 报告。按实际服务的贴装预览复核极性、方向和原点后再确认工单。

## 替代料验证

1. 从原生网表和 PCB 焊盘读取旧料位号、引脚功能、极性、工作电压和物理封装。用完整订货号与原厂封装图逐项核对焊端、节距、可焊面积、高度、首脚、散热盘和底面净空。按目标地区的实际 SMT 工单或公开贴装库核查库存、库类别、寄料状态、装配服务和计划批量。保留查询时标及不同区域的结果。
2. 按器件用途选仿真参数。电源电容在最高工作偏压下从原厂曲线估计小信号容量，计入温度、容差和老化。多只并联按每路求和，并利用工作频率下的厂商 ESR 数据核对等效 ESR 与布局寄生。曲线、筛查假设和实测值分别记录。定时件用 RC 容差跑最短和最长窗口。逻辑驱动 MOSFET 检查实际栅压下的导通保证、关断漏电、栅电荷及被拉节点的门限，按电路的真实 VDS 和电流核算降额。
   对电平转换器，检查两端电源在全范围内的电压组合及大小次序限制。逐通道核对固定方向、自动转向或 DIR 控制、接口驱动类型、转向周期和负载。按两侧分别掉电、断开及上电过渡检查 Ioff、端口高阻条件、使能参考电源和反灌路径。封装或脚号有变化时，将原理图、PCB 和固件的改动列入方案。
   由固件控制转向时，核对新 GPIO 的复位状态、外部上下拉、固件占用和原生网表端点。复验事务的请求、应答、数据和错误退出路径。把编译后的 GPIO 或状态机指令与协议时钟一并回放，验证旧驱动先释放、新驱动后开启，留出器件最坏禁用时间和通道建立时间。按具体电源工况引用手册中的隔离阈值与漏电测试条件，并单列实际线缆、热插拔波形和整板反灌的首板验证结果。
3. 先交付逐位号替换方案、模型输入、仿真变化与首板判据。取得确认后可用只含替换位号的 JSON 执行回填。`boardValue`、`boardFootprint` 锁定变更前状态，`expectedSupplierPart` 可再锁定旧商城编号。若显示值需随替代料更新，显式给出 `replacementValue`，原生 CLI 更新该位号的 Name 和 Value 并在原理图、PCB 上冷启动核验。整板订单选型 JSON 的 `boardValue` 使用回填后的实际值。
4. 核对新旧引脚、装配坐标、区域规则和生产铜形，重跑 DRC、装配预检、BOM/CPL 校验和生产 DFM。用替代后的料号重新生成装配预览与模型来源清单，即使坐标和封装未变。重跑替代料影响的时序、工作角、负载阶跃和温升检查。仿真记录实际使用的有效容量、ESR、条件与测量点。首板实测依工程验收门槛判定，仿真结果单独归档。量测电容组时记录偏压、温度、频率和治具，隔离稳压环路与其他并联通路带来的误差。
   当替换改变符号的引脚数量或功能时，使用独立的符号和器件标识，并通过重开工程读回引脚号、引脚名和网络，排查编辑器复用旧库缓存。若用 DSN/SES 计算局部走线，先以多个同名器件校准交换文件与 PCB 的原点、单位和轴向，再用内置 CLI 写入新铜。保留未改线路及专用参考面，核查最终生产文件的连通性。
