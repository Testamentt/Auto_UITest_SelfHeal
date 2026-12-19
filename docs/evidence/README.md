<!-- 本项目统一使用 UTF-8（无 BOM）编码。 -->
# 度量证据（docs/evidence）

> **定位**：把 `reports/`（已 gitignore，公开仓库点不开）里的**关键结论**归档成仓库内证据。
> **口径**：数字统一以 [../architecture.md](../architecture.md#可复现度量与口径唯一事实源) 的度量表为准；
> 每份文件都写明测量条件、日期与复现命令——本机单次 / 构造基线，**不是生产指标**。
> **最后更新**：2026-12-19

| 文件 | 内容 | 复现命令 |
| --- | --- | --- |
| [ab-construction.md](ab-construction.md) | 构造场景 A/B（10 场景，单轮 + 2 轮稳定性） | `python scripts/ab_compare.py [--rounds 2]` |
| [ab-booking.md](ab-booking.md) | 真实票多星页面改版 A/B（4 场景，单轮 + 2 轮） | `python scripts/ab_compare.py --scenario-file tests/e2e/test_ab_booking_scenarios.py [--rounds 2]` |
| [probe-benchmark.md](probe-benchmark.md) | 自愈触发延迟基准（探测开 / 关，单条 + 全量） | `python scripts/benchmark_probe.py [--full]` |
| [resilience-demo.md](resilience-demo.md) | 模型端点韧性演示（退避重试 + 熔断） | `python scripts/resilience_demo.py` |
| [heal-brief-sample.md](heal-brief-sample.md) | 修复简报样例（11 字段人审视图） | `python scripts/heal_brief.py` |
| [offline-baseline-v1-ngram.md](offline-baseline-v1-ngram.md) | 离线结构化快照基线（`v1-ngram-512-sem2`，4 页 / 30 样本） | `python scripts/offline_eval.py --archive docs/evidence/offline-baseline-v1-ngram.md` |
| [offline-baseline-v2-fastembed.md](offline-baseline-v2-fastembed.md) | 离线结构化快照基线（`v2-fastembed-bge-small-zh-v1.5-sem2`，含 L2.5 与真模型余弦实证） | `python scripts/offline_eval.py --embedding fastembed --out-dir reports/baseline-v2-fastembed --archive docs/evidence/offline-baseline-v2-fastembed.md` |

> 说明：`docs/evidence/*.png` 是首屏用图（票多星管理端 / 商城）；本目录只放**脱敏**后的结论与
> 小体积产物，不归档 trace zip 与含业务数据的原始日志（隐私边界见 architecture「预期与风险」）。
>
> **归档纪律**：样例与基准是**脚本产物**，请用脚本重新生成后覆盖，不要手工回填数字——手填的那份
> 与脚本默认值漂移过（复跑命令少了 `and not ab`、简报字段数写成 10）。
> 单条 / 全量两种耗时口径不可换算，`ab` 场景不得混进 `--full` 基准。
