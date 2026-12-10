# 四层与六层板的阻抗和直流压降检查

激活待检查的 PCB 页。在技能目录中运行，只读操作。执行前准备设计要求，包括受控网络的单端或差分目标、公差、参考面/网络，供电网络的实际供电端、负载位置、该工况电流及允许压降。将每种工况分别保存为项目规格文件。所有位置使用 PCB 全局坐标，单位为 mm，层号为 EDA 的 layerId。

~~~sh
python3 -m venv .venv
.venv/bin/python -m pip install -r scripts/integrity-requirements.txt
.venv/bin/python scripts/check-integrity.py --cli "$eda_cli" --session "$session_id" --spec integrity.json --out integrity-result.json
~~~

此例展示输入格式。请将网络、原生差分对名、端口和预算替换为当前板数据。电流为负载从电源轨抽取的正值。内层走线在 references 中给出其上下相邻铜层。每条规则可以按实际换层情况列出多个信号层。

~~~json
{
  "impedance": [
    {"net":"CLK","targetOhm":50,"tolerancePercent":10,"referenceNet":"GND","references":{"16":[15,17]}},
    {"nativePair":"USB","targetOhm":90,"tolerancePercent":10,"referenceNet":"GND","references":{"1":[15]}}
  ],
  "power": [
    {"net":"3V3","sources":[{"ref":"U1","pin":"4","voltageV":3.3}],
     "loads":[{"ref":"U2","pin":"7","currentA":0.12},{"layer":1,"x":20.32,"y":7.62,"currentA":0.28}],
     "maxDropMv":30,"temperatureC":60,"viaPlatingMm":0.025}
  ]
}
~~~

也可以用显式的 `"pair":["USB_DP","USB_DN"]`。如果两根线已属于原生差分对，脚本会核对成员。单独检查原生差分对一根线的单端阻抗时须指定 `"mode":"singleEnded"`。参考面网络名由设计提供，实际铜的证据从该版生产文件读取。位号与脚号会解析至该电源网的真实焊盘中心；端口也可直接给出 layer、x、y。贯通孔的孔壁铜厚须取自选定工艺。只有板层铜厚会从编辑器叠层自动读取。

## 看结果与定位

- **先看覆盖。** 报告保留 documentUuid、单位、原始 stack、逐层铜厚、受检几何计数、项目规格及 CAM 文件摘要。铜厚使用工程层的 thickness 和 unit。内外层的 oz 文本只作为原始资料保留。走线及焊盘 API 的 mil 坐标转换为 mm。采集前后比较同一 PCB 的源数据。项目缺少介质 Dk、参考面证据或活动 PCB 发生改变时，查看报告中的原因。
- **定位阻抗。** 在 impedance 中按网络或差分对查看 sections。每段给出图元 ID、层、起止坐标、线宽、线对实际边间距、参考层、标称阻抗和数值余量。geometryChanges 定位宽度或间距变化。referenceGaps 的 observed.positionMm 是实际缺铜或无法确认区域内的一个坐标。连续参考面的阻抗估算不能描述缺口本身的三维阻抗。[模型假设、数值余量及独立校核](impedance-model.md)
- **定位压降。** 在 power 中按网络看 loads 的实际电压与累计 dropMv。overBudgetSpans 标出从何处开始超过 maxDropMv、持续到哪里，以及两端累计压降。branches 按图元 ID 返回电阻、支路电流与层；电流正方向从 a 到 b。源、负载、分支、交点及过孔接触点自动作为节点。通孔按实际铜层中心间距逐段表示，超限孔段另给 layer、toLayer 及轴向 fraction。
- **混合结果。** 退出码 0 表示所选检查通过，1 表示检出违规，2 表示有项目无法完成。若同时存在已证实超限与未覆盖项，hasLimitViolations 和 hasIncompleteChecks 可同时为 true。仍须查看逐段结果。CAM 参考面不可识别时，电源网络可独立出具结果。

## 压降模型

导体电阻使用 `R=ρ(T)·L/(w·t)`。20 °C 铜电阻率取 1.7241×10⁻⁸ Ω·m，温度系数取 0.00393/°C。输入温度是导体温度，省略时用 20 °C。孔径按成品孔内径处理，孔壁的截面积为 `π·p·(d+p)`，p 为径向镀铜厚度。对恒流负载和等电位理想电源求解节点电流守恒，报告 KCL 残差。连接路径可包含并联分流；同一网络上的各负载共享支路。均匀直线或孔段内按线性电势求出预算交点。[导线直流电阻与温度关系](https://www.polarinstruments.com/support/cits/AP144.html)

模型只覆盖所声明电源轨上的静态铜损。电源内阻、回流地压降、单面焊盘局部电流扩散和接触电阻均未计入；温升不由此模型反推。同网铺铜/填充、带孔焊盘、盲埋孔、不能还原的交叠铜或未锚定端口会将该轨标为 incomplete。大面积平面供电改用[电源平面与地回流检查](plane-power.md)，一并计算供电、孔壁及回流。若需验证负载两端实得供电电压，要把电源到负载的正向与回流压降一起核对。

## 回归

~~~sh
.venv/bin/python regressions/integrity/run.py --cli "$eda_cli" --out work/si-pi-001
.venv/bin/python regressions/impedance-model.py
.venv/bin/python regressions/integrity/power-tests.py
~~~

真机回归在新目录生成 4 层与 6 层原生工程，保存 CLI 实际读回的层序、材料、走线、输入规格、分网报告及汇总。检查合格线和窄线、六层内层带状线及差分线、两种铜厚下的压降、真实参考面开槽，以及无法被 IPC 证实的参考网。截面模型另与独立微带和带状线基准比较；直流模型另与串并联、温漂及金属化孔的手算结果比较。以上也已纳入整组回归。
