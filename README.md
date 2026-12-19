# 电机设计数据校验工具（MDCA）

**Motor Design Data Checker**

[English](README.en.md) · [MIT 许可证](LICENSE)

检查电机设计数据的单位、工况和计算结果是否一致，并生成可追溯的审计报告。

> ## ⚠️ 使用前必读：五条限制
>
> ```text
> ① 它审的是「这批数据自己能不能立住」，不是「这台电机好不好」。
>    所有 PASS 都只是数据层结论，不代表真实电机安全。
>
> ② A 路（默认）不产生温度。它没有自己的热阻、没有自己的实测，
>    所以它不能告诉你电机的真实温度是多少——那是 B 路插件的事，而 B 路默认关闭。
>
> ③ 它发现不了「所有数都错但互相自洽」的情况。
>    例如整批数据都来自同一个错的模型：口径一致、KCL 自洽、效率闭合，
>    审计器会判 AUDIT_PASS。它只能审内部一致性，不能审与真实的一致。
>
> ④ 回测的 72/72 是「断言命中」，不是「判据被证明正确」。
>    每条期望值来自独立物理恒等式或文献数字，但阈值（温度读数不确定度、
>    功率不确定度）仍是工程约定。
>
> ⑤ 电磁链闭合判据只覆盖已登记的错法谱系（4 倍匝数-磁通抵消、
>    √2 电流口径、R∝N 误缩放、2D 铜损移交、效率分母混用…）。
>    新错法会落到「仅报残差、不给指纹」。
> ```

**它坐在 AI / 代理模型 / 优化器 与 Motor-CAD / Maxwell 之间，是一道独立闸门。**

```text
输入   任意来源的一批数据（ai / optimizer / human / external），单个或批量
输出   每条数据的审计状态、原因码、矛盾定位、四档分级、可追溯报告
价值   把「物理上不可能」与「暂时不知道」分开；让人工与外部仿真集中到值得的地方
不做   替代仿真、承诺真实性能、证明电机安全
```

---

## 一、两条路

```text
A 路（主线，默认）  不产生数据，只判断别人给的数能不能用
                   口径 → 契约 → 溯源 → 电磁链闭合 → 热自洽反推 → 分级

B 路（插件，默认关）自己算温度：两热阻 / 三节点 / 区间 / 压力测试 / 几何缩放
                   需要 `--plugins thermal,scaling` 或 case 里显式声明才启用
```

为什么 B 路默认关：
B 路的热阻是借来的，没有一个对应某台真实电机；用它算出的温度能自洽，但不是验证。
A 路不需要它，也就不会重犯这个错。

---

## 二、命令

```bash
# A 路（默认）
python -m mdca audit cases/           # 目录扫描 .json / .jsonl
python -m mdca review docs/预审模板.csv --out-dir out/demo --md out/demo.md --tasks out/demo/补件.csv
python -m mdca audit docs/预审模板.csv --out-dir out/demo  # 独立 audit.json 和 ledger.jsonl
python -m mdca audit cases_ai/AI01.json   # 看矛盾定位长什么样
python -m mdca validate case.json     # 只做校验，不计算
python -m mdca palette <md或目录>      # 口径审计（扫 Markdown 里的数字）
python -m mdca plugins                # 列插件与默认状态
python -m mdca selftest               # A 路冒烟（7 条）
python -m mdca check 300              # A 路边界算例（18 条）

# B 路（显式启用）
python -m mdca audit cases/ --plugins thermal,scaling
python -m mdca selftest --plugins thermal,scaling
python -m mdca check 300 --plugins thermal,scaling

# 回测与自测
python road_a_backtest.py             # 五大真实数据集，72 条断言
python -m mdca.inverter selftest      # 反推器判据（19 条）
python baseline_b_road.py --diff      # B 路 35 个算例与基线逐字段对比

# 批量审查外部候选（把一堆审计结果变成可行动的分类）
python -m mdca.review cases_ai/                        # 控制台 + out/review.json
python -m mdca.review cases_ai/ --md out/review_ai.md  # 额外写 Markdown 报告
python -m mdca.review cases/ cases_negative/ cases_ai/  # 一次审多批

powershell -File run_tests.ps1        # 全部 20 项
```

---

### 离线查看审计结果

在浏览器打开 [MDCA 可视化原型](docs/MDCA-graphite-review.html)。下载到本地后可直接使用，无需启动服务。总览默认显示 I1 同温反例。点开审计明细、未检查的判据、输入原值与证据，分别核对线索、缺项和来源。

运行 `python -m mdca audit cases_ai/AI01.json --out-dir out/view01`，在总览点「打开 audit.json」选择生成的文件。支持单例和批量 schema 1.0 审计报告（最多 16 MiB）。仅在本页读取，不重算、不上传。预审、补件与公式链页是内置示例，不能替代这份报告。Motor-CAD 页仅供人工核对字段，尚不支持读取 .mot、调用求解器或验证实测。

