# 实装丝印遮挡与方向

用 [assembly-silkscreen.py](../scripts/assembly-silkscreen.py) 从嘉立创 EDA 内置 CLI 同步读取活动 PCB 的封装及焊盘、原生 CPL、顶底丝印和生产 Gerber。外层铜和阻焊用于检查开窗露铜。选择已经保存的工程，多板工程传入唯一 PCB 名称或 UUID。依赖与生产 DFM 相同。

## 工程规则

工程维护版本为 `1` 的 JSON。以下示例中的封装、引脚和坐标需由该工程的封装、器件资料及接口定义填写。实际投影来源可用与封装对齐的商城 3D 模型、STEP 投影或独立机械图。投影涵盖装好后的实体包络和会遮住丝印的引线。模型及尺寸来源写入 `source`。

~~~json
{
  "version": 1,
  "bodies": {
    "J1": {
      "footprint": "对应原生封装名称",
      "outlineMm": [[-1.3,-1.3],[1.3,-1.3],[1.3,3.8],[-1.3,3.8]],
      "padAnchorsMm": {"1":[0,0],"2":[0,2.54]},
      "source": "封装原点对齐的连接器机械图"
    }
  },
  "designatorAnglesDeg": [0,90,270],
  "markers": [{
    "ref": "J1",
    "name": "pin-1",
    "kind": "pin1",
    "pin": "1",
    "net": "VSYS",
    "pinMm": [0,0],
    "targetMm": [-2.1,0],
    "opposingPins": ["2"],
    "text": "1",
    "angleDeg": 0,
    "source": "接口图纸中引脚 1 和供电网络的定义"
  }]
}
~~~

- `outlineMm`、`padAnchorsMm`、`pinMm`、`targetMm` 和 `pathMm` 均采用封装零旋转、顶面视角、Y 向上的毫米坐标。外形至少核对两个焊盘。工具以 CPL 和原生封装位置、面别、旋转及坐标互证，底面按 EDA 的焊盘变换实测校验。可用 `footprintUuid` 固定封装版本。 `excludeRefs` 记录确实不装配或无实体的位号。缺模型会以位置报告，相关面保留为人工核验。
- `markers` 通过 `ref`、`name`、`kind` 绑定位号。类型为 `pin1`、`polarity` 或 `interface`。必须用预期引脚、网络、引脚局部坐标和独立资料绑定语义。用 `opposingPins` 检查标记是否偏向相反引脚。可用 `nativeId` 匹配已知图元，特别适合多个接口使用相同文字。没有 ID 时仅关联可唯一匹配的图元。现有字形和直线或折线标记都必须在最终 Gerber 中找到实印笔画。
- 用 `text` 声明文字标记，`angleDeg` 表示相对于器件方向的文字角度，底面按该侧的可读方向考虑镜像。需要图形时，用 `pathMm` 和 `widthMm` 声明同一个折线标记，例如短线加圆头的首脚点。文字可选 `nominalHeightMm` 和 `strokeMm`，默认 1.57 mm 和 0.16 mm。建议位置容差用 `toleranceMm`，默认 0.20 mm。确认配置时用独立图纸审查相近焊盘的归属。

## 核验和确认改板

~~~sh
python3 scripts/assembly-silkscreen.py check --cli "$eda_cli" \
  --project "$project" --spec assembly-silk.json --gerber fabrication/gerber.zip \
  --out work/assembly-silk-check

python3 scripts/assembly-silkscreen.py plan --cli "$eda_cli" \
  --project "$project" --spec assembly-silk.json --out work/assembly-silk-plan

python3 scripts/assembly-silkscreen.py apply --cli "$eda_cli" \
  --project "$project" --plan work/assembly-silk-plan/plan.json \
  --confirm "$approved_plan_sha256" --out work/assembly-silk-approved
~~~

`check` 可省略 `--gerber`，此时核验原生 CLI 同次导出的生产数据。报告按位号和标记给出面别、位置、遮挡者、重叠面积、对应焊盘与网络名。底面没有装配时也保留该面的核验范围和预览。实装遮挡按板面垂直投影测量，斜视遮挡、模型近似和未声明的图标仍需查实装预览。

先交付 `plan.md`、`plan.json` 和顶底丝印前后图。紫灰色为装配体投影。候选位置避开投影、其他丝印、露铜和板边。自动移动范围仅限识别清楚的丝印图元，锁定或位置有歧义的标记留在人工复核。用户确认当前预览后，运行 `apply`。它校验完整计划摘要和工程版本，在独立副本通过原生 CLI 修改，冷启动回读位置、线宽、角度和镜像。最后复验实装丝印、常规丝印、DRC、生产 DFM，比较 CPL、其他丝印、非丝印生产层、钻孔及 IPC。只有已确认的问题解决且复验无新增问题时才交付修复工程。

[回归夹具规则](../regressions/silkscreen/rev-b-assembly.json) 绑定已发布的探针 Rev B 和对应模型投影。回归在副本注入遮挡、错误镜像、首脚和接口标记故障，并另外通过原生 CLI 放置一个 35° 的底面元件核对 CPL 和 Gerber。可单独运行 `python3 regressions/silkscreen/assembly.py --cli "$eda_cli" --out work/assembly-silk-regression`。
