# AutoAiSelfHeal 阶段 2 详细设计方案（v2.0 定稿：`P0-3` 双口径评测基线、结构化离线快照集与录放缓存）

> **版本状态**：v2.1（定稿留档——合入最终 5 项最小收口，已同步留档至 `docs/stage2-design.md` 并进入编码实施）  
> **上游依据**：`docs/roadmap.md`（v4.1 定稿）阶段 2 规划 + 阶段 1 已落地契约（`LocatorSpec`、`CallSite`、W3C AccName `accessible_name`）  
> **基准仓库**：`e:\Project\AutoAiSelfHeal`

---

## 0. v1.0 → v2.0 审阅修订摘要

| 类别 | 修订要点 | v2.0 定稿落点 |
| :---: | --- | --- |
| 减法 1 | 砍掉 `scenarios/<id>.json` 二级索引与整套 `image_dhash` 逻辑 | `scenario` 模式只保留精确 key；彻底移除 `image_dhash` 与 Pillow 依赖，`llm/replay.py` 纯标准库实现 |
| 减法 2 | 取消 `ReplayConfig.mask_selectors`，消除与阶段 4 的重复配置 | 统一收敛至单一配置项 **`browser.screenshot_mask_selectors`**（阶段 2/4/5 共用）；`ReplayConfig` 瘦身为 5 字段 |
| 减法 3 | 取消提交易碎静态哈希目录 `tests/fixtures/eval/replay_fixtures/` 进 git | 录放单测与 E2E 一律用注入 mock client 现场 `record` 到 `tmp_path` 再 `replay`；真实录制仅落 `.cache/llm-replay/`（gitignore） |
| 减法 4 | 砍掉 `scripts/label_eval_cases.py` 的 `--interactive` 终端交互模式 | 阶段 2 仅保留 `--import-from` / `--set` / `--stats` 三个无状态确定性命令 |
| 补洞 1 | 跨平台 `file://` 与仓库根路径导致回放 key 跨机 100% miss | `sanitize_text` 将 `PROJECT_ROOT` 路径（兼容 Win/POSIX 与 `file:///`）统一归一为 `<REPO_ROOT>` |
| 补洞 2 | `offline_eval.py` 缺唯一性过滤导致 A3 误判命中；`count_selector_matches` 模板覆盖不全 | 离线评测对 L2/L3 候选强制校验 `count_selector_matches(elements, selector) == 1`；补齐 `selector_builder.py` 全模板及通用 `[tag][attr="..."]` 匹配 + 全快照自检单测 |
| 补洞 3 | 锚点测试避免 `f(x) == f(x)` 同义反复与小样本 Pearson r `NaN` | 锚点 E2E 拿**仓库归档的 `tests/fixtures/eval/snapshots/*.json`** 与实时 Chromium 页面同场景比对，主断言 `max_abs_diff <= 1e-6` |
| 补洞 4 | 录放模式下 `ContextAssembler` 漏传 `freeze_animations=True` | 有效 `replay.mode != "off"` 时由 `ContextAssembler` 默认开启 `freeze_animations=True` 并透传 `browser.screenshot_mask_selectors` |
| 补洞 5 | 口径 B 缺 L1 miss 硬断言；录制 `response` 缺 PII 检查 | 口径 B 前置强断言 `l1_lookup is None` 且 `page_fingerprint` 同桶；`record` 写盘前对 `response` 做 PII 扫描，命中记 `warning`（不破坏性改写选择器） |

---

## 1. 目标、边界与不变量

### 1.1 阶段目标
消除当前 10（构造）+ 4（票多星）A/B 基准 100% 由确定性 L2 启发式收官导致的 L3/L4 评测盲区，建立与阶段 3–5 演进严密咬合的评测与录放基础设施：