总览保留申报记录 `reported`。I1 在 `consistency.thermal_single.I1_kcl.comparison` 保存实际参与判定的数值、残差、门槛和超差状态。绕组超差时可展开候选闭区间，摘要的舍入值不用于判定。旧报告缺失的精度需重跑获得。

出现 `V1_unit` 时保留输入原值，不推断或换算错误单位。受影响的单工况检查在 `coverage.skipped` 中列出 `invalid_units`，无关检查可继续。覆盖为零时不能据总体状态判断热平衡通过。I1 与 I2 可能共享温度和损耗证据，拦截数量不能用作独立故障数。

### 运行诊断

audit 和 review 默认将 INFO 及更高级别的运行事件写到 stderr，原有控制台报表仍写到 stdout。每条日志含时间、事件名、run_id、命令与耗时。可用 PowerShell 的 2> 将诊断保存到单独文件。排错时先找 run_end 的计数和最后成功阶段，再按同一 run_id 回查输入读取、插件、来源校验、账本追加及报告写入事件。

运行错误与业务判定可分别查看。插件事件同时记录算例 ID、源文件名和适用的行号或数组索引。CSV 和 JSONL 的物理行号从 1 开始，JSON 数组索引从 0 开始。相对证据路径以源文件所在目录为基准。

报告先写到目标目录内的临时文件，全部写完并同步到磁盘后逐个原子替换。若第二次替换失败，首份报告可能已经更新，可查 stderr 的 report_publish_failed 和 published 计数。audit 在写报告前已追加的账本记录会保留。调用 Python API 时，scaling 在本次工作副本中派生热阻，原候选可用于下一次审计。

零候选或发现确定的输出路径冲突时退出码为 2，已有报告与账本保留。部分输入失败时仍处理有效候选，audit 按原业务结论退出，review 返回 2。预检之后的实际 I/O 错误按原有行为处理，并记录对应写入阶段。

### 如何理解账本的输入变更

`audit` 在报告的 provenance 和新账本行记录 `case_hash_version=2`。同一个 case_id 按上一条记录比较。新版摘要覆盖申报温度、元数据、多工况、拓扑、基准身份、来源类型、契约错误、声明和启用的插件、外部证据路径与预期和实际哈希，以及缩放前后参数。候选文件名、展示行号、描述和运行时间不参与。代码、约束版本在溯源字段单独记录，后续分级配置独立于候选输入。

| comparison | 含义 |
|---|---|
| first | 首条记录 |
| match / changed | 当前版本字段相同 / 有变化 |
| legacy_match / legacy_changed | 历史行缺版本或版本为 1。使用旧算法比较，新增字段从本次开始追踪 |
| incompatible | 未知版本或摘要缺失，需人工核对 |

记录为 changed 或 legacy_changed 时，报告原因含 input_changed_since_last_audit。旧记录保留原样。切换有效插件也属于输入变化。多版本混跑时，旧版程序无法识别新版摘要，审计同一本账本请使用新版。

本地账本按记录加锁，比较和追加在同一个锁内完成。尾行缺换行时先补分隔符，残缺记录按损坏项读取，后续有效记录仍可追踪。批内按追加顺序增量更新索引。使用过程中请避免手工改写账本。

## 三、一次 A 路审计经过什么

```text
candidate.json / .jsonl
   ↓
① 契约校验      schema 1.0 结构、枚举、必需字段            → P0_contract
② 溯源校验      外部来源 sha256 不符或缺失                  → P1_source_hash
③ 硬拦截        未验证数据无 conservatism 声明              → V2_unverified
④ 口径冲突      8 个可混字段（匝数/维度/含端部/工况…）冲突    → V3_palette_mix
⑤ 适用域        候选超出校准域                              → D1_out_of_domain
⑥ 电磁链闭合    λpm / Kt / 反电势 / 铜损 / 匝数缩放 / 效率   → C1_* / C2_* / C3_*
⑦ 热自洽反推    KCL 残差 / 隐含热阻 / 多工况集合交集        → I1_* / I2_* / I3_* / I4_*
   ↓ B 路插件启用时额外执行
⑧ 温度计算      两热阻 / 三节点 + 热反馈迭代
⑨ 区间包络      单调顶点求值（含 N≥0、g<1 前提检查）
⑩ 压力测试      A（放宽 10%/20%）/ B（alpha）/ C（gamma×2）
   ↓
⑪ 结论 + 四档分级 + JSON 报告 + 追加账本
```

**关键行为**：校验失败**拒绝继续**，不是「报个 FAIL 但照样往下算」。这是代码级禁止，不是报告级提醒。

---

## 四、候选契约（schema 1.0）

