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
2. CAM 从 Gerber 正负片、铜层、闭合板框与内槽构建铜区，用 Excellon 区分镀铜孔与非镀孔，按镀孔孔壁连接不同层的铜。用 IPC-D-356A 对可见端点检查开路、短路、缺铜和缺失的非镀孔。另检查层数、铣边退铜 0.20 mm 及丝印与开窗铜重叠。不同成型工艺的退让需单独复核。无钻孔的纯贴片夹具可按零孔检查。
3. 遇到 OPEN，先查看网络、分离的测试端点和 nearestGapCandidate。同一层两块铜的最近边界可帮助找到断口，分支或多处开路需继续追查。位置单位为毫米。SVG 展示局部铜图。没有 IPC 端点的孤铜、单端支线上的断点、合法 net tie 和射频几何需要结合设计复核。
4. 使用带 FPC 的板时，从**独立的连接器或对接件图纸**确认观察面、锁扣方向、顶底接触与编号。按实际安装旋转，将从首脚指向末脚的方向换算为 PCB 顶视全局坐标。JSON 格式见[对接图示例](../regressions/production/contact-drawing.json)。不涉及此项时省略 --fpc。仅凭封装自身生成的引脚表无法检出自洽的镜像。
5. 检查 cam.json 中的 coverage、issues、limitations 和 parserNotes。passed 表示本次可执行检查通过；issues 附问题和可定位的证据；partial 或 incomplete 要查缺失输入、格式或解析记录。当前独立 CAM 支持本工具识别命名的常规贯通孔 FR-4 生产资料。孔径/焊盘、线宽/线距及收费提示另看编辑器 DRC 和下单工艺表。盘中孔、盲埋孔、特殊叠层、阻焊桥、钢网开口及制造商补偿需专门核验。需要时在厂商工程审查中确认报价和实际生产能力。
6. 发布时留存原理图与 PCB 网表比较、原生 DRC、生产文件摘要和 CAM 报告。对实际提交的 ZIP 重跑检查。若发货版本与核验摘要不同，前一版结果不能用于该批文件。

## 维护用例

在技能根目录运行全部验收，需要本机嘉立创专业版、上述 CAM 环境、scripts/plane-requirements.txt 中的数值依赖（包含阻抗和 CAM 依赖）和 ngspice 可执行程序或共享库。输出目录须为新目录。运行器依次创建工程副本，每一组有独立日志和退出码。预置故障用例只有在检出预期问题时才通过。

~~~sh
.venv/bin/python regressions/run-all.py --cli "$eda_cli" --out work/acceptance-001
~~~

| 用例 | 回归必须观察到的结果 |
|---|---|
| 普通细线与电源最小线宽 | 逐项列出计划，确认后保存，在实际 PCB 回读新宽度并比较修复前后 DRC |
| 受控差分对 | EDA 网络类、规则 Z90、差分对和项目 90 Ω 约束均生效；两根线保留原宽 |
| 正常与镜像 FPC | 正常生产资料通过；反向封装定位到 J1，错误类型 FPC_MIRROR |
| Gerber 断铜 | 保留干净 IPC，只改导出文件的局部铜；须报 TRACE_A 开路并定位真实铜边间隙 |
| 布局与装配 | 普通网络完成布线、固定器件保持、BOM/CPL 逐位号匹配，能检出人为的 1 mm 锚点偏移 |
| 4/6 层 SI/PI | 标称阻抗、参考面缺铜、不同层铜厚的压降、超限位置、材料和未知参考的退化路径，见[检查指南](si-pi.md) |
| 电源平面回路 | 从最终铜形验证各负载端电压、正向与回流窄颈及孔壁分流，见[平面供电指南](plane-power.md) |
| 原理图仿真 | 从实际原理图网表绑定 R/C 模型，检验直流、截止频率、阶跃时间和无效接地 |
