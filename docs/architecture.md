<!-- 本项目统一使用 UTF-8（无 BOM）编码。 -->
# 架构设计

> 定位：AutoAiSelfHeal 的系统分层、自愈闭环、关键子系统边界、配置契约与唯一度量口径。
> 事实源：`src/selfheal/`、`config/settings.example.yaml`、`tests/`、`docs/evidence/` ｜ 关联：[README.md](../README.md) · [decisions.md](decisions.md)

## 系统分层与依赖约束

框架按六层单向依赖组织，目录与职责一一对应：

```text
展示层        reporting/          Allure 桥、指标汇总、离屏视觉取证（evidence.py）、9 列 HTML 看板（含 iframe 帧链）、LibCST 白名单补丁（code_patcher.py）、修复建议与成本估算
装配层        plugin/             PEP 562 懒导出、HealingPage 组合根与默认休眠 pytest11 插件（pytest_plugin.py）
Agent 层      agent/              编排器、诊断器、分桶置信度校准（calibration_key + 双通道）、持久化/保守负反馈与多策略实现
  ├ 模型层    llm/                provider 无关 LLM/VLM 接口、工厂、注册表、韧性、录放缓存与本地向量（ngram / fastembed）
  └ 知识库    knowledge/          KnowledgeBackend 抽象、SQLite（WAL + user_version 2→3 含 frame_chain）/ Memory 后端
中立层        contracts.py · dom/ 跨层 DTO（LocatorSpec / CallSite / FailureContext / HealOutcome）、帧链归一与 resolve_playwright_locator · DOM 解析、W3C AccName、Shadow DOM 标记与指纹
采集层        collect/            跨帧解析与安全降级、跨帧脱敏截图（(scope, sel) 多 mask 降级）、动作前局部裁剪（ElementClip）、DOM 快照、网络日志（上限 200）、独立网络错误流游标与现场内联 trace
能力层        engine/             Playwright 封装、HealingLocator / HealingFrameLocator、PopupGuard、smart_wait
```

依赖方向由 `tests/unit/test_layering.py` 做 AST 静态强制（包含 `if TYPE_CHECKING:` 块与 `level >= 2` 跨层相对导入解析）：

- `contracts.py` 保持纯标准库中立 DTO；`config.py` 不得依赖任何业务层；`src/selfheal/__init__.py`、`plugin/__init__.py` 与 `plugin/pytest_plugin.py` 顶层仅允许标准库（及 `pytest_plugin.py` 中的 `pytest`），零重库与零相对导入。
- `agent/` 不得反向依赖 `plugin/` 或 `engine/`。
- `llm/` 与 `knowledge/` 不得依赖 `agent/`、`plugin/`、`reporting/`、`engine/` 或 `collect/`。
- `engine/` 与 `collect/` 只允许依赖 `contracts.py`、`dom/` 与 `config.py`，不得依赖 `agent/`、`knowledge/`、`reporting/`、`plugin/` 或 `llm/`。
- `dom/` 不得依赖任何业务层（`agent/`、`knowledge/`、`reporting/`、`engine/`、`collect/`、`plugin/`、`llm/`）。
- `reporting/` 不得依赖 `agent/`、`plugin/`、`engine/`、`knowledge/` 或 `llm/`，且按文件精细收敛：`selfheal.collect` 仅允许 `reporting/evidence.py` 消费 `ElementClip` DTO，其余 `reporting/*.py` 严禁引用 `collect/`（`agent/` 通过 `reporting/hooks.py` 与 `reporting/evidence.py` 输出审计与取证）。
- 跨层装配只发生在 `plugin/healing_page.py`；引擎通过窄协议（`HealRunner`、`PopupKnowledge`）回调上层能力，避免分层倒置（D19）。

## 自愈闭环与执行链路

```mermaid
flowchart TD
    A["定位动作超时"] --> B["PopupGuard 尝试清弹窗"]
    B -->|清掉弹窗| R0["直接重试原动作"]
    B -->|无弹窗或仍失败| C["第 1 轮：采集现场并修根选择器"]
    C --> D{"高风险页豁免?"}
    D -->|是| X1["记 high_risk_page_excluded 并上抛"]
    D -->|否| E["知识库 L1 优先检索"]
    E -->|命中且唯一可用| V["暂存方案并重放整条链"]
    E -->|未命中| F["规则粗诊 + 策略链 L2 → L3 → L4"]
    F --> G["逐候选校验唯一命中与策略阈值"]
    G -->|达标且非 dry_run| V
    G -->|dry_run| X2["记 dry_run 并落 fix-proposals，不换定位器"]
    G -->|未达标| H{"on_uncertain 策略"}
    H -->|use_fallback 且有备用| V
    H -->|无可用方案| ESC1["记 rounds_exhausted(round=1) 升级人工"]
    V -->|重放成功| OK["commit 沉淀知识库 + 判真自愈/flaky"]
    V -->|重放仍超时| I["第 2 轮：跳过缓存修叶子并裸执行"]
    I -->|成功| OK
    I -->|失败或无方案| ESC2["记 rounds_exhausted(round=2) 升级人工"]
```