完整定义见 [mdca_schema.json](mdca_schema.json)，校验器 [mdca/schema.py](mdca/schema.py)。

```jsonc
{
  "schema": "1.0",
  "case_id": "joint-A-body-conduction",
  "source_type": "ai | optimizer | human | external",
  "benchmark": "BM1",                     // 非空表示这是测试基准
  "params": {
    // ---- 必需（A 路最小集）----
    "Pcu": { "value": 13.6, "unit": "W", "palette": { "temp_basis": "20C" } },
    "Pfe": { "value": 5.33, "unit": "W" },
    "Ta":  { "value": 40.0, "unit": "C" },

    // ---- 热阻：A 路可选（给了就参与反推对照），B 路必需 ----
    "Rws": { "value": 1.16, "interval": [0.90, 1.45], "unit": "K/W",
             "palette": { "turns": "6", "method": "analytic", "end_winding": "included" },
             "verified": true, "source": "基线档案 2.2c ⑧" },
    "Rsa": { "value": 2.03, "unit": "K/W" },
    "Peddy": { "value": 15.24, "unit": "W", "conservatism": "conservative" },

    // ---- 电磁链闭合：全部可选，给了才审 ----
    "N_coil":    { "value": 6,  "unit": "turns" },
    "lambda_pm": { "value": 10.46, "unit": "mWb" },
    "Kt":        { "value": 78.5, "unit": "mN.m/A", "palette": { "current_basis": "peak" } },
    "R_phase":   { "value": 0.018, "unit": "Ohm" },
    "I_rms":     { "value": 15.9, "unit": "A" },
    "eta":       { "value": 90.7, "unit": "%" }
  },

  // ---- A 路反推器专用的三个顶层扩展（都可缺省）----
  "reported": { "Tw": 102.66, "Tr": 120.95 },   // 对方申报的节点温度
                                              // 真实台架可加 "Tw_unc": 2.0（读数不确定度，K）
  "operating_points": [                          // 多工况点
    { "Ta": 45, "Ts": 96.82, "Tw": 160.43, "Pcu": 572.17, "Ptot": 705.42 }
  ],
  "topology_spec": { "Req_w": 0.07, "Req_sr": 0.382, "Rfc": 0.167 },

  "limits": { "Tw_max": 155.0, "Tr_max": 150.0, "temperature_type": "mean" },
  "calibration": { "delta_cal_K": 33.0, "source_type": "external_model_mismatch" },
  "domain": { "Ta": [10, 60], "Pcu": [5, 30] },
  "scaling": { "reference_geometry": {}, "reference_R": {}, "geometry": {} },
  "sources": [{ "path": "refs/x.pdf", "sha256": "…" }]
}
```

### 口径字段（11 个）

| 字段 | 取值 | 说明 |
|---|---|---|
| `turns` | `"6"` / `"8"` | 匝数版本 |
| `dim` | `2D` / `3D` | 维度 |
| `method` | analytic / fem / measured / design_target | 获取方式（**不参与冲突判定**） |
| `end_winding` | included / excluded | 是否含端部 |
| `scope` | motor / module | 本体 / 模组 |
| `load_case` | continuous / peak / rated | 工况 |
| `current_basis` | rms / peak | 电流口径 |
| `temp_basis` | 如 `"20C"` | 参考温度 |
| `baseline` | 任意 | 降幅/占比基准 |
| `convergence` | converged / not_converged | 收敛状态 |
| `verified` | true / false | 验证状态 |

**8 个字段参与「混用即错」判定**（`MIX_BLOCKING`）。`method` 不参与——仿真的齿槽转矩除以解析的连续转矩、解析转矩除以设计目标质量，都是正常工程做法。

### 两条硬约定

```text
① Pcu 必须声明参考温度（palette.temp_basis）。用工况值当 20℃ 基准，
   热反馈迭代会把温度放大 64 K（真实踩过）。
② domain 的区间必须与 params 同参考温度，否则超域判断无意义。
```

---

## 五、状态与分级

### 5.1 状态（一套词，不再分路）

```text
—— 数据层（A 路与 B 路共用）——
AUDIT_BLOCKED    输入被判死：契约 / 单位 / 口径冲突 / 哈希 / 负值 / 区间 /
                 参考温度 / 电磁链不闭合 / 热 KCL 不自洽 / 隐含热阻为负
AUDIT_REVIEW     数据可用但需人看：超域 / 外推 / 未验证但声明保守 / 基准豁免
AUDIT_PASS       口径、契约、溯源、以及已提供的电磁-热判据全部过审
                 ⚠ 只表示「这批数据没有明显毛病」，不表示可信，更不表示电机合格

—— 温度层（仅 B 路启用时）——
POINT_PASS / BOX_PASS    点值 / 区间上界未超限且校准有效
MODEL_FAIL               明确超限
MODEL_REVIEW             外推 / 贴边 / 缺校准 / 超域 / 压力翻转 / 模型失效
COUPLING_FAILED          热反馈不收敛（g ≥ 1）或超迭代上限

—— 求解器层 ——
SOLVER_UNKNOWN   求解器没给出结论：插件加载失败或插件缺必需参数
                 （注意：这不是「数据不可用」，数据不可用是 AUDIT_BLOCKED）
```

