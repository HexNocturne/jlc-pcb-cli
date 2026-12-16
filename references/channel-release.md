# 高速接口迭代和交付复核

## 冻结面板和工程版本

先记录板框基准、单位、前后面板、连接器插拔方向、外伸量、安装孔和锁定位号。面板方向和 PCB 正反面分开描述。先看线缆包胶、按键行程、卡座退卡、排线翻盖、跳帽和测试夹能否操作，再固定连接器和控制器。顶底面统一用板坐标，给底视图标注翻转轴和一脚。外置 FPC 以两端接触面和逐脚导通表确认方向，不能仅凭针数相同认定直通。

每个候选独立保存工程、原生网表、叠层、布线、DRC、Gerber、IPC、检查输入和结果。记录 PCB UUID、工程及铜图哈希。相同 UUID 可能跨越多次保存。逐版对比位号、面别、旋转、封装、孔表、固定点和走线，不用文件时间判断版次。换封装后重新导出该版，严禁搭配旧版 CAM 和装配报告。

## 布线和时序

- 先用[布线分组检查](si-pi.md#接口布线分组检查)限制每条 MDI 的两臂、对内偏差、参考层和过孔数。PHY 和磁性器件之间先留并行通道，再布 MAC 总线。按各对最长臂报告，保留每臂长度，不能用四对平均值代替。磁性隔离区按器件图纸单独验收。
- RGMII 分 TX、RX 两个方向。按发送端、接收端、时钟和控制线建表，串阻两侧分网再相加，核对发送端到电阻距离。对每个方向的两个边沿做建立与保持预算。将输出偏斜、输入要求、板线及过孔传播、模块内部走线、延迟寄存器配置、抖动及温度角列入同一参考系。芯片已包含的延迟只计一次。缺少任一端时序或延迟实配记录时保留待核验。不能套用 RMII 共用参考时钟模型。
- 卡接口把卡供电、主控 I/O 域切换和软件协商分开。核对模块电源网、稳压器配置、驱动和电平切换实测证据。按 CLK、CMD、每根 DAT 列出分段铜长、有效过孔高度、同层最小线隙、参考面、换层回流和相对时延。减少换层后复算最坏时差。没有实测时明确保留已知电压模式与目标模式的区别。
- 用 [PCB 设计规范](pcb-design.md) 核对工艺。布线过孔、PTH 引脚孔、槽孔分开统计。逐孔给出孔径、外径、单边焊环和孔边距。外径与孔径之差除以二才是名义单边焊环。板厂阻抗选项、费用、设计筛查公差、局部过渡和整条通道的判据分别列示。最小孔径、叠层、阻抗窗口和器件型号均从项目输入读取。

## 切换通道与正反插

从连接器到收发端按复用器真值表列出每个模式、插向、TX/RX、P/N、开关支路、隔直电容和非选通支路。核对 USB 2.0、SuperSpeed、DP、CC、SBU/AUX、使能和 VBUS 检测的选择是否一致。记录掉电和未协商时状态。共享走线按各模式的目标分别检查。将各端激励与不同边沿、焊盘负载假设组合，每个工况保留独立数据。通孔连接器要看孔壁、残桩、焊盘与参考面避空，局部窗口已含的焊盘寄生不能再次叠加。

[通道表检查](../scripts/check-channel-matrix.py)读取 UTF-8 CSV。输入由工程模型生成，脚本不启动求解器。下例仅演示两条路由，真实模式必须据独立资料列全。列名默认依次为 `path,segments,end,padFactor,edgePs,minOhm,maxOhm`，列序任意。可用 `columns` 映射工程表头。分段字段为空格分隔的有序名称。示例配置为 24 行数据。

~~~json
{
  "columns": {"end":"激励端"},
  "routes": {
    "straight TX":{"segments":"source common laneA","targetOhm":90,"maxDeviationPct":12},
    "flipped TX":{"segments":"source common laneB","targetOhm":90,"maxDeviationPct":12}
  },
  "ends":["source","connector"],
  "padFactors":[0,1],
  "edgesPs":[50,100,200],
  "deltaTolerancePp":0.002
}
~~~

~~~sh
python3 scripts/check-channel-matrix.py modes.json candidate.csv --baseline prior.csv > compare.json
~~~

两版按同一份独立规格核验，行序可变。缺失、重复、未知组合、错误分段或非有限值退出 2。由上下极值相对目标的绝对偏差取大值，百分数由欧姆值重算。每个路径、系数、边沿输出最坏激励端。`deltaPp` 比较同一激励端，`worstDeltaPp` 比较两版各自的最坏端。二者可能异号。超出 `maxDeviationPct` 退出 1。未给限值时仅核对覆盖和变化，注意 `limitedCases`。对比阈值 `deltaTolerancePp` 单位为百分点，按数据舍入精度选取，默认 0。加 `--fail-on-regression` 可让任一超阈回退退出 1。其余退出 0。等效阻抗偏差、回损、反射系数和实测眼图分别报告。

多轮改版时按[三版逐工况与峰值比较](si-history.md#三版逐工况与峰值比较)跟踪旧回退是否恢复、是否产生新回退、峰值对应哪一个工况。重分段后按[历史切面回算和新网格](si-history.md#历史切面回算和新网格)比较同一物理位置，单独列出落在孔内、无铜、求解失败和模型改变的点。

## 原生覆盖和补算对账

保留 [check-integrity.py](../scripts/check-integrity.py) 原生结果。对非均匀段复核两臂及间隔区、焊盘、过孔和参考面。按物理叠层检查相邻参考层，分别报告信号层铜图匹配、中心线、线宽包络、回流走廊和主地岛连通。记录扣减前后缺铜面积、允许扣除的本孔及避空依据，禁止用统一大半径遮掉异网缺口。复查旧点时按网络、图元和物理坐标投影，并做新版全量检查。分段变化后不能直接相减两版计数。

[补算对账](../scripts/check-si-evidence.py) 支持 `inputSpec.impedance` 用 `nativePair` 指定的差分对。补算时保存原生 JSON 的 SHA-256 和下列规格。示例的坐标容差只用于应对 CSV 舍入，按工程精度调整。

~~~json
{
  "reportSha256":"填入生成补算表时保存的原生报告哈希",
  "positionToleranceMm":0.00001,
  "viaKind":"via",
  "sectionKinds":["trace","launch","taper"],
  "columns":{"layer":"physicalLayer"}
}
~~~

~~~sh
python3 scripts/check-si-evidence.py evidence-spec.json integrity.json evidence.csv > coverage.json
~~~

CSV 表头为 `pair,index,net,reason,xMm,yMm,kind,targetOhm,estimatedOhm,viaPf`。支持同名键的 `columns` 映射。配置 `layer` 时额外按铜层物理顺序检查 L1 至 Ln，底层不能直接使用 EDA 图层 ID。每对从 1 开始按原生 sections 的完整顺序编号，仅为 incomplete 行提供补算。截面填目标与折算阻抗，过孔填正值的模型电容，另一类字段可留空。检查网络、原因、坐标到线段或孔中心的距离、重复和缺失项。使用原生设计公差重算截面超限。单端加倍、局部窗口和混合模式结果分开保存，不能把同一位置重复相加。

输出保留原生结论和逐组计数。返回 2 且标准输出有报告表示原生仍未覆盖完整，输入无效则标准错误输出 error 并返回 2。其余超限退出 1，完整通过退出 0。只验证条目关联及数值筛查，补算不能清除原生待确认项。单端、电源、模型可信度和实板指标须另外验收。

## 三维预览和归档

1. 标注原厂、库模型、参数化替代件和机械包络。若顶底纹理独立成面，基材只保留外壁和孔壁并与表面齐平，避免再加同向封盖。若直接在实体贴图则保留封盖。按场景尺度和观察距离动态收紧相机近远裁剪面，测试远景、放大、拖转、正反面、元件定位和单独查看。对照修复前后的同视角截图，检查丝印遮挡、三角闪烁和裁切。
2. 交付 ZIP 的根或单一目录下存 UTF-8 `SHA256SUMS`，每行小写 SHA-256、两个空格、相对路径，列出清单外全部文件。另存 ZIP 自身的散列。先对照可编辑副本，如有差异保留用户修改。仅修预览时从已审归档单独重建，允许变化的文件逐个列名，清单自动复核。
3. [归档检查](../scripts/check-release.py) 只读 ZIP，拒绝路径穿越、重名、符号链接、漏项和多余文件。可选 `--root` 指向解压后清单所在目录，逐项比对含清单的文件，忽略该目录其他文件。使用 `--baseline` 时仅允许显式列出的内容变化。校验通过退出 0，异常退出非零。

~~~sh
python3 scripts/check-release.py release.zip --root release
python3 scripts/check-release.py fixed.zip --baseline release.zip \
  --allow-change 3D/board.glb --allow-change 3D/view.html --allow-change 3D/preview.png \
  --glb 3D/board.glb --viewer 3D/view.html --substrate core --axis z
~~~

`--viewer` 识别单个 `window.encoded` 字符串或内嵌二进制 glTF 数据 URI，并与独立 GLB 逐字节比对。`--substrate` 只用于独立贴图面、等厚板壁模型，参数为唯一的板芯 mesh 名。按网格局部厚度轴检查两个高度和水平三角面，支持 GLB 2.0 内部缓冲、普通浮点顶点及三角形。实体贴图、斜边或压缩网格请跳过此项另作几何核验。该检查不能证明孔壁闭合、浏览器渲染正常或器件机械配合。

### 在仓库根目录发布

仓库只发布同一版工程包时，把清单和工程文件直接放在根目录，历史版用提交记录追溯。先核对现有目录中的本地修改，保留未纳入交付的原始文件。更新说明或重建预览后重新生成清单和 ZIP。暂存预期文件后，从技能目录复核。

~~~sh
python3 scripts/check-release.py "$repo/release.zip" --flat --root "$repo" \
  --git-index "$repo" --repo-only .gitattributes
~~~

`--flat` 要求清单位于 ZIP 根目录，允许功能子目录。`--git-index` 隐含该要求，指定可信的仓库根目录。归档也须在仓库内。逐个比较 ZIP、清单和包内文件与 Git 暂存的内容，捕获换行转换、漏暂存以及已跟踪的旧版残留。额外仓库文件须用 `--repo-only` 逐个精确列名，不能豁免归档或成员。未跟踪文件不在暂存检查内。多项目仓库可只用 `--root` 校对工作副本。获授权推送后，另核对远端目标分支提交号。

将裸板电测、分批首焊、整机验证分开列出。逐项注明 DNP、待核实器件、上电条件及只能靠实测确认的指标。归档一致性和 DRC 结果均不能替代功能放行。