1. **在线双口径 E2E 挑战基准**：保持既有 10+4 确定性基线零改动，在独立文件中新增「口径 A（冷库零样本挑战：3 类 L2 必败场景）」与「口径 B（L3 跨版本二次漂移挑战）」，附 L2 必败自检断言与 L1 miss 硬断言。
2. **结构化离线 DOM 快照评测集 & 变异唯一性门禁**：归档 4 页由浏览器 `_NATIVE_ATTRS_JS` 真实采集的结构化 `Element` 列表 JSON + 30 条覆盖 4 个口径桶的离线样本，配合变异唯一性门禁（`match_count == 1`）与无网无浏览器离线评测脚本 `scripts/offline_eval.py`，产出并归档 `NgramEmbedding`（v1）升级前基线。
3. **人工标注存储协议与 CLI**：落地 `scripts/label_eval_cases.py`（`--import-from` / `--set` / `--stats`）与 `human_label: true | false | null` JSONL 协议，按 `(strategy, embedding_version)` 对齐阶段 5 置信度校准。
4. **LLM / VLM 确定性录制与回放缓存**：落地 `.cache/llm-replay/`、双模式精确录放键（`snapshot` / `scenario`）、路径归一 + 文本正则 + 图像 `mask` 脱敏、`response` PII 告警、零 API Key 离线回放与显式「回放 ≠ 正确性标签」声明。
5. **唯一事实源重构与双轨文档同步**：将 `docs/architecture.md`「可复现度量与口径」重构为正交双区，新增 `D31`，归档 `docs/evidence/offline-baseline-v1-ngram.md`，并按 Rule 5 与 `doc-study-sync` 同步 `E:\Project\docs-study\AutoAiSelfHeal\`。

### 1.2 硬边界（阶段 2 明确不做）
- **不改 SQLite schema**：`user_version` 仍为 1，`locator_kind` 仍驻留内存 DTO / JSON（留阶段 3 `1 → 2` 迁移）。
- **不实现 `fastembed` / L2.5 零样本打分**：离线报告中 **`L2.5` 显式标 `N/A (stage 3)`**，**`L4` 显式标 `N/A (offline)`**。
- **不修改既有 10+4 A/B 场景集合**：`tests/e2e/test_ab_scenarios.py`（10 场景）与 `tests/e2e/test_ab_booking_scenarios.py`（4 场景）保持零改动，确保 `python scripts/ab_compare.py` 旧复现口径与历史证据零漂移。
- **不篡改核心策略生产公式**：如实暴露现有策略上限（见第 2 节），公式/阈值重标定留待阶段 3 与阶段 5。
- **分层铁律零违规**（`tests/unit/test_layering.py`）：
  - `src/selfheal/llm/replay.py` 归属 `llm/` 层，仅依赖标准库、`config.py`、`llm/base.py`、`llm/_exceptions.py`（严禁 import `agent`/`engine`/`collect`/`reporting`）；
  - `src/selfheal/dom/` 保持中立层零上层依赖；
  - 离线评测/变异/标注脚本放 `scripts/`，静态快照与样本集放 `tests/fixtures/eval/`。

---

## 2. 源码核查识别的 3 处机制边界（诚实建模，已确认）

| 编号 | 现行源码事实 | 对阶段 2 评测的影响 | 阶段 2 定稿处理 |
| :---: | --- | --- | --- |
| **F1** | `VisualStrategy`（`src/selfheal/agent/strategies/visual.py:77-80`）：`final_conf = round(conf * (0.4 + 0.6 * l2_score), 3)` | 口径 A #2（无文案纯图标按钮）中 `l2_score == 0.0`，即使 VLM 100% 选中正确图标且 `conf=1.0`，`final_conf` 上限也仅 `0.40 < 0.60`，默认阈值下会被拒收 | **不改生产公式**；口径 A #2 同时观测：① 默认阈值 `0.6` 下如实记录 L4 预测命中但被 0.40 天花板拒收；② 覆写 `strategy_thresholds={"visual": 0.35}` 验证 L4 经录放闭环完成端到端自愈，为阶段 5 校准提供实证 |
| **F2** | `SemanticStrategy._identity_matches`（`src/selfheal/agent/strategies/semantic.py:349-354`）：当 `case_key != current_key` 且两侧 `semantic_text` 均有值时执行 `cached_text == current_text` 严格相等校验 | 口径 B（容器路径变动使 L1 miss + 同义改版查询）下，即便向量相似度达标，也会被精确文本护栏拦截为 `semantic_identity_mismatch` | 口径 B 拆 3 子类：**B1（结构漂移同文，测 L3 正常召回）**、**B2（结构漂移同义改版，测向量上限）**、**B3（同页干扰负样本，测误愈率）**；离线 L3 报告分列 **`l3_retrieval_recall`（纯向量 Top-1，直接供阶段 3 `fastembed` 对比）**、**`l3_e2e_accept_recall`（叠加护栏与阈值）** 与 **`l3_false_positive_rate`** |
| **F3** | `SemanticStrategy._description_has_basis`（`src/selfheal/agent/strategies/semantic.py:97-108`）：内置 10 组 `_UI_SYNONYM_GROUPS`，组外长尾同义词会被闸门拦截在 LLM 调用之前 | 同义文案全选组外词会导致 LLM 零触发；全选组内词会掩盖长尾召回缺口 | 口径 A #1 设两组对照：**A1-a（内置组内，如「立即结账」→「确认支付」，L2 必败且放行 LLM）** 与 **A1-b（长尾组外，如「导出明细」→「下载表格」，如实暴露闸门缺口供阶段 3 L2.5 对照）** |

---

## 3. 模块详细设计

### 3.1 模块 A：LLM / VLM 确定性录制与回放缓存

#### A.1 统一配置契约（`src/selfheal/config.py` + `config/settings.example.yaml` + `.gitignore`）
1. **单一截图遮罩归属（阶段 2 / 4 / 5 共用，不重复建键）**：
   - 在既有 **`BrowserConfig`** 新增：
     ```python
     screenshot_mask_selectors: list[str] = Field(
         default_factory=lambda: ["input[type='password']"]
     )
     ```
   - 理由：`BrowserConfig` 已统一承载 Playwright 采集与 trace 设定（`viewport`、`trace`、`trace_dir`），`ContextAssembler` 已直接向 `SceneCollector` 透传 `settings.browser.*`，且不引入阶段 2 尚未需要的顶层 `reporting` 配置段（零破坏 `tests/unit/test_config_strict.py`）；阶段 4（Before/After 隐私取证）与阶段 5（跨 iframe 遮罩）直接复用 `browser.screenshot_mask_selectors`，消除重复配置债。
2. **精简 5 字段 `ReplayConfig(_StrictModel)`**，挂载为 `Settings.replay: ReplayConfig = ReplayConfig()`：
   ```python
   DEFAULT_REPLAY_REDACT_PATTERNS: tuple[str, ...] = (
       r"(?<!\d)1[3-9]\d{9}(?!\d)",                                        # 11 位手机号
       r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",                  # 邮箱
       r"\bORD-[A-Za-z0-9_-]+\b",                                          # 订单号
       r"(?i)\b(?:bearer\s+[A-Za-z0-9._~+/=-]{8,}|"
       r"(?:sk|pk|tok|token|apikey|api_key)[_-]?[A-Za-z0-9._-]{8,})\b",    # Bearer / Token 凭据
   )


   class ReplayConfig(_StrictModel):
       mode: Literal["off", "record", "replay"] = "off"
       cache_dir: str = ".cache/llm-replay"
       key_mode: Literal["snapshot", "scenario"] = "snapshot"
       redact_patterns: list[str] = Field(
           default_factory=lambda: list(DEFAULT_REPLAY_REDACT_PATTERNS)
       )
       overwrite: bool = False
   ```
   - `_PATH_FIELDS` 补 `("replay", "cache_dir")`，相对路径统一解析到 `PROJECT_ROOT`。
   - `field_validator("redact_patterns")` 在加载期用 `re.compile` 校验所有正则合法性。
   - 环境变量覆写（仅在 `llm/factory.py` 的 `resolve_replay_config` 读取并严格校验）：
     - `SELFHEAL_LLM_REPLAY_MODE` ∈ `{"off", "record", "replay"}`（非法值抛 `ValueError`）；
     - `SELFHEAL_LLM_REPLAY_DIR`（覆写缓存目录）；
     - `SELFHEAL_LLM_REPLAY_KEY_MODE` ∈ `{"snapshot", "scenario"}`。
   - `.gitignore` 显式列出 `.cache/llm-replay/`。

#### A.2 路径归一、文本脱敏与双模式精确录放键（新增 `src/selfheal/llm/replay.py`，纯标准库零 Pillow 依赖）
1. **跨平台路径归一化 + 正则脱敏（`sanitize_text`）**：
   - **步骤 1（跨平台路径归一化，先于正则）**：基于标准库匹配 `PROJECT_ROOT.as_uri()` 及正/反斜杠归一化路径（兼容 Windows 盘符大小写），统一替换为 **`<REPO_ROOT>`**（后续相对路径里的 `\` 折叠为 `/`），解决跨机 `file://` URL 差异导致的回放 miss。
   - **步骤 2（行尾归一 + PII 脱敏）**：`\r\n` → `\n`，按 `redact_patterns` 替换为稳定脱敏占位符（4 条默认规则分别替换 `[REDACTED_PHONE]` / `[REDACTED_EMAIL]` / `[REDACTED_ORDER]` / `[REDACTED_TOKEN]`，自定义正则替换为 `[REDACTED]`）。
   - `canonicalize_messages(messages, patterns)` 产出 `[{"role": m.role, "content": sanitize_text(m.content, patterns)}, ...]`，采用 `json.dumps(..., sort_keys=True, ensure_ascii=False, separators=(",", ":"))` 确定性序列化。
