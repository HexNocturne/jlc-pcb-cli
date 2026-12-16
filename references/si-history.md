# 高速接口改版复核

改板后先回答三个问题。原来变差的工况是否恢复？相对上一版有无新回退？最差工况和物理位置是否转移？以下脚本读取工程求解器导出的表格，不启动求解器。示例数值仅用于演示。

## 比较前固定条件

- 给基准版、上一版和候选版各存工程、PCB UUID、叠层与铜图哈希、坐标原点、模型参数、求解器版本、端口和工况清单。由接口真值表和器件资料定义预期工况，避免从结果表反推全集。模型更新时同条件重算三版。缓存键应覆盖实际铜形、叠层、切面、网格和边界条件。
- 对可翻转接口分别记录两种插向、收发方向、复用支路、近远端、上升时间、回流假设与负载。对通孔连接器按物理引脚或孔位分组，保留焊盘、孔壁、残桩及避空的假设。重用局部模型前排除重复计入的寄生。只有实测或模型资料支持时才收窄参数范围。
- 用 [check-channel-matrix.py](../scripts/check-channel-matrix.py) 核对绝对限值，用 [check-si-evidence.py](../scripts/check-si-evidence.py) 对账原生覆盖。将下列相对比较与两者并列。全部回到基准以内的候选仍可能超过设计目标。
- 表格使用 UTF-8 CSV，必填列名唯一。脚本输出输入文件 SHA-256。可在配置的 `expectedSha256` 中按参数名锁定任一数据文件的小写散列，另存配置的可信散列。文件哈希只能证实输入身份，数据与工程的对应关系需由导出流程保证。

## 三版逐工况与峰值比较

[check-sweep-history.py](../scripts/check-sweep-history.py) 的 `percent` 模式接收反射幅度等越小越好的非负百分数。例中每行是一个插向和一个负载系数。实际工程把其余变化的物理条件也列为轴，数值轴用数字，标签轴用字符串。工况集是各轴的笛卡尔积，互斥模式分表。缺行、重复或额外组合均报错。

~~~json
{
  "mode": "percent",
  "axes": {"orientation": ["A", "B"], "load": [0.5, 1]},
  "percentColumns": {"baseline": "ref", "previous": "last", "candidate": "now"},
  "envelopeBy": ["orientation"],
  "deltaTolerancePp": 0.002
}
~~~

上一版 previous.csv 和候选版 candidate.csv 分别如下。两表的 ref 必须逐工况相同，顺序可以不同。

~~~csv
orientation,load,ref,last
A,1,8,9
A,0.5,7,6
B,1,3,4
B,0.5,3,3
~~~

~~~csv
orientation,load,ref,now
B,1,3,3.1
A,0.5,7,7.002
A,1,8,6.9
B,0.5,3,3.02
~~~

~~~sh
python3 scripts/check-sweep-history.py sweep.json previous.csv candidate.csv --details
~~~

也可加 `--baseline baseline.csv`，三份表各自只需工况列和自己的结果列。单独比较 TDR 时设 `mode` 为 `tdr`，沿用[通道表](channel-release.md#切换通道与正反插)的 routes、ends、padFactors、edgesPs 和列名映射，必须提供三份表。用最低和最高阻抗相对目标的最大绝对偏差百分比进行比较。`envelopeBy` 从 path、end、padFactor、edgePs 选取保留的轴，例如保留路径和边沿，跨两端与各负载取峰值。

| 输出 | 如何解读 |
|---|---|
| cases | 按全部轴逐行配对。original 为上一版相对基准的回退数，分解为 recovered 和 remaining。候选相对基准的回退数为 remaining 加 new。 |
| vsBaseline、vsPrevious | 分列候选相对基准、相对上一版的变化。rawIncreases 计所有增加，regressions 只计严格超过 deltaTolerancePp 的增加，单位为百分点。事先按数值精度确定容差，默认为零。 |
| envelopes | 每一版在各组内独立取最大值，再做同样的比较。peakCases 记录各版峰值工况。示例中两组峰值均改善，仍有两行相对上一版回退。 |

默认只报告，成功生成报告退出 0。需要按逐行结果判定时加 `--fail-on-regression baseline`、`previous` 或 `either`，触发时退出 1。输入错误退出 2。峰值改善不会抵消逐行回退。

## 历史切面回算和新网格

分段边界会随布线改变。按原位置和法向在候选铜图回算旧超限点，同时从候选重新生成完整中点与四分点表。用 [check-probe-history.py](../scripts/check-probe-history.py) 对账，避免用新序号代替物理位置。

~~~json
{
  "limitsPct": {"mid": [10, 20], "quarter": [20]},
  "positionToleranceMm": 0.00001, "angleToleranceDeg": 0.01,
  "meshTriggerPct": 16,
  "expectedCounts": {
    "previous": {"mid": 1, "quarter": 2},
    "current": {"mid": 1, "quarter": 2}
  }
}
~~~

四份表采用同一表头。以下是上一版的完整示例。

~~~csv
id,kind,net,layer,xMm,yMm,normalDeg,model,targetOhm,status,ohm
m1,mid,SIG_P,L1,3,2,90,differential,100,solved,121
q1,quarter,SIG_P,L1,2,2,90,oneArm,100,solved,49
q2,quarter,SIG_P,L1,4,2,90,differential,100,solved,95
~~~

~~~sh
python3 scripts/check-probe-history.py probes.json previous.csv replay.csv current.csv --dense dense.csv
~~~

- **previous、current** 各自在表内使用唯一 id，均须包含配置的所有采样类型。按独立切面清单给出 expectedCounts，防止整行遗漏。旧新表之间不按 id 配对。每类限值按百分数严格递增，等于限值算在范围内。
- **replay** 至少包含上一版超过各自最小限值的全部已求解点，沿用旧 id、kind、网络、物理铜层、坐标、法向和目标。法向允许反向，默认位置与角度容差均为零。若旧点落在钻孔、无铜区或无法求解，分别填 drill、noCopper、unsolved，ohm 留空。保留记录并在新网格检查对应过渡。
- **模型** 已求解行填 solved。differential 填差分阻抗，single 填单端阻抗。oneArm 填单臂原值和差分目标，脚本将原值乘二作筛查。回算发生 differential 与 oneArm 互换时另记 modelChanged，与是否超限有重叠，需单独复核其可信度。
- **dense** 与 meshTriggerPct 同时给出或同时省略。沿用候选 id 与模型，至少加密复算候选中偏差绝对值达到触发值的全部已求解点。逐类比较 refinedSubset.flips。若阈值附近有翻转，扩大加密范围并检查收敛，保留初始与细化结果。

按类型和阈值分列 previous、replayOfOutliers、current 与 refinedSubset。计数有重叠，禁止相加作为总数。退出 0 表示所给数据完整且回算、当前和加密结果均在限值内，1 表示超限。退出 2 时若有报告，查看 hasUnresolved 和 hasViolations，若只有标准错误，先修正输入。

## 把结果带回 PCB

按最差的具体工况定位到连接器引脚、焊盘出口、颈缩、换层孔和回流路径。优先调整扇出、对称性和回流连续性，保留原厂焊盘与机械边界。检查[参考面投影](si-pi.md#看结果与定位)后再调整避空。每轮重新导出同版生产资料，复查 DRC、网络、孔径、线隙、长度、[过孔与丝印](production-verification.md#丝印到过孔的净距)和全部插向。局部截面与通道模型只能筛查风险，实板时域反射、眼图、协议和互操作性另列。
