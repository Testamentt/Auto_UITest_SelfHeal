<!-- 本项目统一使用 UTF-8（无 BOM）编码。 -->
# 离线结构化快照基线报告（v1-ngram-512-sem2）

> **生成日期**：2026-12-19 · **向量版本**：`v1-ngram-512-sem2` · **L2 阈值**：`0.6`
> **数据源**：`tests/fixtures/eval/snapshots/*.json` + `tests/fixtures/eval/cases.jsonl`（无网、无浏览器可复现）
> **复现命令**：`python scripts/offline_eval.py --archive docs/evidence/offline-baseline-v1-ngram.md`

## 核心指标汇总

| 策略 | 适用口径桶 | 召回 / 通过率 | 误愈率 / 误采纳率 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `L1` | `l1_exact` | 正例 4/4（100.0%）；路径漂移 miss 2/2（100.0%） | 0/6（0.0%） | `repair_key` 同路径命中 + 容器包裹失效验证 |
| `L2` | `l2_standard` + `cold_zero_shot` | 标准 10/10（100.0%）；必败自检 6/6（100.0%） | 0/10（0.0%） | 与在线 `FixGenerator` 同源执行唯一性（`match_count == 1`）过滤 |
| `L2.5` | — | **N/A (stage 3)** | **N/A (stage 3)** | 阶段 3 启用 `fastembed` 后产出实测列 |
| `L3-local` | `l3_drift` | 纯向量 Top-1 3/6（50.0%）；叠加护栏自动采纳 3/6（50.0%） | 负样本误采纳 0/2（0.0%） | 前置硬断言 L1 miss 与同桶违规数：0 |
| `L4` | — | **N/A (offline)** | **N/A (offline)** | 视觉策略依赖渲染截图，由在线 E2E + 录放缓存评估 |

- 样本总数：30；因唯一性门禁丢弃的无效变异数：0。

## 离线快照适用范围与在线/离线相关性锚点

- **适用范围**：本离线集直接保存浏览器运行 `_NATIVE_ATTRS_JS` 产出的结构化 `Element` 列表 JSON，完整覆盖 DOM 属性、W3C `accessible_name`、文本、L1/L3 指纹与向量打分；**不覆盖** CSS 可见性遮挡、动画时序、实时布局坐标与 VLM 像素渲染。
- **在线/离线相关性锚点**：由 `tests/e2e/test_stage2_eval_anchor_e2e.py` 拿仓库已归档 `tests/fixtures/eval/snapshots/*.json` 与实时 Chromium 同场景逐条比对 `HeuristicStrategy` 得分，断言 `max_abs_diff <= 1e-6` 且预测选择器 100% 一致。
- **声明**：离线/录放基线仅衡量受控样本上的策略行为可复现性，不代表生产 SLA 或人工真值标签（`human_label`）。