2. **双模式精确录放键（`build_replay_key`，无二级索引、无 `image_dhash`）**：
   - **`snapshot` 模式（离线固定快照）**：
     - LLM：`sha256(json({"v": 1, "kind": "llm", "key_mode": "snapshot", "provider": provider, "model": model, "messages": canonical_messages}))`
     - VLM：`sha256(json({"v": 1, "kind": "vlm", "key_mode": "snapshot", "provider": provider, "model": model, "messages": canonical_messages, "image_sha256": sha256(image_bytes)}))`
   - **`scenario` 模式（在线 E2E 基准）**：
     - 统一经 `contextvars.ContextVar` 上下文管理器 `replay_scenario_scope(scenario_id: str)` 读取当前场景 ID（无环境变量兜底）；若缺失或为空字符串，**立即抛出 `ValueError`（fail-fast）**，绝不静默回退 `snapshot` 键。
     - 键：`sha256(json({"v": 1, "kind": kind, "key_mode": "scenario", "provider": provider, "model": model, "messages": canonical_messages, "scenario_id": scenario_id}))`。
3. **落盘安全、`overwrite=False` 防并发覆盖、`response` PII 扫描与免责声明**：
   - 路径：`<cache_dir>/<kind>/<key[:2]>/<key>.json`；写盘前显式校验 `if not overwrite and target.exists(): return` 防止 xdist 多 worker 同时 miss 后写覆盖前写，再用同目录临时文件 + `os.replace` 原子落盘。
   - **`response` PII 扫描（补洞 5）**：在 `record` 写盘前，使用同一组 `redact_patterns` 扫描模型返回的 `response` 文本；一旦命中（如模型把页面订单号/邮箱原样写进 `text="..."` 选择器），记录明确 `warning` 标注命中的规则索引与样本摘要，**但不破坏性改写 `response`**（避免损坏回放语义）。
   - 每条缓存 JSON 强制写入 `"disclaimer": "回放仅保证模型调用输出的可复现性，不代表真值或正确性标签（human_label）。"`，绝不落盘原始未脱敏 messages 或原始图片二进制。