### 触发条件与前置探测

- **只拦截超时**：`HealingLocator` 仅在捕获超时类异常时进入自愈，非超时异常（如断言错误、业务异常）原样上抛。
- **动作前稳态等待**：`healing.action_wait`（默认关闭）支持在操作前等待元素几何位置连续稳定 `stable_ms`。
- **快速探测（D22）**：`healing.probe` 默认开启（`timeout_ms=2500`）。动作执行前先做短探测：若元素多命中（`count > 1`）直接交回 Playwright strict mode 报错；若不存在或对需可交互动作不可见，在探测超时后立即进入闭环，避免等待 Playwright 默认 30s 超时。

### 两轮闭环与升级人工（D27）

- **第 1 轮（修根）**：针对根定位器自愈后重放整条链式定位（开启探测且存在链式派生时，重放阶段复用 `probe.timeout_ms`）。若第 1 轮即无法产出可用候选且无 `fallback`，直接记录 `root_cause="rounds_exhausted"`、`round=1`、`escalate=True` 并抛出 `HealingFailedError`，不进入第 2 轮；高风险页豁免（`high_risk_page_excluded`）与 `dry_run` 属主动策略拦截，仅写对应审计记录，不误记 `rounds_exhausted`。
- **第 2 轮（修叶）**：第 1 轮重放仍超时，则跳过知识缓存（`use_knowledge=False`），丢弃第 1 轮暂存记录，拼接最近 3 层链式语义直接修叶子定位器并裸执行动作；对非链式定位（首轮与次轮直接作用同一目标），单次动作跨轮累积 `excluded_selectors` 防止次轮重复命中首轮已失败的复用记录。若第 2 轮仍失败或无可用候选，记录 `round=2`、`escalate=True` 后抛错。
- `HealingFailedError` 同时继承 Playwright `TimeoutError` 与内置 `TimeoutError`，兼容上层既有超时捕获逻辑。

### 诊断、策略链与候选裁决

- **分层诊断**：`agent/diagnose.py` 规则式粗分零成本恒跑，结合 Playwright 运行期确定性特征与过滤语法关键字后的实体验证覆盖 5 值（`not_found` / `covered` / `not_visible` / `not_interactive` / `unknown`），使保守负反馈门控 4 分支 C 在生产环境真实可达；仅当「策略链全部失败」或「最佳候选置信度低于 `llm_diagnose_threshold`（默认 0.75，未校准候选使用 `raw_confidence` 比较）」时才触发 `LLMDiagnoser`（白名单涵盖 `not_found` / `not_visible` / `covered` / `not_interactive` / `timeout` / `unknown`），模型不可用时降级回规则结果。
- **默认策略链**（`healing.strategy_order = ["heuristic", "semantic", "visual"]`，经注册表可扩展）：
  - `heuristic`（L2）：结合 `dom/parser.py` 计算的 W3C AccName（`aria-labelledby`、`aria-label`、显式/祖先 `<label>` 及 `placeholder -> alt -> title` 回退，写入 `Element.accessible_name` 与紧凑 DOM 摘要 `acc=`）做多属性与词元匹配，强子串 0.85 起、纯词元封顶 0.80，内置中英文反义极性冲突守卫（拦截如「登录」误点「退出登录」、「支付」误点「取消支付」）与惰性唯一性回退门槛（`>= 0.50`），纯本地执行。
  - `semantic`（L3 / L2.5）：依次执行「L3 知识库向量检索 → L2.5 零样本候选语义打分 → LLM 语义定位」。其中 L2.5 仅在真实语义向量后端（`embedding.is_semantic=True`，如 `fastembed`）激活，默认保守门槛 `min_sim=0.80`、`min_margin=0.05`（高于实测同域反义词区间 `0.684–0.792`，跨词同义如 `a1a` 交由 LLM 判别），命中并校验唯一性后直接免调 LLM；调用 LLM 前经过意图依据闸门（描述与页面候选须存在词元或长度 ≥ 2 的子串交集，无依据直接拒绝，不发起外呼），输出经候选集白名单校验防幻觉。各策略细粒度标尺子键统一收口于 `agent/confidence.py` 常量表（`knowledge_l1` / `knowledge_legacy` / `heuristic` / `semantic_l25` / `semantic_l3` / `semantic_llm` / `visual`），并透传至 `HealingRecord.calibration_key` 与离线 `predictions.jsonl`。
  - `visual`（L4）：VLM 结合当前截图从真实 DOM 候选集中选择定位器，并与 L2 结构分做交叉加权 `conf * (0.4 + 0.6 * l2_score)`。