### 5.2 四档分级

规则在 [grading.json](grading.json)（grading-1.4，带 version 与 changelog），实现 [mdca/grading.py](mdca/grading.py)。

```text
淘汰      模型层明确违规、耦合失稳、模型失效，或硬拦截属物理/数学上不可能
继续优化  A 路全干净（AUDIT_PASS）；或温度层通过但裕度 < 10 K / 贴边 < 5 K
人工复核  REVIEW / UNKNOWN / 缺校准 / 超域 / 外推 / 压力翻转 / 数据未验证
送外部    温度层通过 + 校准有效 + 在域内 + 裕度 ≥ 25 K
```

**两条硬约束**：

```text
① 分级只能比原状态更保守。MODEL_REVIEW / SOLVER_UNKNOWN 永不能升到「送外部」。
② AUDIT_PASS 只在「继续优化」档，永不进「送外部」——
   A 路不产生温度结论，没有资格推荐送 Motor-CAD / Maxwell。
```

**阈值依据**（存于 `grading.json` 的 `thresholds_basis`）：

```text
margin_small_K = 10 K   实测残差下限 7.70 K，取整并留 30% 余量
margin_ample_K = 25 K   = 10 K + 压力测试 P0+20% 的典型温升影响（约 15 K）
near_limit_band_K = 5 K ≈ 2× 热电偶不确定度（±2K）+ 1K
```

证据等级：**工程约定（派生自实测残差，非文献值，非实测标定）**。残差来自单台水冷电机。

---

## 六、A 路的判据

实现见 [mdca/inverter.py](mdca/inverter.py)（1477 非空行，19 条自测）。核心方法只有一句：
**不需要自己的热阻与实测，用对方给的数检验对方给的数。**

### 6.1 电磁与功率链闭合（C1~C3）

| 判据 | 检验的恒等式 | 可定位的错法 |
|---|---|---|
| `C1a` | `λpm = N_series · kw · Φ_pole` | 「N 用每线圈匝数、Φ 用 N 个线圈合计磁通」的 4 倍互相抵消 |
| `C1b` | `Kt = 1.5 · p · λpm` | peak / rms 电流基准混用（差 √2） |
| `C1c` | `E_line_pk = √3 · ωe · λpm` | 相电势当线电势（差 √3） |
| `C1d` | `E_line_pk / U_bus` | 空载比值 ≥0.88 提示复核，带载能力另需 dq、电流上限与调制方式 |
| `C2a` | `Pcu = 3 · I_rms² · R_phase` | I_peak 未除 √2 / 漏乘 3 / 2D 不含端部 |
| `C2b` | 同温、同材料、同平均匝长及并联方式，固定线规 R ∝ N，固定总净铜面积 R ∝ N² | 缺少约束时展示两项参照并复核 |
| `C2c` | 净铜或含漆导线面积除以包络或整槽面积 | 列出全部相容口径，申报口径明确时核对该项 |
| `C3a` | `P_out = T_out · ωm` | — |
| `C3b` | `η = 1 − P_loss / P_in` | 误用 `P_out` 作分母 |

约束版本 `mdca-constraints-1.1` 要求磁链提供每相有效串联匝数 `N_series`，转矩常数提供 `Kt.palette.current_basis`（peak 或 rms），效率提供同一功率边界的总损耗 `P_loss`。缺项见 `consistency.coverage.skipped`。

改匝时在 `R_phase.palette.winding_constraint` 声明 `fixed_wire` 或 `fixed_total_copper`。`K_f.palette.slot_fill_basis` 可选 `net_cu_over_slot`、`net_cu_over_envelope`、`enamel_cu_over_slot`、`enamel_cu_over_envelope`。这两个字段可同时使用。

### 6.2 热网络反推（I1~I4）

| 判据 | 检验什么 |
|---|---|
| `I1` | 给定 `(R, P)` 与申报 `Tw/Tr`，检验稳态热流守恒（KCL）。可比对 6 种候选指纹：`kcl_missing_pcu_in_rsa` / `topo_rotor_on_winding` / `unconverged_cold` / `unconverged_1step` / `kcl_pfe_through_rws` / `kcl_missing_peddy` |
| `I2` | 反推隐含热阻：有 `Ts` 时解耦求 `Rws/Rsa/Rrs`，没有时给**严格代数上下界**；检验 `R>0`、`g<1`；用 Boglietti 2008 `R₀ = 0.167/A` 反算隐含换热系数倍数 |
| `I3` | 多工况有界误差反推，求可行区间交集 `∩ S_k`——**空集即严格证伪「热阻是常数」**；Spearman 判单调漂移，**检出漂移即升 REVIEW**（认可物理成因，但不许当常参数外推）；检出「计算通过、实测超限」的漏报点 |
| `I4` | 串并联支路合成、Energies 2021 Eq.(4) 端部铜损占比 |