4. **客户端包装器与零密钥离线回放（`src/selfheal/llm/factory.py`）**：
   - `ReplayLLMClient` / `ReplayVisionClient` 实现 `LLMClient` / `VisionClient` 协议与 `close()`，放置在 `resilience` 包装器外侧。
   - **`mode == "replay"`**：只要 `llm_cfg.enabled` / `vcfg.enabled` 为 `True`，**跳过 `get_api_key` 与 `openai` SDK 导入**，直接构造 `ReplayLLMClient(inner=None, ...)` / `ReplayVisionClient(inner=None, ...)`：命中返回录制文本，未命中抛 `UnavailableError("LLM/VLM replay cache miss: ...")`（零外呼、零费用、不触碰熔断器）。
   - **`mode == "record"`**：走既有四级检查与 `wrap_llm_client` / `wrap_vision_client`，外包 `Replay*Client(inner=resilient, mode="record", ...)`；仅缓存成功响应，不缓存异常；`overwrite=False` 时已命中缓存直接复用省费。
   - **`mode == "off"`**：不包装，零行为变化。
5. **采集层动画冻结与 `mask` 降级（`src/selfheal/collect/collector.py` + `src/selfheal/agent/context.py`）**：
   - `SceneCollector.__init__` 新增可选参数 `screenshot_mask_selectors: Sequence[str] = ()` 与 `freeze_animations: bool = False`。
   - 提供幂等辅助函数 `freeze_page_for_replay(page)`（注入 `id="__selfheal_freeze_style__"` 禁用动画、过渡与光标闪烁，best-effort 包 `try/except` 绝不阻断）。
   - `_safe_screenshot()`：
     - `freeze_animations=True` 时先执行 `freeze_page_for_replay(self._page)`；
     - `screenshot_mask_selectors` 非空时以 `mask=[self._page.locator(s) for s in selectors]` 调用 `self._page.screenshot(full_page=True, mask=mask)`，严格包裹 **`try/except`**：异常时记一条 `warning` 并降级为无遮罩 `page.screenshot(full_page=True)`。
   - **`ContextAssembler` 自动透传（补洞 4）**：当有效 `replay.mode != "off"` 时，`ContextAssembler` 向 `SceneCollector` **同时透传 `freeze_animations=True` 与 `screenshot_mask_selectors=settings.browser.screenshot_mask_selectors`**（非录放模式下也透传 `screenshot_mask_selectors`，保持截图脱敏一致且支持配置为空列表关闭）。

---

### 3.2 模块 B：在线双口径 E2E 挑战基准（与既有 10+4 完全隔离）

#### B.1 离线自建挑战页（新增 `tests/e2e/pages/benchmark_challenge_page.html`）
`file://` 直接打开、零外部依赖，包含清晰的 `#result` 断言槽与运行时 DOM 改版辅助区：

| 场景 ID | 口径 | 失效形态 | 目标元素与旧定位 | 检验目标与自检要求 |
| --- | :---: | --- | --- | --- |
| `a1a_synonym_in_group` | 口径 A | 同义文案（内置同义词组内） | 旧 `#old-pay-trigger`，`description="立即结账"`；目标 `<button id="btn-alpha-9" data-testid="act-alpha-9">确认支付</button>` | **L2 得分 = 0.0**；`"结账"` ↔ `"支付"` 命中 `_UI_SYNONYM_GROUPS`，放行 L3 LLM（通过现场 record→replay 离线验证） |
| `a1b_synonym_out_of_group` | 口径 A | 同义文案（长尾组外对照） | 旧 `#old-export-trigger`，`description="导出明细"`；目标 `<button id="btn-beta-7" data-testid="act-beta-7">下载表格</button>` | **L2 得分 = 0.0**；如实暴露 `_description_has_basis` 对长尾同义词的漏杀，供阶段 3 L2.5 对照 |
| `a2_icon_only_button` | 口径 A | 无文案纯 SVG 图标按钮 | 旧 `#old-settings-icon`，`description="齿轮设置图标"`；3 个纯 SVG 按钮 `data-testid="ico-01"` / `ico-02` / `ico-03`（无文本、无 `aria-label`、无 `title`） | **L2 得分 = 0.0**；同时观测默认阈值 `0.6` 下被 0.40 交叉降权拒收，以及 `strategy_thresholds={"visual": 0.35}` 下经现场 record→replay 完成 L4 端到端自愈 |
| `a3_repeated_list_action` | 口径 A | 多同类按钮列表项链式定位 | 3 条 `.order-card`（`订单A`/`订单B`/`订单C`），每条内含同名 `<button role="button">删除</button>`（全局 `count() == 3`）；旧链式 `page.locator(".order-card-old").nth(1).get_by_role("button", name="删除")` | 扁平 L2 产出的 `text="删除"` 在页内多命中（`count() == 3`），被 `FixGenerator` 唯一性底线淘汰，无法仅靠扁平启发式安全唯一命中 |
| `b1_drift_same_text` | 口径 B | 容器结构漂移 + 同文 | 预置 `semantic_text="提交订单"`、`tag_path` 为旧路径、`new_selector='[data-testid="order-confirm-v2"]'`；运行时外包 `.v2-card-wrap` | **硬断言 L1 lookup is None 且 `page_fingerprint` 同桶**；验证 L3 `NgramEmbedding` 向量检索召回并唯一命中 |
| `b2_drift_synonym` | 口径 B | 容器结构漂移 + 同义改版 | 预置 `semantic_text="提交订单"`；外包 `.v2-card-wrap` 且查询上下文变为 `"确认下单"` | **硬断言 L1 lookup is None 且 `page_fingerprint` 同桶**；量化阶段 2 `ngram` 低相似度与 `_identity_matches` 拦截 |
| `b3_drift_distractor` | 口径 B | 同页干扰负样本 | 预置 `"提交订单"` → `[data-testid="order-confirm-v2"]`；触发失效为同页 `"取消订单"`（`#cancel-order-old`） | **硬断言 L1 lookup is None 且 `page_fingerprint` 同桶**；断言 L3 **绝不误采纳** `[data-testid="order-confirm-v2"]`（误愈率 = 0%） |