- **逐候选阈值裁决与分桶概率校准（D20 / D21 / D34）**：每个候选先校验在当前页/目标 `iframe` **唯一命中**（`count() == 1`；open Shadow DOM 场景强制拒用 XPath），再与阈值比较；未启用 `healing.calibration.enabled`（默认 `False`）时按各策略原始分门槛（`accept_threshold()` / `early_accept_for()`）过滤择优；启用分桶校准后按 `(calibration_key, embedding_version)` 映射至统一后验概率空间并拆分为互斥双通道——已校准主通道使用全局 `prob_threshold` / `prob_early_accept`，`<50` 样本未校准策略走独立降级通道（保留 `raw_confidence` 供 `PersistenceHandler` 按原分核验防封顶错杀、对外按 `uncalibrated_prob_cap` 封顶，且仅当下游策略链存在已校准桶时才抑制早接受短路）。配套纯 `numpy` 校准脚本 `scripts/calibrate_confidence.py` 执行三档防过拟合门控（`<50` 恒等未校准、`50–199` 1 参数凸 Temperature、`>=200` 分层 5-Fold CV 对比带 `a > 0` 单调性守卫的 Platt 与同 `x` 加权合并 PAVA Isotonic，须同时满足 `cv_ece_gain >= 0.01` 与 `max_fold_ece_degradation <= 0.02`）。同分时可交互元素胜出（`set_input_files` 豁免可交互性）；被拒的最优候选仍输出至失败路径人审清单。
- **暂存、提交与 flaky 判定**：编排器给出方案后先暂存（上限 64 条）并在 `stage()`（动作重试前）顺手采集纯内存 `ElementClip`（`padding=80` + `mask`，零 DOM 副作用）；仅在引擎重放原动作成功后由 `commit_pending` 正式落库、离屏画框压 WebP 落盘取证并写审计记录（重试失败走 `discard_pending` 直接释放内存，零孤儿文件）。此时复查原定位器：若原定位器仍不可用（不存在或多命中），记 `verified=True`（真自愈）；若原定位器已恢复唯一命中，记 `verified=False`（`flaky` 偶发抖动）。

## 核心子系统设计

### 知识库与语义检索（D10 / D14 / D23 / D24 / D29 / D32 / D34）

默认后端为本地 SQLite（`.cache/knowledge.db`，WAL 模式 + 首次切换退避重试 + `busy_timeout=30000`），维护 `repairs` 与 `popups` 两张表。`SqliteKnowledgeStore` 采用 `isolation_level=None` + 统一 `_write_tx()`（显式 `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK`）彻底替代 `executescript()` 隐式提交：已到 `user_version >= 3` 走零写锁快路径；旧库单事务幂等完成 `user_version 1 → 2 → 3` 迁移（补齐 `fail_count`、`last_fail_at`、`locator_kind`、`frame_chain TEXT DEFAULT ''`，将历史 `dom_fingerprint` / `frame_chain` 的 `NULL` 归一为 `''`，并将 `idx_repairs_unique` 升级为 4 列唯一索引 `(original_selector, new_selector, dom_fingerprint, frame_chain)` 防同结构多帧覆写），去重按 `is_verified DESC, hit_count DESC, rowid ASC` 保留高可信记录。

检索、负反馈与防误匹配机制：