**先判热平衡，再查原因。** 稳态模型下，绕组或转子温度残差超过各自的 `0.5 K + 申报不确定度`，仍报 `I1_kcl_violation / BLOCK`。指纹只提供排查线索，不改变判定。

绕组超差时，`I1_kcl.Tw_fingerprint_candidates` 列出所有与申报值相差不超过 0.35 K 的候选，按标识排序。每条含指纹、候选温度、绝对差和核对建议（`fingerprint / value_C / diff_K / check`）。空列表表示未匹配；只有一个候选时保留旧的 `Tw_fingerprint`、`Tw_fingerprint_value_C`、`Tw_fingerprint_diff_K`。转子仅在自身残差超差时提示拓扑线索，匹配窗口仍为 0.15 K。绕组无匹配或有多个候选时，不据此标红某个部位。

例如[回归算例](test_thermal_diagnosis.py)申报 50.000 ℃，完整模型复算 53.333 ℃。直接使用冷态铜损和漏计涡流损耗都能得到 50.000 ℃。要区分两者，需核对铜损温度修正记录和定子热流合计中的 Peddy。

判据的文献依据：Boglietti 2008（`R₀=0.167/A`、接触间隙 0.01~0.10 mm、绕组等效导热拟合式）、
Energies 2021（Eq.3~7 端部二阶模型）、Wallscheid & Böcker 2016（LPTN 全局辨识）、
Ragot & Maquin 2005 / Raïssi 2005（有界误差集合成员检验）。

### 6.3 一个真实例子

外部模型给的 10 个方案，申报温度看似「裕度极大」（Tw 在 52~103℃）。审计器不需要任何自己的热阻，只做一件事：

```text
用它自己的 Rws、Rsa、Rrs、Pcu、Pfe、Peddy、Tw、Tr
代入稳态热流守恒方程
→ 发现它的 Tw 与自己的损耗/热阻不自洽，残差 −7.4 ~ −44.1 K
→ 核对两条线索：定子到环境的温升是否漏算 Rsa·Pcu；
                转子热阻是否接到了绕组节点而非定子节点
```

10/10 全部命中，指纹匹配残差 ≤ 0.005 K。判据定义见 §六。

### 6.4 审计覆盖率：PASS 必须说清「审了几条」

判据只在字段齐了才会跑。只给 `Pcu`/`Pfe`/`Ta` 三个数的候选，一条判据都触发不了，结果同样是 `AUDIT_PASS`——但那是「没东西可审」，不是「很干净」。

所以每次审计都带一个覆盖率：

```text
审计覆盖率：审了 3/11 条判据，8 条因缺字段未审
  未审：C1a_flux_linkage、C1b_kt_flux、C3a_mech_power…
```

`AUDIT_PASS` 且覆盖率为 0 时，结论里会直接写明：

```text
⚠ 本次自洽性判据 0/11 条被触发（字段不足），该 PASS 只覆盖口径层，
  不代表数据自洽性已被检验。
```

这堵的是一个反直觉的漏洞：**少给字段反而更容易过**。判据表与所需字段见 `mdca/inverter.py` 的 `CHECK_REQUIREMENTS`，自测 ⑬~⑮ 守着它。

### 6.5 判据码落在哪个部位

`mdca/anatomy.py` 把判据码映射到电机部位，供可视化用。部位有六个：绕组槽 / 磁钢气隙 / 定子→机壳热路 / 转子支路 / 母线反电势 / 数据层。

两条纪律来自原型 v2 的教训（第一版满屏红等于没高亮）：

```text
红只给 primary 一处，且 fill；次重一律橙、只 stroke；其余淡灰
数据层（单位错 / 哈希不符 / 口径混用 / 没来源）没有几何位置，
  只做旁标签，禁止硬涂到零件上——假定位违背「只审不算」
```

一条 issue 可以落在**多个**部位：I1 的 `kcl_missing_pcu_in_rsa` 同时进「绕组槽」和「定子热路」——铜损在绕组，漏掉的却是流经 Rsa 的那段压降。指纹比判据码更准，所以指纹优先。

未登记的判据码一律归数据层：宁可不上图，也不猜位置。

AI01 的实际输出：