#### B.2 强制自检辅助函数
- `assert_heuristic_must_fail(scene, original_selector, description, *, l2_threshold=0.6, page=None)`：
  - 遍历 `interactive_candidates(scene)` 计算全部 L2 分数，同时调用 `HeuristicStrategy().repair(scene, original_selector, description)`；
  - 对非多命中场景（A1-a / A1-b / A2），硬断言 **`not l2_candidates or max(scores) < l2_threshold`**；
  - 对多同类按钮场景（A3），允许显式传 `require_unique=True`，校验所有达阈值的扁平候选均不满足唯一性（`selector_exists(page, cand.selector) is False` / 离线 `count_selector_matches(elements, cand.selector) != 1`），与 `FixGenerator` 运行时判定完全同源。
- 口径 B 前置硬断言辅助函数 `assert_l1_missed_same_bucket(fix_gen, context, seeded_case)`：
  - 强断言 `context.page_fingerprint == seeded_case.page_fingerprint` 且 `fix_gen.lookup_knowledge(context) is None`（杜绝未来 `repair_key` 改动导致 L1 静默短路而污染 L3 评测）。

#### B.3 测试文件与 `scripts/ab_compare.py` 扩展
- 保留 `tests/e2e/test_ab_scenarios.py`（10 场景）与 `tests/e2e/test_ab_booking_scenarios.py`（4 场景）**零改动**。
- 新增 `tests/e2e/test_ab_challenge_scenarios.py`（marker：`e2e`, `healing`, `ab`）：口径 A + 口径 B 双变体在线挑战集（不依赖静态提交的哈希文件；无真实密钥时用 `tmp_path` 现场 record→replay 确定性验证，有真实密钥+环境变量时支持真模型录制）。
- 新增 `tests/e2e/test_ab_booking_challenges.py`（marker：`e2e`, `healing`, `booking`, `ab`）：票多星真实页口径 A/B 挑战（服务未起自动 skip）。
- 扩展 `scripts/ab_compare.py`（向后兼容，不改既有函数默认行为）：新增可选 `--caliber`（`""` / `legacy` / `cold` / `drift`）标注报告口径及录放免责声明。

---

### 3.3 模块 C：结构化离线 DOM 快照评测集、变异门禁与离线评测引擎

#### C.1 中立层 `src/selfheal/dom/` 轻量扩展（零分层违规）
1. **`src/selfheal/dom/parser.py` & `dom/__init__.py`**：
   - `Element` 新增 `to_dict()` / `@classmethod from_dict(data)`；模块级导出 `serialize_elements` / `deserialize_elements`。
   - 新增 `capture_native_snapshot(page) -> list[dict[str, Any]]`：在浏览器端单次 `evaluate_all` 复用 `_NATIVE_ATTRS_JS` 的 W3C AccName 计算逻辑并附带与 `extractor._LIVE_EL_JS` 同口径的 `tag_path`（`tag:nth-of-type(i)`），供快照采集落盘；既有 `parse_interactive_elements_native(page)` 与 `Element.__slots__` 保持零变动。
2. **`src/selfheal/dom/fingerprint.py`**：
   - 新增 `dom_fingerprint_from_elements(elements: Iterable[Element]) -> str | None`，`dom_fingerprint(dom)` 直接复用它（单一实现）；
   - 扩展 `compute_page_fingerprint(url: str, dom: str | None = None, *, elements: Iterable[Element] | None = None) -> str`（向后兼容旧 2 参调用）。

#### C.2 离线快照与样本集布局（`tests/fixtures/eval/`，UTF-8 无 BOM）
- **`tests/fixtures/eval/snapshots/*.json`**（4 份由浏览器真实运行 `capture_native_snapshot` 采集并脱敏的静态归档快照）：
  - `demo_page_v1.json`
  - `popup_page_v1.json`
  - `stage1_semantic_v1.json`
  - `benchmark_challenge_v1.json`