- **L1 精确指纹、跨帧隔离与衰减门槛**：`page_fingerprint = md5(url_path_with_hash_route + "\n" + dom_fingerprint)`（保留 `#/route` 区分 SPA 子页；含 `in_shadow=True` 元素的页面由 `native_elements` 补齐指纹），`repair_key` 在主 frame（`frame_chain == ()`）保持 `"v2:" + md5(page_fingerprint + "|" + tag_path)` 逐字兼容，非空帧链按 `frame:<sel1> >> frame:<sel2>` 纳入哈希且 L1 / legacy / L3 读写与 `handle_reuse_failure` 全链路强制校验帧一致；同键按 `is_verified DESC, fail_count ASC, hit_count DESC, rowid DESC` 择优，采纳门槛校验 `effective_conf = conf * (0.7 ** fail_count)`（连败 2 次自动退出短路）。L1 未命中时回退兼容同帧旧式 `original_selector + dom_fingerprint` 检索。
- **L3 / L2.5 本地向量后端**：默认 `NgramEmbedding(dim=512, ngram_max=2)`（`v1-ngram-512-sem2`，零网络/毫秒级）；可选安装 `.[semantic]` 启用 `FastEmbedClient`（默认 `BAAI/bge-small-zh-v1.5`，`v2-fastembed-bge-small-zh-v1.5-sem2`，原生 `local_files_only=True → False` 两段加载，运行时缺包或断网无缓存自动降级回 `NgramEmbedding`，离线基准与 `--reindex` 显式 `allow_fallback=False` 禁止冒充）。向量**仅编码元素自身语义字段**（文本、去重后的 `accessible_name`、`aria-label`、`placeholder`、`name`、`title`、`data-testid`、`id`），空文本返回不可比较标记不入库不检索；L3 检索余弦分乘 `0.7 ** fail_count` 衰减权重。
- **分级采纳与身份护栏**：L3 四项阈值由 `knowledge.semantic` 外置配置（默认 `min_sim=0.75`、`fresh_sim=0.80`、`verified_sim=0.92`、`fresh_days=7`，加载期强制 `min_sim <= fresh_sim <= verified_sim`）。满足 `sim > verified_sim` 且已人审，或 `sim > fresh_sim` 且在新鲜期内方可自动采纳，否则写入 `reports/review-queue.md`。采纳前除验证唯一命中外，还会校验身份护栏：两侧 `repair_key` 或归一化 `semantic_text` 均有值但不一致时直接拒绝。
- **L1/L3 统一保守负反馈与正向恢复（D32）**：通过独立 `HealOutcome.reuse_id` 追踪通道（不污染 L1 `attempt_id=None` / `_pending={}`，`dry_run=True` 严禁登记）与 `CaseRef` 统一承接 L1/legacy 和 L3 复用回执。重试失败经 `PersistenceHandler.handle_reuse_failure` 4 重保守门控（① `knowledge.write_negative_feedback` / `SELFHEAL_WRITE_NEGATIVE_FEEDBACK` 开关；② 重试现场元素上下文与实时 DOM 完整；③ `SceneCollector` 独立 `_network_errors` 游标窗口内无 5xx/`requestfailed`；④ 针对复用定位器 `ref.new_selector` 的 strict-mode / 实时唯一性失效 / 4 类新鲜实时诊断，严禁复用首轮原定位器诊断）全部满足才递增 `fail_count`；`fail_count >= 2` 自动撤销 `is_verified`。单次复用成功触发 `fail_count = max(0, fail_count - 1)` 衰减恢复；经完整自愈闭环再次验证写回 `add_repair` 清零 `fail_count`（保留 `is_verified` 不越权恢复人审）。
- **运维工具**：`scripts/knowledge_admin.py` 提供 `--stats`（含高失效/最近失败时间/向量版本/定位写法分布）、`--prune`（支持 `--min-fail-count N` 清理未人审高失效案例，仍保护 `is_verified=1`）、`--dedupe`、`--export`（含 3 个新增列）与 `--reindex`（事务外 200 条/批批量推理 + `BEGIN IMMEDIATE` 短事务写入 + 原生 `busy_timeout=5000` + 与当前配置不一致告警；写操作默认 dry-run）；`scripts/verify_case.py` 维护人审标记。

### 模型抽象层与韧性治理（D2 / D7 / D16 / D25 / D29）

- **抽象与配置解耦**：所有 LLM/VLM 调用统一经 `llm/factory.py` 与 `llm/registry.py` 构建，业务代码不直接导入第三方 SDK。工厂执行四级检查（开关启用 → 环境变量密钥存在 → provider 已注册 → SDK 可导入），任一不满足即记告警并返回 `None`，触发安全降级。
- **输入输出护栏**：JSON 解析不强依赖服务端 `response_format`，由 `llm/io.py` 容错提取；`finish_reason == "length"` 判为瞬态截断异常；VLM 截图按魔术字节识别格式，超过 `max_image_bytes`（默认 1.5 MB）时阶梯压缩为 JPEG，仍超限则告警并回退原图。
- **退避与共享熔断**：`llm/resilience.py` 统一接管重试与熔断，并向底层 SDK 固定传 `max_retries=0` 避免双层重试叠加。仅 `TransientUnavailableError`（429 / 5xx / 超时 / 连接中断）执行指数退避并计入熔断；`FatalUnavailableError`（401 / 403 / 404 等配置错误）不重试不熔断。三态熔断器按 `(kind, provider, base_url, model, failure_threshold, cooldown_s)` 在进程内 `_BREAKERS` 跨用例复用（测试环境由 autouse fixture 逐用例重置）；半开探针在任意 `BaseException` 下均会释放；异常摘要剥离 URL userinfo 防止凭据泄露。
- **唯一成本口径**：成本估算统一走 `HealingReporter.cost_summary()`，优先按真实请求数（`llm_attempts` / `vlm_attempts`，含重试）计算；熔断短路不发起请求，计数代理不加 1。

### 接入接口、测试分层与被测系统

