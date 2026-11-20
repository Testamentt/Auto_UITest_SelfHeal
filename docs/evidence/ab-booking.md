<!-- 本项目统一使用 UTF-8（无 BOM）编码。 -->
# A/B 证据：真实被测系统（票多星票务平台）

> **数据源**：`tests/e2e/test_ab_booking_scenarios.py`（真实 React 页面运行时改 `data-testid` / 结构，同真实前端升级形态）
> **前置**：票多星前端 `:3001` + 后端 `:8088/api` 已启动（未启动时用例 skip）
> **测量日期**：2026-11-17 · 本机单次 · **不是生产指标**
> **复现**：`python scripts/ab_compare.py --scenario-file tests/e2e/test_ab_booking_scenarios.py [--rounds 2]`

## 单轮：关闭 0/4 vs 开启 4/4

| 场景 | 无自愈 | 开启自愈 | 结论 |
| --- | --- | --- | --- |
| b1_admin_login_button（管理端登录按钮 testid 改版） | xfail | passed | 自愈修复 ✓ |
| b2_shop_login_button（商城登录按钮 testid 改版 + 容器 testid 移除） | xfail | passed | 自愈修复 ✓ |
| b3_shop_search_button_testid（商城搜索按钮 testid 改版） | xfail | passed | 自愈修复 ✓ |
| b4_shop_search_button_wrapped（搜索按钮多包一层，`form >` 直接子代失效） | xfail | passed | 自愈修复 ✓ |

| 指标 | 关闭自愈 | 开启自愈 |
| --- | --- | --- |
| 用例通过 | 0/4 | 4/4 |
| 需人工修复的失效 | **4** | **0** |
| 自愈成本 | — | LLM 0 次 / VLM 0 次 / ¥0 |
| 策略分布 | — | heuristic 4 |
| 误愈率（flaky/success） | — | 0/4（0.0%） |

## 2 轮稳定性

| 指标 | 值 |
| --- | --- |
| 轮次 | 2 |
| 通过率（轮次口径） | **8/8** |
| 不稳定场景 | **0** |
| 策略分布 | heuristic 8 |
| 误愈率（flaky/success） | 0/8（0.0%） |

## 覆盖边界（诚实说明）

- 真实页只保留**文本锚点**场景：登录 / 搜索按钮的 testid 改版与结构多包一层。
- **锚点审计后剔除**：输入框改 testid / placeholder、登录按钮结构多包一层——前者没有可见文本或
  可访问名，启发式只剩弱词元；后者会与表单容器同分（自愈落到表单而非按钮）。加入就必须依赖模型，
  会破坏「零模型、可复现」前提，故改由构造场景（s7 / s10）覆盖同类失效形态。
- 真实场景集扩到 10~20 个需要更多可观测锚点（结算流程 / 列表页 / 弹层），是下一步第一优先级。