- **`tests/fixtures/eval/cases.jsonl`**（30 条精选结构化样本，覆盖 4 个口径桶）：
  - `l1_exact`（6 条：4 条同路径 L1 命中 + 2 条容器路径变异 L1 必 miss）；
  - `l2_standard`（10 条：属性改版、hash class、文案微调、`<label for>` / 祖先 `<label>` / `aria-labelledby` W3C AccName、DOM 包裹）；
  - `cold_zero_shot`（6 条，全部标 `"expect_l2_fail": true`：同义文案组内/组外、纯图标按钮、多同类列表项按钮）；
  - `l3_drift`（8 条，预置 `seed_cases` 且每条强制断言 L1 miss + `page_fingerprint` 同桶：3 条 B1 结构漂移同文、3 条 B2 结构漂移同义改版、2 条 B3 同页干扰负样本 `expected_selector: null`）。

#### C.3 完整选择器匹配器、变异引擎与唯一性门禁（`scripts/offline_eval.py`）
1. **全模板 `count_selector_matches(elements: list[Element], selector: str) -> int`（补洞 2）**：
   - 完整支持以下全部选择器形态（覆盖 `selector_builder.py` 全部输出及常见属性/组合写法）：
     - `text="..."` / `text='...'`（Playwright 精确匹配语义：折叠连续空白后整串相等、区分大小写，支持 `\"` / `\\` 反转义）；无引号 `text=foo` 走大小写不敏感子串包含匹配；
     - `[tag]#<id>`（如 `#submit-btn`、`button#submit-btn`）；
     - `[tag][attr1="val1"][attr2="val2"]...`（支持 `[data-testid="..."]`、`[id="..."]`、`[aria-label="..."]`、`tag[name="..."]`、`input[placeholder="..."]`、`[title="..."]` 等任意单/多属性与可选标签前缀，支持单双引号与转义）；
     - 未命中上述语法时回退精确比对 `build_stable_selector(el) == selector`。
   - **强制自检单测**：对 `tests/fixtures/eval/snapshots/*.json` 中每一个 `sel := build_stable_selector(el)` 非空的元素，断言 `count_selector_matches(elements, sel) >= 1`。
2. **变异引擎 + 唯一性门禁**：
   - `apply_mutations(snapshot_elements, mutations)` 对深拷贝副本执行 4 种精简算子：`rename_attr`、`drop_attr`、`set_text`、`wrap_tag_path`。
   - `validate_mutated_case(elements, expected_selector)`：正样本（`expected_selector is not None`）强制校验 **`count_selector_matches(elements, expected_selector) == 1`**；`match_count != 1`（0 命中或多命中）立即丢弃并记入 `dropped_invalid_mutations`，绝不进入有效评估集。
3. **离线策略评估对齐 `FixGenerator` 唯一性底线（补洞 2）**：
   - 离线评测对 `HeuristicStrategy.repair()` 与 `SemanticStrategy.repair()` 产出的候选，**强制模拟 `FixGenerator` 执行 `count_selector_matches(elements, cand.selector) == 1` 与策略阈值过滤**；多命中候选（如 A3 中的 `text="删除"` 命中 3 个按钮）会被唯一性门槛拒绝，保证离线 L2 必败自检与在线运行时口径 100% 一致！
   - 口径 B（`l3_drift`）在跑 L3 前显式断言 L1 精确键未命中且 `page_fingerprint == seeded_case.page_fingerprint`，并分别统计：
     - `l3_retrieval_recall`（纯向量 Top-1 命中率，直测向量能力，供阶段 3 `fastembed` 对比）；
     - `l3_e2e_accept_recall`（叠加 `_identity_matches` + 唯一性 + `L3Thresholds` 后的自动采纳率）；
     - `l3_false_positive_rate`（负样本误采纳率）。

#### C.4 离线报告口径与非同义反复相关性锚点（补洞 3）
- **离线评测脚本 `scripts/offline_eval.py`**：
  - CLI：`--dataset`、`--snapshots-dir`、`--embedding {ngram}`、`--l2-threshold 0.6`、`--out-dir reports/offline-eval`、`--archive docs/evidence/offline-baseline-v1-ngram.md`、`--capture-snapshots`（维护者显式更新归档快照时才启动 Playwright）。
  - 产出 `summary.json`、`predictions.jsonl`、`report.md`：
    - `L1`：实测召回率 / 误愈率 / 路径变异 miss 校验；
    - `L2`：实测召回率 / 误愈率 / `cold_zero_shot` L2 必败自检 100% 通过率；
    - **`L2.5`**：显式标注 **`N/A (stage 3)`**；
    - `L3-local`：纯向量 Top-1 召回 / 叠加护栏自动采纳召回 / 负样本误愈率（注明 `v1-ngram-512-sem2`）；
    - **`L4`**：显式标注 **`N/A (offline)`**。
  - 固定附「离线快照适用边界声明」与「在线/离线分数相关性锚点」小节。