**代理接入范围、跨 `iframe` / Shadow DOM 与休眠式 `pytest11` 插件（D30 / D34 / D35）**：`HealingPage.locator(sel, description=..., fallback=...)`（支持代理参数 `.native` 解包）、7 个语义入口（`get_by_role` / `get_by_label` / `get_by_placeholder` / `get_by_text` / `get_by_test_id` / `get_by_alt_text` / `get_by_title`，`get_by_role` 额外支持 `aria_description` 透传原生 `description`）、任意嵌套 `frame_locator(...)`（返回独立类型 `HealingFrameLocator`，支持 `first`/`last`/`nth`；经逐层 `owner.element_handle().content_frame()` 解析可达前缀帧链，不可达/跨域立即降级避免 30s 超时，`screenshot_with_safe_mask` 仅对可达帧按 `(scope, sel)` 跨帧遮罩）及其链式派生（`locator` / `get_by_*` / `and_` / `or_` / `nth` / `filter` / `first` / `last`）覆盖 10 个交互动作：`click`、`dblclick`、`fill`、`check`、`uncheck`、`press`、`select_option`、`hover`、`tap`、`set_input_files`；open Shadow DOM 通过 `scope.locator(_NATIVE_SELECTOR).evaluate_all(...)` 原生穿透嵌套 `shadowRoot`（守住 `page.eval_calls == 1`），`_NATIVE_ATTRS_JS` 预建 `label[for]` 映射以 O(N+L) 算 AccName 并标记 `in_shadow=True`，`_LIVE_EL_JS` 经 `getRootNode().host` 续走 `tag_path`，`build_compact_dom` 标 `[shadow]` 供 LLM/VLM/LLMDiagnoser 全可见，严格禁 XPath。直接调用 `page.click(...)` / `page.fill(...)`、`page.expect_*` 或 `expect()` 均原样透传不触发自愈（页面断言用 `expect(healing_page.native)`，iframe 内断言用 `page.frame_locator(...).locator(...).native`）。`pyproject.toml` 注册 `[project.entry-points."pytest11"] auto_ai_selfheal = "selfheal.plugin.pytest_plugin"` 与 `[project.scripts] selfheal = "selfheal.cli:main"`，配合 `plugin/__init__.py` PEP 562 懒导出，默认完全休眠且顶层零重模块导入；激活只认显式 `--selfheal`（先加载外部工程 `.env` 再导配置，`--selfheal-config` 仅作激活态路径覆写且缺失即抛 `pytest.UsageError`；显式 `--selfheal` 会话按严格正则 `^ev-[0-9a-f]{12}-(before|after)\.(webp|png|jpg|gif)$` 清理旧取证图），公开夹具收敛为 `selfheal_settings` 与 `healing_page`（休眠态返零重依赖 `_PassthroughPage` 且 `close()` 不关底层 `Page`，绝不覆写 `pytest-playwright` 的 `page`），旧 CLI 别名保留兼容并经 `config.issue_config_time_warning` 发 `DeprecationWarning`。

**双栈调用点归因、视觉取证与简报对齐**：`HealingLocator` 通过 `sys._getframe(1)` 采集根定义点 `defined_at` 与动作触发点 `invoked_at`（提供基于 `CodeType` 集合 `O(1)` 跳过的 `@skip_selfheal_frame` 装饰器用于跳过测试基类辅助帧）；`tests/conftest.py` 全量页面夹具注入 `test_nodeid=request.node.nodeid`；`HealingRecord` 承载 `defined_at` / `invoked_at` / `test_nodeid` / `locator_kind`、`calibration_key`、`frame_chain`（非空时在看板详情抽屉展示）及视觉取证字段 `before_image` / `after_image` / `trace_path`（D33：`reporting/evidence.py` 离屏双描边画框 + WebP 阶梯压缩，Before `<= 45KB`、After `<= 25KB`，长页面先按 `max_width=1280` 缩放再裁顶部 `1600px`，缺 Pillow 降级写 `<= 5MB` 原始 PNG；高风险页豁免不落盘截图），`reporting/dashboard.py` 提供 9 列可展开取证抽屉（默认外链 `< 100KB`、`--embed-images` 单文件 `<= 2MB`）与只读 `playwright show-trace` 复制命令，`scripts/heal_brief.py` 对齐三列展示。

**测试分层与 fixtures（`pyproject.toml` 注册 6 个 marker，启用 `--strict-markers`）**：

| 层级 | Marker | 目录 / 范围 | 外部依赖 | CI 执行 |
| :--- | :--- | :--- | :--- | :--- |
| 单元测试 | `unit` | `tests/unit/`（含分层/编码/严格配置/三档校准与 `pytester` 子进程插件门禁） | 无浏览器、无网络 | `unit` job 门禁 |
| 常规 e2e | `e2e` | 自建演示页、弹窗页、风控边界、语义定位器、阶段 2 相关性锚点与录放闭环、阶段 4 零 DOM 副作用取证、阶段 5 跨 `iframe` 与 open Shadow DOM 自愈 | Chromium | `e2e` job |
| 真实 SUT | `e2e` + `booking` | `tests/e2e/test_booking_*.py` | 本地票多星前端 3001 + 后端 8088 | 排除（本地运行） |
| A/B 对比 | `e2e` + `ab`（真实页加 `booking`） | `tests/e2e/test_ab_*.py`（含传统基线与阶段 2 双口径挑战） | 构造/挑战页无依赖；真实页需本地 SUT | 排除（经 `ab_compare.py`） |
| 真实模型 | `live` | `test_llm_smoke` / `test_visual_smoke` | 有效 API Key（付费外呼） | 排除（显式 `-m live`） |

