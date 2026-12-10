# 开关电源布局与热孔验收

从工程原理图、封装图和器件所选封装的引脚表建立功能映射。对每路电源追踪高频输入旁路、功率地回流、开关节点和输出取样。将指定的顶层局部路径及盘中通孔，与板厂实际层叠、铜形和制造约束一起检查。

## 按工程风险检查

- **换流回路**　从输入旁路正端经功率级到功率地，再回到旁路负端。优先缩小最快电流边沿的回路，把高频旁路放在功率引脚近旁。储能电容按偏压、温度、容差和耐压校核。按每个电源单元分别给出路径长度、铜宽及包络面积的筛查条件。
- **开关与取样**　开关铜按载流、器件手册和寄生耦合确定范围。反馈从设计指定的取样点接出，核对回流参考和与开关节点的间隔。结合电感实际磁轴、屏蔽、间距和装配方向评估耦合。端子轴角可由焊盘几何复核，磁耦合需结合资料或测量。
- **散热与装配**　按独立引脚表核实散热焊盘的网络。由焊盘可用面积、盘径、孔径及净距确定阵列，并验证过孔接入目标铜层。盘中孔的填充、平整度、盖铜及钢网分窗按订单工艺交付。载流、回路电感和温升结合电流密度、压降、热模型及样机核验。

## 顶层换流与通孔的 CLI 检查

定义本工程的 JSON 规格后，打开目标工程并激活 PCB。Python 依赖见 `scripts/dfm-requirements.txt`。

~~~sh
python3 scripts/check-buck-layout.py --cli "$eda_cli" --session "$session_id" \
  --spec project-power-layout.json --out buck-layout.json
~~~

| 规格字段 | 从本工程取得的输入 |
|---|---|
| `ground` | 用于报告底层主地岛面积的网络。`minBottomGroundFraction` 可选，取 0 到 1 间的正比例。 |
| `cells` | 要检查的电源单元列表。每项明确 `regulator`、`inductor`、`inputCap`，以及 `inputNet`、`returnNet`、`switchNet`、`outputNet`。 |
| 每路功能引脚 | `inputPins`、`returnPins`、`switchPins` 分别列出功率输入、功率回流、开关引脚。用 `capPositivePin`、`capGroundPin` 和 `inductorSwitchPin`、`inductorOutputPin` 指定路径另一端。引脚编号可为数字或字符串。 |
| 储能电容 | 每路可另指定 `bulkCap`、`bulkCapPositivePin`、`bulkCapGroundPin`。 |
| `loop` | 给出 `maxArmMm`、`maxHullMm2`、`minCorridorWidthMm`，指定储能电容时再给 `maxBulkArmMm`。顶层字段作为共享限值，各 `cells` 内可填写完整的一组专用限值。 |
| `thermalPads` | 每项指定 `ref`、`pin`、`net`、`rows`、`columns`、`pitchXmm`、`pitchYmm`、`holeMm`、`viaPadMm`。阵列以顶层矩形焊盘为中心并跟随其旋转。当前检查对象为接入相应网络最大底层铜岛的圆形贯通孔。 |
| `inductorAxisChecks` | 可选。每项用 `inductors` 指定一对电感，并声明无方向轴夹角 `targetDeg` 和 `toleranceDeg`。 |

早期工程规格若仅声明电源单元位号和共享孔参数，请按上表补齐各路功能引脚、每块焊盘的阵列字段及需要检查的电感轴角。

可按任务提交一项或多项检查。脚本核实显式映射与原生焊盘，再由同次采集的 Gerber、Excellon、IPC-D-356A 查铜和孔。路径在去除钻孔的同层铜中搜索，按最小宽度收缩铜形，并验证候选线段确实落在铜内。网格搜索可能漏检细小拐角。凸包面积和路径宽度是几何筛查量。

用 `findings` 和 `camIssueCount` 分别判读布局和制造两类结果。原生焊盘、引脚绑定或生产证据缺失时，状态为 `incomplete`。送厂前另跑完整 ERC、DRC 和生产 DFM。批准的验收值及器件映射留在工程规格中。[测试工程的规格示例](../regressions/buck-layout/pdu.json)

## 热孔专用区域规则

通过内置 CLI 查询当前版本的区域规则 API。在多层使用 `FOLLOW_REGION_RULE` 创建匹配孔阵列的区域，绑定专用的孔尺寸和孔间距规则。按盘径、节距及阵列边界核对区域范围，避免影响邻近网络。

在副本中比较改动前后的完整配置。整表写回后若发现域外变化，核对原生专用规则、区域图元和选择器，按当前版本支持的接口单独应用。首次新增某类规则时，回读全局默认项，防止编辑器自动提升该类唯一的显式规则。在区域外以同规格过孔做对照，证明原有默认规则仍会检出违规。冷打开后重新从生产文件核对镀孔、底层铜岛及孔壁净距。