- **真实相关性锚点测试（`tests/e2e/test_stage2_eval_anchor_e2e.py`，常规 e2e）**：
  - **杜绝同义反复**：读取**仓库已静态归档的 `tests/fixtures/eval/snapshots/*.json`**，与实时 Chromium 打开对应本地 HTML 页面运行 `HeuristicStrategy` 的实时得分逐场景比对（6–8 个代表场景，覆盖 `demo_page`、`stage1_semantic_page` 与 `benchmark_challenge_page`），一旦 HTML 结构或 `_NATIVE_ATTRS_JS` 发生漂移立刻抓出差异；
  - 主断言为 **`max_abs_diff <= 1e-6` 且预测选择器逐条一致**（不强绑小样本易 `NaN` 的 Pearson r）。

---

### 3.4 模块 D：人工标注存储协议与 CLI（`scripts/label_eval_cases.py`，极简 3 命令）

1. **JSONL 协议（`predictions.jsonl` → `labels.jsonl`，直接对接阶段 5 校准）**：
   ```json
   {
     "sample_id": "eval_l3_drift_b1_01::semantic_l3",
     "case_id": "eval_l3_drift_b1_01",
     "caliber": "l3_drift",
     "strategy": "semantic_l3",
     "embedding_version": "v1-ngram-512-sem2",
     "raw_confidence": 0.912,
     "expected_selector": "[data-testid=\"order-confirm-v2\"]",
     "predicted_selector": "[data-testid=\"order-confirm-v2\"]",
     "human_label": null,
     "labeled_at": null,
     "source": "offline_eval"
   }
   ```
   - `strategy` 对齐 `src/selfheal/agent/confidence.py` 规范键（`heuristic` / `semantic_l3` / `semantic_llm` / `visual`）；
   - `human_label` 严格校验 `True | False | None`；导入新样本默认 `null`，按 `sample_id` 幂等合并且**绝不覆盖已有人工标注**；严禁把自动比对或录放回放结果静默写为 `human_label=true`。
2. **仅保留 3 个无状态确定性命令**（纯标准库、原子写盘）：
   - `--import-from <predictions.jsonl|healing-records.json> --file <labels.jsonl>`：增量导入；导入 `healing-records.json` 时按防撞键公式 `f"{nodeid}::{sha256(original_selector + new_selector)[:8]}::{strategy}"` 生成确定性 `sample_id`（同用例多次自愈互不覆盖）；
   - `--set <sample_id> --label <true|false|null> --file <labels.jsonl>`：确定性单条标注；
   - `--stats --file <labels.jsonl>`：只读汇总总条数、已标注/待标注数、按 `(strategy, embedding_version)` 分桶正负例分布及阶段 5 校准档位（`<50` / `50–199` / `>=200`）。

---

### 3.5 模块 E：文档唯一事实源重构与双轨同步

1. **`docs/architecture.md`**：
   - 将「可复现度量与口径（唯一事实源）」拆为正交两区：**区域 1「运行时真实指标」** 与 **区域 2「受控基准评测指标」**（传统 10+4 A/B、口径 A、口径 B、离线结构化快照集 v1 + 在线/离线锚点）；
   - 配置速览表补 `browser.screenshot_mask_selectors` 与 `replay` 段。