`tests/conftest.py` 提供基座 fixtures（`settings`、`knowledge`、`pom`、`healing_page`、`disabled_page`、`offline_healing_page`）与票多星 fixtures（`booking_api`、`booking_healing_page`、`booking_admin_page`、`booking_shop_page`）。`engine` 在 fixture 内部惰性导入，确保 `-m unit` 无需浏览器环境；支持 `pytest-xdist` 分片汇总报告；Allure feature 按 `booking > healing > e2e > unit` 推导唯一标签。

**被测系统接入要点（票多星票务平台）**：

- 前后端为同源 SPA（前端 `:3001`，后端 `:8088/api`），管理端 `/login` 与客户端商城 `/shop` 均在同文档内渲染，无 iframe；登录成功后需等待路由跳转或首页 `data-testid` 出现。
- 后端统一返回 `{code, message, data}`，HTTP 200 时须以 `code == 0` 判定业务成功；管理端与客户端使用不同 JWT，`tests/e2e/api/booking_client.py` 基于标准库 `urllib` 实现造数与账号准备。
- 凭据全部经环境变量注入（`BOOKING_ADMIN_USERNAME`、`BOOKING_ADMIN_PASSWORD`、`BOOKING_CUSTOMER_PASSWORD`），不入库；服务不可达或凭据缺失时用例自动 skip。

## 风险边界与配置契约

### 风险控制闸门

- **受控草稿 PR 与白名单 LibCST 补丁（D33）**：成功修复输出结构化建议（`reports/fix-proposals/`，携带源码坐标与 `locator_spec`，不写图片路径且严禁写入 `trace_path`），`scripts/propose_pr.py` 开启带 `selfheal-proposal` 标签的草稿 PR（严禁附带 Trace `.zip`、绝不自动合并）。默认保持纯 Markdown 模式（零 `selfheal` 依赖）；可选装 `.[patch]`（`libcst>=1.1`）后支持 `--apply-patches` 经 `reporting/code_patcher.py` 对 `verified=True` 且 `confidence >= 0.80` 提案生成保留注释与格式的补丁：跨类型改写（`get_by_*` → `locator`）严格消费 `locator_spec` 并仅白名单保留 `description` / `fallback`；单模块常量经 `ScopeProvider` 与类属性计数（单引用就地改常量，多引用默认保守跳过并在 PR 正文列单模块全部引用行号，`--patch-multi-ref` 显式改单点调用，跨模块 `import` 或动态常量直接跳过）；写盘前强制 `ast.parse` 语法校验，缺 `libcst` 自动退回纯 Markdown 建议。
- **高风险页豁免**：URL 命中 `healing.exclude_url_patterns`（glob 匹配，如支付、授权、审计页）直接跳过前置清弹窗与自愈、禁止回退 `fallback`、清空失败现场缓存不落盘取证截图，并留存审计记录。
- **`dry_run` 模式**：仅计算并输出修复建议，跳过前置清弹窗、禁止回退 `fallback`，不替换定位器、不写入知识库。
- **不确定即兜底**：候选未达阈值时按 `healing.on_uncertain` 执行（默认 `use_fallback`），无备用定位器则明确失败。
- **e2e 基线守卫**：常规 e2e 启动前检查 `healing.enabled=True` 且 `dry_run=False`，防止本地配置误设导致回归失真；风控边界用例显式注入独立配置验证。

### 核心配置段速览（`src/selfheal/config.py`）

全配置段启用 `extra="forbid"` 严格校验，未知字段加载期直接报错；完整示例见 `config/settings.example.yaml`。

