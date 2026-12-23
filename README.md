# MDCA · 电机设计数据审计

[English](README.en.md) · [离线界面](docs/MDCA-graphite-review.html) · [预审模板](docs/预审模板.csv) · [MIT 许可证](LICENSE)

MDCA 帮助电机工程师在设计评审前核对参数、损耗和温度。它读取已有设计表或计算结果，独立复算能核对的量，列出矛盾、缺失依据和建议优先检查的原始记录。

![MDCA 离线审计界面显示 AI01 的电机剖面、绕组与转子温差及铜耗核对线索](docs/mdca-ai01.png)

**绕组温度比复算值低了 44 K，先查哪里？** 仓库里的 [AI01](cases_ai/AI01.json) 给出了这样一组数据。

| 稳态节点 | 申报温度 | 热网络复算 | 残差（申报 − 复算） |
|---|---:|---:|---:|
| 绕组 Tw | 102.660 °C | 146.752 °C | −44.092 K |
| 转子 Tr | 120.950 °C | 141.406 °C | −20.456 K |

如果定子到环境的温升漏算了铜耗贡献 `Rsa × Pcu`，绕组温度就会算出 **102.658 °C**，与申报值只差约 0.002 K。复核人可以先查这条支路的热流明细，再对照转子热阻的连接位置。温度接近只能提供线索，确认原因还需要原始记录。

## 在 Windows 上启动

安装 Python 3.9 或更高版本，完整解压后双击 `Start-MDCA.cmd`。浏览器会打开本机页面。选择一份可信的 `.mot` 文件，核对候选行、原值、单位和工况，再提交或撤销确认。点“补件清单”查看缺少的证据。启动窗口按 Ctrl+C 可停止服务。

模型导入上限 16 MiB。确认只保存在临时会话中，空闲 15 分钟后失效。若切换模型后仍显示旧预览，先同步状态，必要时重启。直接打开 HTML 可查看示例及可信的预览 JSON，但不重新校验证据。

## 运行这个例子

使用 Python 3.9 或更高版本，运行时只需标准库。以下命令在仓库根目录运行。

```bash
python -m mdca audit cases_ai/AI01.json --scope thermal --out-dir out/ai01
python -m mdca locate out/ai01/audit.json --case AI01 --finding I1_kcl_violation
python -m mdca explain out/ai01/audit.json --case AI01 --check I1_thermal_kcl
```

预期工程状态为 **BLOCK**，两项热审均已执行。`locate` 列出候选和核对材料，`explain` 展开原值、复算依据、残差和阈值。后两条命令只读已有报告。

### 在浏览器里复核

直接打开本地 `docs/MDCA-graphite-review.html` 即可体验内置示例。要查看刚才的 AI01，点击 **打开报告 JSON**，选择 `out/ai01/audit.json`。点击异常下的字段名，可跳到对应的原值、单位和来源。

要在同一文件里切换 **审计总览、快速定位、判据解释**，可在 Bash 或 PowerShell 7.4+ 中导出聚合报告，再打开 `bundle.json`。

```bash
python -m mdca query-bundle out/ai01/audit.json > out/ai01/bundle.json
```

页面在本机读取文件，单个文件上限 16 MiB。剖面上的红色表示关联拦截，橙色表示有待核实的线索，蓝灰表示未标注。颜色不代表已确认的故障部位。

## 如何读结论

`--scope thermal` 指定两项必审检查，分别是 I1 稳态热平衡和 I2 隐含热阻。其他判据按已有数据执行。先看工程状态，再看哪些判据和测点完成了核对。

| 工程状态 | 含义 | 下一步 |
|---|---|---|
| **PASS** | 本次必审项完整执行，未发现阻断问题 | 确认审计范围覆盖了本次评审需求 |
| **BLOCK** | 已发现明确异常，即使还有未审项也优先拦截 | 定位异常，核对原始依据，再重跑 |
| **INCOMPLETE** | 必审范围未指定，或仍有必审项、测点或依据待核实 | 查看停审原因，补齐资料 |

例如，铜耗字段要求 W，申报为 `10 kW` 时，报告保留原值并拒收该字段，依赖它的热审停止计算。若热反馈失稳，I1 可以完成失稳判断，但无法比较稳态温差，因此显示为部分执行。

程序接入时读取 `engineering_audit.status`。旧字段 `audit.overall_status` 仅供兼容。命令退出码 0 表示命令执行成功。统计完整执行的必审项时，读取 `engineering_audit.coverage.required_fully_executed` 清单，`required_executed` 包含部分执行。

## 审自己的设计表

复制 [CSV 模板](docs/预审模板.csv)，替换示例行。每行使用一个稳定的 `case_id`，填写绕组温度上限、铜耗、铁耗和环境温度。保留原始单位，注明参考温度、工况与数据来源。多工况或热网络等嵌套数据可使用 [JSON 契约](mdca_schema.json)。

```bash
python -m mdca review docs/预审模板.csv --out-dir out/trial --md out/trial/review.md --tasks out/trial/tasks.csv
```

这条命令用于预审填表资料，未指定必审范围。即使输入没有明显矛盾，工程状态也可能是 `INCOMPLETE`。

先看 `review.md`，再按 `tasks.csv` 补件。保留第一轮报告，用相同案例 ID 和新的输出目录重跑，核对哪些异常消失、哪些检查仍缺依据。详见[预审与两轮对比](docs/预审试用.md)。

## 核对范围

- **电磁与功率**　磁链、转矩常数、反电势、电流口径、相电阻、铜耗、轴功率和效率之间的一致性。
- **热网络**　节点热平衡、隐含热阻、多工况一致性和热路简化条件。
- **证据追溯**　区分原始申报、派生量和复算结果。同源证据去重，缺少区分依据的候选并列展示。

MDCA 用于独立审查已有设计，保留原始输入。本地服务可从 `.mot` 提取候选字段并核对口径。预览不会启动求解器，也不会自动生成正式审计输入。工程师依据审计、仿真和实测证据决定下一步。

[公式与适用条件](docs/公式依据.md) · [候选排序与解释](docs/P1-快速定位.md) · [设计说明](DESIGN.md) · [贡献指南](CONTRIBUTING.md)