```text
primary   定子→机壳热路   BLOCK  #e5484d fill   [I1_kcl_violation, I2_negative_implied_Rws]
secondary 绕组槽          BLOCK  #e8862e stroke [I1_kcl_violation]
secondary 转子支路        BLOCK  #e8862e stroke [I1_kcl_violation]
数据层     7 条 V2_optimistic
```

---

## 七、B 路插件（默认关）

```text
mdca_plugin_thermal.py   温度计算适配器（两热阻 / 三节点 / 区间 / 压力测试）
mdca_plugin_scaling.py   几何缩放适配器（候选几何 → Rws/Rsa/Rrs）
```

### 开关优先级

```text
1. CLI        --plugins thermal,scaling
2. case JSON  "plugins": {"thermal": true}   或   "plugins": ["thermal"]
3. 环境变量    MDCA_PLUGINS=thermal,scaling
4. 默认       关闭
```

`--plugins ""` 是「显式全关」，与「不传」不同（不传会往下一级落）。
插件名拼错当场报错；插件被显式启用却跑不起来时报 `SOLVER_UNKNOWN`，**绝不静默降级回 A 路**。

### 两条公式

```text
两热阻：Tw = Ta + Rsa·Pfe + Req·Pcu
三节点：Tw = Ta + Rsa·(Pfe+Peddy) + Req·Pcu
        Tr = Ts + Rrs·Peddy
热反馈：Pcu(Tw) = P0·[1 + α·(Tw − Tref)]
        g = α·Req·P0           g ≥ 1 ⇒ COUPLING_FAILED
解析解：θ = N/(1−g)
```

区间处理**不用逐式传播**（Rsa 与 P0 在公式里多次出现会爆炸），而是单调顶点求值：在 `N≥0、g<1` 前提下 θ 对每个参数单调不减。

### 缩放律

```text
Rws ∝ L_ins / (λ_eff · A_slot)     A_slot = Z · P_slot · L
Rsa ∝ 1 / A_case
Rrs ∝ g / (λ_air · A_gap)          A_gap = π · D_gap · L
```

未校准，自动附 ±25% 区间；偏离基准超 30% 判 `S2_extrapolation → REVIEW`。
**缩放会覆盖 case 里手填的热阻**——报告里会显式打印「缩放覆盖：Rws 手填 1.16 → 缩放 0.7733 K/W」。

---

## 八、回测：五大真实数据集

[road_a_backtest.py](road_a_backtest.py) 对**文献 / 实验 / 工程记录里的原始数字**做回测，72 条断言：

| 集 | 数据集 | 断言 | 关键结论 |
|---|---|---|---|
| 1 | joint-module 电磁-热真实事故 | 29/29 | λpm 4 倍陷阱、8 匝母线 97.9%、R∝N²、2D 铜损、效率分母、铁损误乘 Req 全部命中；**90.7% 那条本就正确，未误报** |
| 2 | AI 组 10 个外部模型方案 | 7/7 | 10/10 命中 KCL 违规与拓扑错挂，指纹残差 ≤ 0.005 K |
| 3 | Energies 2021（4 kW TEFC） | 10/10 | `Req,sr ∥ Rfc = 0.1162`、Rws 占比 37.6%、Rfc 四频率交集为空（5.75×） |
| 4 | AIP Advances 2023（五功率点） | 8/8 | 最大正残差 16.5 K → `Δ_cal = 33 K` 由机器算出；8.8 kW 漏报点 |
| 5 | Motor-CAD EV_5 | 16/16 | Rws 区间交集非空（可当常数）/ Rsa 交集为空且降 63% / 非单调温升 |

**最有价值的两条**：

```text
· Δ_cal = 33 K 原本是「人工读点 + γ=2 拍的」，现在是机器从原始五点数算出来的
· 任务 2 的「漏报率 0% 还是 100% 取决于 Tw_max 取 155 还是 180」——
  现在有了不依赖该参数的结论：固定 Rsa 模型外推 7/7 漏报，
  最大低估 62.7 K，加 33 K 裕度后仍剩 4 点
```

### 8.1 批量审查：把审计结果变成可行动的分类

`mdca/review.py` 不是「再跑一遍 audit」，而是把一批结果分成**五类**，每类对应一个动作：

| 分类 | 判据 | 该怎么处理 |
|---|---|---|
| **模型内矛盾** | 电磁链或热守恒检查触发 BLOCK（`C1~C3` / `I1~I4`） | 核实输入、模型前提和推导后重跑 |
| **格式不对** | 任何非 `V2_` 的 BLOCK（契约/单位/口径/哈希/负值） | 让对方按契约重交 |
| **数据没来源** | 只有 `V2_*` | 找来源或补 conservatism 声明，**不是找错** |
| **待人工确认** | REVIEW（超域/外推/基准豁免） | 人看一眼 |
| **已审项通过** | `AUDIT_PASS` | 检查覆盖范围，补齐本轮需要的项目 |