| 配置段 | 关键键与代码默认值 | 说明 |
| :--- | :--- | :--- |
| `browser` | `headless=True`, `channel="chrome"`, `viewport={1280, 800}`, `trace=False`, `trace_dir="reports/traces"`, `screenshot_mask_selectors=["input[type='password']"]`, `evidence_screenshots=True`, `evidence_dir="reports/evidence"` | 浏览器、录制、多 mask 脱敏遮罩与视觉取证 |
| `llm` | `enabled=True`, `provider="openai"`, `model="deepseek-v4-flash"`, `api_key_env="OPENAI_API_KEY"`, `base_url="https://api.deepseek.com"`, `timeout_s=15.0`, `max_retries=2`, `circuit_breaker={3, 30s}` | 文本模型与韧性参数 |
| `vision` | `enabled=True`, `provider="openai"`, `model="qwen3-vl-plus"`, `api_key_env="DASHSCOPE_API_KEY"`, `base_url="https://dashscope.aliyuncs.com/compatible-mode/v1"`, `timeout_s=60.0`, `max_image_bytes=1500000` | 视觉模型、图片上限与独立熔断 |
| `healing` | `enabled=True`, `strategy_order=["heuristic","semantic","visual"]`, `knowledge_first=True`, `confidence_threshold=0.6`, `early_accept_threshold=0.85`, `llm_diagnose_threshold=0.75`, `on_uncertain="use_fallback"`, `dry_run=False`, `exclude_url_patterns=[]`, `probe={True, 2500ms}`, `action_wait={False, 2000ms, 300ms}`, `zero_shot_semantic={True, min_sim: 0.80, min_margin: 0.05}`, `calibration={enabled: False, prob_threshold: 0.65, prob_early_accept: 0.85, uncalibrated_prob_cap: 0.75}` | 闭环开关、阈值、风控、探测、L2.5 零样本打分与分桶校准 |
| `knowledge` | `backend="sqlite"`, `path=".cache/knowledge.db"`, `write_negative_feedback=True`, `semantic={min_sim: 0.75, fresh_sim: 0.80, verified_sim: 0.92, fresh_days: 7}` | 知识库存储、负反馈回写与 L3 阈值 |
| `embedding` | `enabled=True`, `method="ngram"`, `dim=512`, `model_name="BAAI/bge-small-zh-v1.5"`, `cache_dir=None`, `local_files_only=False` | 本地向量后端（`ngram` 默认；`fastembed` 本地 ONNX v2 + 进程级缓存，缺包/断网降级 `ngram`） |
| `replay` | `mode="off"`, `cache_dir=".cache/llm-replay"`, `key_mode="snapshot"`, `redact_patterns=[5类PII]`, `overwrite=False` | LLM/VLM 确定性录放缓存（原子写盘）与脱敏规则（手机号/邮箱/订单号/裸 JWT/Bearer 与 JSON 引号键值凭据） |
| `sut` | `name="票多星"`, `base_url="http://localhost:3001"`, `api_base_url="http://localhost:8088/api"`, `admin_username_env`, `admin_password_env`, `customer_username="selfheal_customer"`, `customer_password_env` | 被测系统地址与凭据变量名 |

## 可复现度量与口径（唯一事实源）

下表按**运行时真实指标**与**受控基准评测指标**正交拆分，均为本机或受控基线实测，不代表生产环境 SLA；其余文档引用本节与 `docs/evidence/`，不另行维护数字。

### 区域 1：运行时真实指标（Runtime Metrics）

| 度量项 | 复现命令 | 实测结果 | 口径说明与证据 |
| :--- | :--- | :--- | :--- |
| 快速探测耗时收益（单条失效用例） | `python scripts/benchmark_probe.py` | 关闭 34.72s → 开启 7.09s（-80%） | 同机仅切换 `SELFHEAL_PROBE_DISABLED`；[probe-benchmark.md](evidence/probe-benchmark.md) |
| 快速探测耗时收益（全量常规 e2e） | `python scripts/benchmark_probe.py --full` | 关闭 726.53s → 开启 169.94s（-77%） | 含固定浏览器开销，与单条口径不可直接换算；[probe-benchmark.md](evidence/probe-benchmark.md) |
| 模型端点韧性演示（持续 429，15 次调用） | `python scripts/resilience_demo.py` | 仅重试 31.55s（45 请求）→ 重试 + 熔断 6.30s（9 请求 / 12 熔断短路，-80%） | 模拟故障延时演示，两组均终态失败 15 次；[resilience-demo.md](evidence/resilience-demo.md) |
| 修复简报人审字段覆盖 | `python scripts/heal_brief.py` | 10 条历史归档样本输出 11 字段视图（阶段 1 归因接入前的旧样本 3 字段如实标「未采集」，当前运行时全量采集 `defined_at`/`invoked_at`/`test_nodeid`） | 只读渲染 `reports/healing-records.json`；[heal-brief-sample.md](evidence/heal-brief-sample.md) |
| 回归测试基线（2026-12-28 全量审计加固与统一 CLI 收官） | `pytest -m unit` / 常规 e2e / `-m booking` | `unit` 1281 passed；常规 `e2e` 49 passed / 0 xfailed；`-m booking` 10 passed / 6 xfailed（沿用 2026-12-25 实测基线） | CI 每次提交在 `unit`（`[dev,llm,patch]`）+ `e2e` 两个 job 强制校验；Ruff 门禁已扩展启用 `PIE`/`C4`/`PERF`/`TRY203`/`TRY400`/`PLW1510`/`PLW0108`/`RUF012`，离线快照集 v1（`ngram`）30 样本复测 0 劣化 |