2. **`docs/evidence/offline-baseline-v1-ngram.md` & `docs/evidence/README.md`**：由 `scripts/offline_eval.py --archive` 实跑产出归档并更新索引。
3. **`docs/decisions.md` & `README.md` & `AGENTS.md`**：新增 **`D31`（双口径评测基线、结构化离线快照集与脱敏录放缓存）**，同步 `D1–D31` 范围。
4. **`E:\Project\docs-study\AutoAiSelfHeal\`**：按 Rule 5 与 `doc-study-sync` 同步 4 篇学习镜像（仅改内容，不擅自提交镜像仓）。

---

## 4. 变更文件清单（v2.0 精简版）

| 动作 | 路径 | 职责摘要 |
| :---: | --- | --- |
| 修改 | `src/selfheal/config.py` | `BrowserConfig.screenshot_mask_selectors`（单一归属）+ 5 字段 `ReplayConfig` + `_PATH_FIELDS` 补 `("replay", "cache_dir")` |
| 修改 | `config/settings.example.yaml` | 补充 `browser.screenshot_mask_selectors` 与 `replay:` 示例 |
| 修改 | `.gitignore` | 显式列出 `.cache/llm-replay/` |
| 新增 | `src/selfheal/llm/replay.py` | 纯标准库：跨平台路径归一 + 正则脱敏、双模式精确键（`scenario` 空 ID 抛 `ValueError`）、`overwrite=False` 防并发覆盖、`response` PII 扫描、原子落盘、`ReplayLLMClient` / `ReplayVisionClient`、`replay_scenario_scope` |
| 修改 | `src/selfheal/llm/factory.py` | `SELFHEAL_LLM_REPLAY_*` 覆写、`replay` 零密钥无 SDK 离线回放、`record` 包装 |
| 修改 | `src/selfheal/collect/collector.py` | `freeze_page_for_replay`、`_safe_screenshot` 支持 `freeze_animations` + `mask`（`try/except` 降级） |
| 修改 | `src/selfheal/agent/context.py` | `replay.mode != "off"` 自动透传 `freeze_animations=True` + `settings.browser.screenshot_mask_selectors` |
| 修改 | `src/selfheal/dom/parser.py` & `dom/__init__.py` | `Element.to_dict` / `from_dict`、`serialize_elements` / `deserialize_elements`、`capture_native_snapshot` |
| 修改 | `src/selfheal/dom/fingerprint.py` | `dom_fingerprint_from_elements`、`compute_page_fingerprint(..., elements=...)` |
| 新增 | `tests/e2e/pages/benchmark_challenge_page.html` | 口径 A（3 类 L2 必败）与口径 B（L3 二次漂移）离线挑战页 |
| 新增 | `tests/e2e/test_ab_challenge_scenarios.py` | 在线双口径挑战基准（带 L2 必败自检 + 口径 B L1 miss 硬断言 + `tmp_path` 现场 record→replay） |
| 新增 | `tests/e2e/test_ab_booking_challenges.py` | 票多星真实 SUT 口径 A/B 挑战（独立于既有 4 场景，服务未起自动 skip） |
| 新增 | `tests/e2e/test_stage2_eval_anchor_e2e.py` | 归档静态快照 vs 实时 Chromium 相关性锚点（`max_abs_diff <= 1e-6`）、L2 必败实页自检、L4 `tmp_path` record→replay 闭环 |
| 修改 | `scripts/ab_compare.py` | 向后兼容的 `--caliber` 口径标注 |
| 新增 | `scripts/offline_eval.py` | 全模板 `count_selector_matches`、变异唯一性门禁、唯一性对齐的离线评测引擎（`L2.5=N/A (stage 3)`、`L4=N/A (offline)`） |
| 新增 | `scripts/label_eval_cases.py` | `--import-from` / `--set` / `--stats` 三个无状态确定性标注命令 |
| 新增 | `tests/fixtures/eval/snapshots/*.json` & `cases.jsonl` | 4 份浏览器采集归档快照 + 30 条覆盖 4 桶的离线样本（不提交任何易碎 replay 静态哈希） |
| 新增 | `tests/unit/test_llm_replay.py` | 配置、跨平台路径归一、双模式键（空 `scenario_id` 抛错）、双重脱敏、`overwrite=False` 写侧守卫、`response` PII warning、零密钥离线回放与 `.gitignore` 单测 |
| 新增 | `tests/unit/test_offline_eval_and_labeling.py` | `Element` 序列化、指纹等价、全快照 `count_selector_matches >= 1`、变异唯一性丢弃、A3 多命中唯一性淘汰、口径 B L1 miss 硬断言、报告列口径与标注脚本单测 |
| 更新 | `docs/architecture.md`、`docs/decisions.md`、`README.md`、`AGENTS.md`、`docs/roadmap.md`（同步配置键注记）、`docs/evidence/offline-baseline-v1-ngram.md`、`docs/evidence/README.md`、`E:\Project\docs-study\AutoAiSelfHeal\*` | 正交双区度量表、D31、v1 基线归档与学习镜像双轨同步 |

---

## 5. 阶段 2 验收门禁清单

1. **L2 必败自检 100% 通过**：在线挑战页与离线 `cold_zero_shot` 全量用例均通过 L2 必败自检（含 A3 多命中唯一性淘汰）。
2. **口径 B L1 miss 硬断言 100% 通过**：所有 B1/B2/B3 在线与离线用例均前置断言 `l1_lookup is None` 且 `page_fingerprint` 同桶，负样本 B3 误愈率 `0.0%`。
3. **变异唯一性与选择器全模板门禁通过**：`match_count != 1` 变异自动丢弃；所有归档快照元素 `count_selector_matches(elements, build_stable_selector(el)) >= 1`。
4. **离线评估零依赖可复现 + 非同义反复锚点通过**：`python scripts/offline_eval.py` 无网无浏览器运行通过，报告 `L2.5=N/A (stage 3)`、`L4=N/A (offline)`，归档 `docs/evidence/offline-baseline-v1-ngram.md`；归档快照 vs 实时 Chromium 相关性锚点 `max_abs_diff <= 1e-6`。
5. **人工标注协议完备**：`scripts/label_eval_cases.py` 三个确定性命令（`--import-from` / `--set` / `--stats`）单测全绿，不覆盖已有 `human_label`，按 `(strategy, embedding_version)` 分桶。
6. **录放缓存安全、跨平台、无脆性**：
   - `.cache/llm-replay/` 被 `.gitignore` 忽略，仓库内零静态 replay 哈希文件；
   - `file://` 与 `PROJECT_ROOT` 路径归一为 `<REPO_ROOT>`；手机号/邮箱/`ORD-*`/Bearer & Token 写盘前脱敏；`response` 含 PII 记 warning；强制带免责声明；
   - `mode="replay"` 在无 API Key 环境下经 `tmp_path` 现场录制再回放跑通 L3 LLM 与 L4 VLM 闭环（含自动 `freeze_animations=True` 与 `browser.screenshot_mask_selectors` `try/except` 降级）。
7. **全仓工程与双轨文档门禁全绿**：`ruff check .`、`ruff format --check .`、`pytest -m unit -q`（含 `test_layering.py`、`test_file_encoding.py`、`test_config_strict.py`、`test_ab_compare.py`）、`pytest -m "e2e and not booking and not live and not ab" -q` 全绿，主线 3 篇 + `docs-study` 4 篇镜像同步完成。