控制台和 Markdown 按候选列出原始状态、来源、补件动作、已审和未审项目。JSON 沿用历史分类键及标签。参见[预审试用说明](docs/预审试用.md)。

用 `--compare out/before/review.json --out-dir out/after` 对比两轮，按唯一 case_id 列出状态、原因码和检查覆盖变化。重复 ID 不自动配对。

优先级是刻意排的：**「连比较都做不了」比「数据能用但不知真伪」更根本**，所以只要存在任何非 `V2_` 的 BLOCK，就不能归入「数据没来源」。

还会做两件 audit 本身不做的事：

```text
① 候选指纹聚合：单个匹配沿用「code[Tw=..., Tr=...]」；
   多个绕组候选按「Tw候选={...}」合并统计一次。重复出现时核对共用来源。

② 盲区提示：case 带 scaling 段但缩放插件没启用时明确写在报告里。
   这类 case 的结论是「没审」，不是「没问题」——
   不提示的话，「全干净」会被读成「没问题」
```

实际效果（`cases/` + `cases_negative/` + `cases_ai/` 共 27 条）：

```text
物理不可能 10  (37.0%)
格式不对   10  (37.0%)
数据没来源  2  ( 7.4%)
待人工确认  1  ( 3.7%)
全干净      4  (14.8%)

候选指纹：I1_kcl_violation[Tw=kcl_missing_pcu_in_rsa, Tr=topo_rotor_on_winding]  10  ← 重复出现
盲区提示：3 条 case 有 scaling 段但缩放插件未启用
```

---

## 九、测试

```text
run_tests.ps1     20 项
  A 路  plugins 15 / provenance 9 / scaling 5 / schema 15 / grading 17 /
        palette 5 / mdca A 路 7 / check A 路 18 / inverter 19 / backtest 5 集 /
        review 10 / doc 一致 / anatomy 7 / spec_audit
  B 路  thermal 13 / thermal 插件 8 / scaling 插件 4 / mdca B 路 10 /
        check B 路 18+MC / B 路基线 35（差异必须为 0）
```

### 措辞纪律

```text
「18 条边界算例全部命中预期」= 18 个算例均命中各自期望的判定。
这 ≠ 漏报率（判 PASS 而外部复核不通过）。后者样本量为 0。

「72/72 回测通过」= 断言命中，≠ 判据被证明正确。
```

---

## 十、明确没做的

```text
✓ 转子/磁钢节点     已支持（Peddy>0 自动三节点）
✓ Rws/Rsa 缩放律    已支持（scaling 段）
✗ Z3 / Lean 后端    方案 5 自述「MVP 不预设 Z3 必要」，成本 3~4 周
✗ pint / SymPy      公式不足 10 个且已人工核过两遍
✗ 转子温度的区间    只给点值，不给包络
✗ 转子温度的校准裕度 Δ_cal 只加在绕组上（来自绕组残差，对转子无依据）
✗ 绝对温度残差      卡在损耗分离与独立热阻两个前置
✗ 暂态 / 负载谱     仅稳态
✗ 退磁判定          仅一维磁路裕度，无 FEM
✗ GUI               仅 CLI
```

## 十一、已知限制

**以下每条都有实测或文档依据，不是免责声明。**

```text
① 校准只有外部模型对照，没有本机实测。source_type=external_model_mismatch 意味着
   残差来自「别人的模型 vs 实测」，model_similarity_assumed=true 是未验证的让步。

② Rsa 随温度剧烈变化（40~125℃ 内降 63%，实测于 Motor-CAD EV_5），Rws 只变 15%。
   ⇒ 「热阻是常数」只在窄温度窗内成立；校准点与目标工作温度差不得超过 ±15 K。

③ 「绕组温度」在真实电机里是分布而非单值。Motor-CAD EV_5 上槽内 115℃、热点 159℃，
   差 40 K。temperature_type（mean/hotspot）必须写明，否则残差无意义。

④ 线性热网络对边界温度变化的传递率是 83%~91%（实测），不是 1:1。
   约 0.13×ΔTa 的偏差是结构性的，不能靠常数 Δ_cal 消掉。

⑤ 三节点结构的残差 2~4 K 只来自单台水冷电机的跨工况预测；
   自然对流 / 机身导热电机的残差未测。

⑥ A 路的 I3 判据用 delta_T_K=1.0 K、rel_P_unc=2% 两个工程假设构造可行区间。
   它只用来判「交集是否为空」，绝不输出「Rsa = 0.0388 ± 0.002」这类定量区间。
```

---

## 十二、证据等级约定

```text
A  从 PDF / .mot 文本直接提取，可用 refs/ 原件复核
B  人工读点或截图，标 ±1℃ 等不确定度
C  由 A/B 推算，原文未直接给出（不得称为「文献结论」）
U  来自用户工程文件，待提供原件
```