### 区域 2：受控基准评测指标（Controlled Benchmarks）

| 基准口径 | 复现命令 | 实测结果 | 口径说明与证据 |
| :--- | :--- | :--- | :--- |
| 传统构造 A/B（10 场景 / 5 类形态） | `python scripts/ab_compare.py --rounds 2` | 单轮 0/10 → 10/10；2 轮 20/20，不稳定 0；heuristic 100%，0 次模型调用，误愈率 0.0% | A 组 800ms 快失败，总耗时不可横向比较；[ab-construction.md](evidence/ab-construction.md) |
| 真实 SUT 改版 A/B（票多星 4 场景） | `python scripts/ab_compare.py --scenario-file tests/e2e/test_ab_booking_scenarios.py --rounds 2` | 单轮 0/4 → 4/4；2 轮 8/8，不稳定 0；heuristic 100%，0 次模型调用，误愈率 0.0% | 需本地票多星前端 3001 + 后端 8088；[ab-booking.md](evidence/ab-booking.md) |
| 在线双口径挑战（口径 A 冷库 + 口径 B L3 漂移） | `pytest tests/e2e/test_ab_challenge_scenarios.py -q` | 4/4 `healing` passed（4/4 `disabled` xfailed）；L2 必败自检 100%；口径 B L1 miss 违规 0 | `tmp_path` 现场录放闭环（回放仅保调用可复现，不代表 `human_label`）；票多星扩展见 `test_ab_booking_challenges.py` |
| 离线结构化快照集 v1（`v1-ngram-512-sem2`，4 页 / 30 样本） | `python scripts/offline_eval.py --embedding ngram --out-dir reports/eval/regression-stage5-ngram` | `L1` 正例 4/4、漂移 miss 2/2；`L2` 标准 10/10、必败自检 6/6；`L2.5` `N/A (ngram)`；`L3-local` 纯向量 3/6（50.0%）、叠加护栏 3/6（50.0%）、负样本误采纳 0/2（0.0%）；`L4` `N/A (offline)` | 阶段 5 零劣化验证（v1 归档基线未覆盖）；归档快照 vs 实时 Chromium 锚点 `max_abs_diff <= 1e-6`；[offline-baseline-v1-ngram.md](evidence/offline-baseline-v1-ngram.md) |
| 离线结构化快照集 v2（`v2-fastembed-bge-small-zh-v1.5-sem2`，4 页 / 30 样本） | `python scripts/offline_eval.py --embedding fastembed --out-dir reports/eval/regression-stage5-fastembed` | `L1` 正例 4/4、漂移 miss 2/2；`L2` 标准 10/10、必败自检 6/6；`L2.5` 标准 9/10（90.0%）、单目标冷启动 0/5（0.0%，另 1 条多命中负样本 `a3` 单独校验误愈）、误愈标准 0/10 / 冷启动全集 0/6；`L3-local` 纯向量 3/6、叠加护栏 3/6、负样本误采纳 0/2（0.0%） | 阶段 5 零劣化验证；保守门槛 `min_sim=0.80, min_margin=0.05`；实测同义 `0.655–0.721` vs 同域反义 `0.684–0.792`（如「取消订单↔提交订单 0.754」「退出登录↔立即登录 0.792」），证明双塔适合粗召回而不可替代身份护栏/LLM 判别；当前真实样本量（每桶 `<50`）经 `scripts/calibrate_confidence.py` 诚实报告 `uncalibrated`；[offline-baseline-v2-fastembed.md](evidence/offline-baseline-v2-fastembed.md) |

### 指标计算归属与公式

框架内不同模块负责各自维度的指标统计，避免口径混淆：

| 指标 | 计算公式 | 计算位置 |
| :--- | :--- | :--- |
| 愈合成功率（`success_rate`） | `success / total` | `reporting/metrics.py`（`MetricsSnapshot`） |
| 真自愈率（`verified_rate`） | `verified / success`（仅在成功记录中区分真自愈与 `flaky`） | `reporting/metrics.py` |
| 策略分布 / 根因分布 | 各 `strategy` 与 `root_cause` 在记录中的计数分布 | `reporting/metrics.py` |
| 需人工升级（`escalate`） | `escalate == True` 的记录单列统计，不计入成功数与真自愈/flaky 分母 | `reporting/dashboard.py`、`scripts/heal_brief.py` |
| 误愈率（`misheal_rate`） | `flaky / success`（原定位器已恢复可用 = 偶发变绿，不算真修复） | `scripts/ab_compare.py` |
| 模型成本（`cost_summary`） | 按真实请求数 `llm_attempts` / `vlm_attempts`（含重试、不含熔断短路）乘单价估算 | `reporting/hooks.py`、`reporting/fix_proposals.py` |
