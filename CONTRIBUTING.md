# 参与与改动

[English project guide](README.en.md)

新增或修改判据时，请写清公式来源、适用条件和预期结果，并补上可复现的回归案例。

## 环境

```bash
pip install -e .        # 可选，纯标准库，直接跑也行
python --version        # 需要 ≥ 3.9
```

## 改动前先跑一遍

```powershell
pwsh -File run_tests.ps1
python baseline_b_road.py --diff
```

## 加一条新判据的流程

1. **先有算例**：写一个能触发它的 case（放 `cases_negative/`），或者找到一条真实事故记录。判据不能凭空想，全从真实错法长出来。
2. **写判据 + 自测**：在对应模块里实现，并在 `selftest()` 里加断言。断言要能区分「判据生效」和「判据碰巧路过」。
3. **登记判据码**：如果是 BLOCK 级，必须同时加进 `grading.json` 的 `block_kinds`，否则分级会静默回落到兜底档。
4. **挂进覆盖率**：在 `mdca/inverter.py` 的 `CHECK_REQUIREMENTS` 里登记它需要哪些字段，否则「缺字段没审」的统计会漏掉它。
5. **加进回测**：`road_a_backtest.py` 里补一条断言，用独立物理恒等式或文献数字做期望值。
6. **跑全量**：`run_tests.ps1` + `baseline_b_road.py --diff`（B 路基线必须仍是「差异 0 个」）。

## 审计输出与兼容性

新接入读 `engineering_audit.status`，不以旧 `audit.overall_status` 或退出码代替工程状态。改了必审范围、单位拒收或停审逻辑，要分别覆盖 `BLOCK`、`INCOMPLETE` 和可完整执行的对照案例。改报告字段时，同时核对 `locate`、`explain`、`query-bundle` 和离线查看器。测试可参考 `test_audit_p0.py`、`test_locate.py` 和 `test_query_bundle.py`。

## 改动分级规则

`grading.json` 是配置驱动的。改阈值或加减规则必须：

- 升 `version`
- 在 `changelog` 里写清**为什么**改（不是改了什么，是改的动机）
- 证明旧结论没有静默变化（重跑 baseline）

## 代码风格

- 纯标准库，不引入第三方依赖。这是刻意的：审计工具本身不该有装不上的风险。
- 中文注释与文档字符串，术语保留英文原文。
- 判据的函数名用「判据码」的形式（如 `C1a_flux_linkage`），方便日志与报告对应。

## 报告问题

请附最小可复现输入、运行命令、预期结果和实际结果。涉及判据时，注明公式依据、工况、单位，以及对应的状态或原因码。