核实记录随内部研发日志保留，未随仓库公开。

---

## 十三、文件

下表按去除空白行后的行数统计。

| 文件 | 非空行 |
|---|---:|
| `mdca/cli.py` | 1150 |
| `mdca/inverter.py` | 1477 |
| `mdca/palette.py` | 894 |
| `mdca/review.py` | 681 |

```text
顶层
  README.md                     用法、判据、限制
  LICENSE                       标准 MIT 许可证
  CONTRIBUTING.md               改判据的六步流程
  pyproject.toml                项目元信息（可 pip install -e .）
  requirements.txt              无第三方依赖，仅注明 Python ≥ 3.9
  .github/workflows/ci.yml      CI：Python 3.9 / 3.12 上跑全量

包结构
  mdca/                         22 个 mdca 模块（含 __init__.py 和 __main__.py），主命令 `python -m mdca`
  pilot_bundle.py               在 out/pilot 构建本地源码试用 ZIP，不上传
  pilot_check.py                解压后核对清单和文件内容
    csv_input.py                带单位的 CSV 预审表读取与行级校验
    cli.py                      主入口（校验→拦截→插件→判定→分级→账本）
    inverter.py                 A 路核心判据：电磁链闭合 + 热守恒反推
    anatomy.py                  判据码 → 电机部位映射（可视化地基）
    palette.py                  口径层（11 字段 / 11 规则 / Markdown 扫描）
    schema.py                   契约校验器
    provenance.py               溯源层（sha256 / 代码指纹 / 账本）
    grading.py                  四档分级（配置驱动）
    plugins.py                  插件注册表与四级开关
    plugin_thermal.py           B 路适配器：温度计算
    plugin_scaling.py           B 路适配器：几何缩放
    thermal.py                  B 路本体（A 路不 import）
    scaling.py                  B 路缩放律本体
    checks.py                   B 路随机回代自检
    review.py                   批量审查外部候选（五类分类 + 指纹聚合）
    run_diagnostics.py          审计与批量审查的运行诊断
    case_io.py                  候选读取与批次来源定位
    spec_audit.py               Spec 闭环审查门禁

测试与校验
  run_tests.ps1                 20 项一键自测
  road_a_backtest.py            五大真实数据集回测（72 条断言）
  baseline_b_road.py            B 路回归基线（--diff 必须差异 0）
  doc_consistency.py            文档里的行数/项数是否等于实测（防文档漂移）
  grading.json                  分级规则与阈值依据（grading-1.4）
  mdca_schema.json              候选契约（1.0）

数据
  cases/                        4 条主算例
  benchmarks/                   3 台基准
  cases_negative/               13 条输入层负例（带 _expect 与 _expect_a 两套期望）
  cases_edge/                   5 条结论层边界
  cases_ai/                     10 个外部模型方案
  baselines/v0.2_b_road.json    B 路基线快照
  mdca_schema.json              候选契约（1.0）
  grading.json                  分级规则与阈值依据（grading-1.4）
  refs/REFERENCES.md            引用的文献与数据来源（PDF 原件不入库）

文档
  DESIGN.md               它是什么、不做什么、为什么这样设计
```

### 13.1 文档地图

仓库里只有两份说明文档，各管各的：

| 你想知道 | 读这个 |
|---|---|
| **怎么用、有哪些命令** | 本文件（README） |
| **设计取舍：它是什么、不做什么、为什么** | [DESIGN.md](DESIGN.md) |

这两份之外的过程记录（演进复盘、各阶段实验、开发日志、文献对照）不随仓库公开。

---

## 十四、踩过的坑（会复发）

```text
· GetVariable 返回 (code, value) 二元组；GetTemperatureGraphPoint 返回三元组
· .mot 是纯文本 INI（124 section），不启动软件也能解析
· Motor-CAD 脚本必须自带 Quit，否则实例变僵尸，下次连接报 RPC 失败
· 后台长任务输出不能 Select-Object -First 截断（BrokenPipe 会杀掉进程）
· Motor-CAD 当前实例是 Lab 模式，无 GUI 窗口是正常的
· Pcu 必须声明参考温度，用工况值当 20℃ 基准会放大 64 K
· domain 必须与 params 同参考温度，否则误判超域
· 要测某分支，必须保证其他分支都不触发，否则被掩盖
· case_hash 不能用文件字节算，否则同内容不同格式误报「输入被修改」
· 自洽性判据只在 A 路并入 issues；B 路并入会破坏 34 算例基线
· 单位比较要先归一化（mm²/mm2、N·m/N.m、℃/C、Ω/Ohm），否则正常写法被误拦
· 指纹匹配容差必须显式收紧（AI 组能吻合到 0.005 K，放到 0.5 K 就失去定位价值）
```
