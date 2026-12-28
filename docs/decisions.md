<!-- 本项目统一使用 UTF-8（无 BOM）编码。 -->
# 架构决策记录（ADR）

> 定位：记录 AutoAiSelfHeal 演进中的关键技术选型、架构约束与取舍原因（D1–D35）。
> 关联：[README.md](../README.md) · [architecture.md](architecture.md)（架构与度量口径事实源）

## 决策分类索引

- **架构与接入**：D1 纵向切片、D3 演示页、D5 代理接入、D8 DOM 工具抽取、D17 文档治理、D19 分层倒置修复、D26 真实被测系统切换、D30 语义定位器一等公民与双栈归因
- **自愈闭环与裁决**：D6 不确定兜底、D11 弹窗守卫、D12 智能等待、D20 逐候选阈值裁决、D21 唯一性与可交互性、D22 快速探测、D27 轮次审计与升级人工
- **知识库与语义检索**：D4 SQLite 选型、D10 后端抽象与指纹、D14 L1–L4 语义化检索、D23 L3 阈值外置、D24 知识库运维 CLI
- **模型抽象与韧性**：D2 抽象层接入、D7 单一 OpenAI 兼容客户端、D9 容错与防幻觉、D13 视觉定位基线、D16 异常语义与护栏、D18 本地 VLM 网关切换、D25 退避与共享熔断
- **观测、评估与可信度**：D15 Allure 轻量桥、D28 A/B 双轨稳定性、D29 自愈可信度审计加固、D31 双口径评测基线、结构化离线快照集与脱敏录放缓存、D32 SQLite WAL 并发迁移、L1/L3 统一保守负反馈与 `fastembed` v2 / L2.5 / `--reindex`、D33 动作前离屏视觉取证看板与白名单 LibCST 补丁 PR 闭环、D34 跨 `iframe` / open Shadow DOM 自愈、向量版本分桶三档校准与默认休眠 `pytest11` 插件收官、D35 全链路安全/并发/风控深度加固与统一打包 CLI 收口

---

## 架构与接入

### D1：纵向切片优先于大而全脚手架
- **决策**：优先打通「定位失败 → 诊断 → 启发式修复 → 重试」最小端到端闭环，再逐层叠加 AI 策略、知识库与风险控制。
- **取舍**：避免前期过度抽象与不可验证的空壳接口，每个阶段均以可运行测试闭环验收。

### D3：以可控本地页面作为基础演示与测试夹具
- **决策**：构建无外部依赖的 `demo_page.html` 与 `popup_page.html`（`tests/e2e/pages/`），用于确定性验证自愈、弹窗与风控链路；真实业务系统通过独立测试层接入。
- **取舍**：保证 CI 与离线环境 100% 可复现，不因外部网站改版或网络波动导致门禁失效。

### D5：pytest fixture + `HealingPage` 接口代理接入
- **决策**：采用 fixture 注入与代理对象包装 Playwright `Page`/`Locator`，不采用 import 劫持、monkeypatch 或侵入式装饰器。
- **取舍**：关闭自愈时零开销回退原生 `Page`，POM 代码在开/关自愈下完全一致；代价是 `expect()` 传 `locator(...)`、`get_by_*(...)` 或 `frame_locator(...).locator(...)` 均需显式 `.native`（或使用 `BasePage.expect_text()`）。独立休眠式 `pytest11` 插件交付已于 D34 正式补齐。

### D8：抽取公共 DOM 解析、指纹与候选提取模块
- **决策**：将 HTML 解析、稳定定位器生成、页面指纹与候选提取从单策略中抽离为公共模块，供多策略与知识库共用（初建于 `agent/dom/`，已在 D19 下沉为中立层 `src/selfheal/dom/`）。
- **取舍**：消除启发式、语义、视觉三套策略各自维护 DOM 解析造成的口径漂移。

### D17：公开主线文档收敛为三篇核心文档与证据目录
- **决策**：公开仓库仅维护 `README.md`、`docs/architecture.md`、`docs/decisions.md` 与 `docs/evidence/`；计划、评审与会话沉淀归档在本地 gitignored 的历史目录，不被公开文档链接。
- **取舍**：降低文档维护面，避免过程记录与现行架构文档互相漂移。

### D19：建立六层单向依赖与 AST 分层守卫
- **决策**：拆分 `plugin/` 为唯一装配层，将 DTO 抽离至 `contracts.py`，将 `dom/` 下沉为中立层；`engine/` 通过窄协议回调 `agent/` 与 `knowledge/`；以 `tests/unit/test_layering.py` 做 AST 静态检查。
- **取舍**：彻底消除 `engine/`、`collect/` 反向 import `agent/` 的循环耦合，代价是新增跨层能力时需先定义协议。

### D26：正式被测系统切换为票多星票务平台
- **决策**：以本地全栈项目票多星票务平台（管理端 `/login` + 商城 `/shop`，后端 `:8088/api`）作为真实 SUT，测试层独立置于 `tests/e2e/pages/booking/` 与 `tests/e2e/api/booking_client.py`，以 `booking` marker 标记并在 CI 中排除。
- **取舍**：在框架六层源码零改动前提下验证真实 React SPA 接入能力，同时保留自建演示页保障 CI 无外部依赖。

### D30：语义定位器一等公民化（LocatorSpec + W3C AccName）与双栈调用点归因
- **决策**：中立层 `contracts.py` 引入 `LocatorSpec`（JSON 安全正则编码、不可变深拷贝 `create`）与唯一回放函数 `resolve_playwright_locator`，将 `HealingPage` / `HealingLocator` / `BasePage` 的 5 个常用 `get_by_*` 与 `.filter()` 纳入自愈，并配合 `dom/parser.py` 的 W3C AccName（`accessible_name`）贯通紧凑 DOM 摘要与启发式/L3 向量；通过 `sys._getframe(1)` + `@skip_selfheal_frame`（`_SKIPPED_CODES` `O(1)` 判定）与夹具 `test_nodeid` 采集双栈归因（`defined_at` / `invoked_at` / `test_nodeid` / `locator_kind`，阶段 1 仅存内存 DTO 与 JSON、不改 SQLite schema）；同步明确 `dry_run` 与高风险页豁免不误记 `rounds_exhausted` 升级记录。
- **取舍**：鸭子类型与纯 JSON 序列化保持中立层零 Playwright 依赖并避免闭包不可序列化问题，阶段 1 不实现无 `spec` 规范串反解析器（无 `spec` 统一回退 `page.locator(selector)`）；代价是 `get_by_*(...)` 传给原生 `expect()` 同样需显式 `.native`，且 POM 类常量赋值行号留待后续 AST 补丁阶段解析。

---

## 自愈闭环与裁决

### D6：不确定时的显式兜底策略
- **决策**：策略候选未达置信度阈值时按 `healing.on_uncertain` 处理，默认 `use_fallback`（使用用户声明的 `fallback` 定位器），无备用定位器则明确失败；`pause` 模式仅在交互终端生效。
- **取舍**：宁可显式失败也不在低置信下盲目点击，守住测试真实性。

### D11：动作超时后先清弹窗再进入定位自愈
- **决策**：`PopupGuard` 优先查弹窗特征库，再基于容器内关闭信号启发式处理干扰弹窗；成功消除弹窗后直接重试原定位器，不浪费策略链与模型调用。
- **取舍**：将「页面遮挡」与「元素定位失效」两类根因解耦处理。

### D12：显式智能等待而非全局隐式降速
- **决策**：`smart_wait.wait_until_stable` 要求元素可见且 `bounding_box` 在 `stable_ms` 内连续稳定；动作前自动等待（`healing.action_wait`）默认关闭，由 POM 按需显式调用或配置开启。
- **取舍**：避免给所有稳定页面增加无谓的动作等待延迟。

### D20：逐候选按自身策略阈值过滤后再择优
- **决策**：在多策略汇总阶段，先逐候选校验其是否达到对应策略的接受阈值，再在合格集合中择优；被拒候选仍保留供失败路径输出人审建议；策略名统一归一化为调度键。
- **取舍**：避免高分但未达本策略门槛的候选遮蔽分数略低但已达标的候选。

### D21：唯一命中为硬底线，可交互性作早接受与同分决胜
- **决策**：候选定位器必须在当前页满足 `count() == 1` 才能入选；可交互性按动作区分（`set_input_files` 豁免），作为早接受短路条件与同分 tie-break，不人为压低策略原始置信度。
- **取舍**：提前拦截会被 Playwright strict mode 拒绝的多命中定位器，同时不误伤隐藏文件上传输入框。

### D22：动作前快速探测缩短自愈触发耗时
- **决策**：默认开启 `healing.probe`（2.5s `wait_for`），定位不到或不可交互时提前进入自愈闭环，替代等满 Playwright 30s 默认超时；多命中与 disabled 元素不提前判死；第 1 轮链式重放复用该短超时。
- **取舍**：实测显著缩短失效用例耗时（详见 [architecture.md](architecture.md) 度量表）；代价是首屏渲染超过 2.5s 的慢页面可能提前触发一次自愈，可通过调大 `timeout_ms` 或关闭探测消除。

### D27：闭环两轮上限、轮次审计与升级人工
- **决策**：闭环最多执行两轮（第 1 轮修根并重放整链，第 2 轮跳缓存修叶并裸执行）；`HealOutcome` 与 `HealingRecord` 增加 `round` 与 `escalate` 字段。第 1 轮无可用定位或第 2 轮耗尽且无 `fallback` 时，均记录 `root_cause="rounds_exhausted"`、`escalate=True` 后抛错；看板将需人工记录单列，不并入成功或 flaky 统计。
- **取舍**：避免链式定位无限重试消耗模型预算，同时让无法自动恢复的失效在报告中显式可见。

---

## 知识库与语义检索

### D4：使用 SQLite 作为默认知识库存储
- **决策**：选用标准库内置的 SQLite 存储修复案例与弹窗特征，开启 WAL 与 `busy_timeout=30000`。
- **取舍**：零外部数据库部署门槛，满足单机与 CI 本地并发读写；大规模分布式共享知识库不在当前范围。

### D10：知识库后端抽象与 DOM 指纹参与检索
- **决策**：定义 `KnowledgeBackend` 接口并提供 SQLite / Memory 双实现及工厂装配；检索引入 DOM 指纹区分不同页面版本，写入保持唯一键约束。
- **取舍**：单元测试可零 I/O 使用 Memory 后端，生产与 e2e 使用 SQLite 持久化。

### D14：四级检索链与本地确定性 n-gram 语义检索
- **决策**：确立 L1 结构键精确命中 → L2 启发式 → L3 本地 n-gram 向量检索（按 `page_fingerprint` 分桶 + 余弦相似度）→ L4 VLM 的分层路径；L3 按相似度与人审/新鲜度分级决定自动采纳或写入 `reports/review-queue.md`。
- **取舍**：零外部向量库与 Embedding API 成本、毫秒级确定性复现；局限是对完全无字面重叠的跨语种同义改写召回弱于深度语义向量（预留 `embedding.method` 扩展位）。

### D23：L3 语义检索阈值外置配置
- **决策**：将 `min_sim`、`fresh_sim`、`verified_sim`、`fresh_days` 外置至 `knowledge.semantic` 配置段（默认 `0.75 / 0.80 / 0.92 / 7`），加载期强制校验单调顺序 `min_sim <= fresh_sim <= verified_sim`。
- **取舍**：允许按不同被测系统的页面文案分布标定阈值，无需改动源码。

### D24：独立的知识库运维 CLI
- **决策**：提供 `scripts/knowledge_admin.py` 支持 `--stats`、`--prune`、`--dedupe`、`--export`，与人审脚本 `scripts/verify_case.py` 配套。
- **取舍**：所有写操作默认 dry-run（需显式 `--apply`），且 `--prune` 永不自动删除已人审或有复用命中的记录，防止误删高价值案例。

---

## 模型抽象与韧性

### D2：所有模型调用经 `llm/` 抽象层接入
- **决策**：业务层仅面向 `LLMClient` 与 `VisionClient` 协议编程，由 `llm/factory.py` 按配置装配；缺失密钥或依赖时返回 `None` 优雅降级。
- **取舍**：隔离第三方 SDK 变更，保证离线单测与无密钥环境稳定运行。

### D7：单一 OpenAI 兼容客户端覆写多 provider
- **决策**：用统一的 OpenAI 兼容协议客户端通过 `base_url`、`model`、`api_key_env` 切换不同模型厂商，并惰性导入 `openai` SDK。
- **取舍**：大幅减少重复适配器维护，同时保持基础安装包不强依赖模型 SDK。

### D9：模型输出容错解析与候选集防幻觉
- **决策**：不强依赖服务端 `response_format`，通过 `llm/io.py` 容错提取 JSON；诊断结果受 5 值白名单约束，修复定位器必须命中当前页提取出的真实候选集合。
- **取舍**：兼容各类 OpenAI 兼容网关的输出差异，阻断模型虚构选择器进入执行层。

### D13：视觉定位采用可移植的 OpenAI 兼容 VLM 基线
- **决策**：代码默认视觉模型配置为 `qwen3-vl-plus`（DashScope 兼容端点，`DASHSCOPE_API_KEY`），结合真实候选集做防幻觉校验。
- **取舍**：提供公开可复现的默认基线，外部用户只需配置对应环境变量即可运行。

### D16：模型层护栏参数化与双态异常语义
- **决策**：超时、最大输出 token、重试次数与图片体积上限全部配置化；异常显式区分 `FatalUnavailableError`（配置/认证错）与 `TransientUnavailableError`（瞬态故障），均继承 `UnavailableError`。
- **取舍**：让上层韧性策略与降级逻辑基于类型而非脆弱的字符串匹配做决策。

### D18：支持同网关多模态模型覆写而不破坏默认基线
- **决策**：支持通过本地 `config/settings.yaml` 将 VLM 覆写为与 LLM 同网关的多模态模型（如 `deepseek/deepseek-v4.1-flash`），同时在代码默认配置中保留 D13 基线。
- **取舍**：单网关环境下可统一凭据与降低视觉调用延迟，同时保持公开仓库配置的可移植性。

### D25：集中式指数退避与三态熔断韧性层
- **决策**：在 `llm/resilience.py` 统一实现指数退避（含 jitter）与三态熔断器（`CLOSED`/`OPEN`/`HALF_OPEN`），并向底层 SDK 固定传 `max_retries=0`；熔断打开时抛出 `CircuitOpenError` 走既有策略降级。
- **取舍**：避免各 provider 重复实现重试及与 SDK 叠加成倍放大付费调用；当前熔断状态为进程内作用域（xdist 各 worker 独立），实测收益见 [architecture.md](architecture.md)。

---

## 观测、评估与可信度

### D15：单点探测的 Allure 轻量桥接
- **决策**：`reporting/allure_bridge.py` 单点探测 `allure` 可用性，未安装时全部降级为 no-op；安装时写入环境信息、唯一 feature 标签与现场附件，由 CI 发布至 GitHub Pages。
- **取舍**：运行环境不强绑定 Allure，本地与 CI 均可无缝使用。

### D28：A/B 对比双轨场景与多轮稳定性口径
- **决策**：建立构造场景（10 个、5 类失效形态）与真实票多星改版场景（4 个）双轨 A/B 测试集，以独立 `ab` marker 与常规 CI 隔离；`scripts/ab_compare.py` 支持 `--rounds N`、`--scenario-file`、策略分布与误愈率汇总，并归档至 `docs/evidence/`。
- **取舍**：用可复现脚本量化自愈收益与稳定性，避免停留在一次性演示。

### D29：自愈可信度与工程细节全面加固
- **决策**：围绕防误愈、防泄露、防假绿灯落地一组约束：
  1. L3 向量收窄为仅元素自身 `semantic_text`（epoch 升级为 `sem2`），叠加 `repair_key`/文本双向身份护栏；
  2. 熔断器按端点与配置在进程内跨用例复用，半开探针在 `BaseException` 下可靠释放，httpx 与内置超时纳入瞬态分级，异常摘要剥离 URL userinfo；
  3. 成本估算收敛至 `HealingReporter.cost_summary()` 单一入口，按真实请求数计费（熔断短路不计）；
  4. 知识库去重优先保留已人审与高命中记录，统一双端行为与双边界时间解析，页面指纹保留 hash 路由；
  5. `ab_compare.py` 用 `-k "[variant]"` 精确隔离参数化变体并在运行前核对收集数量；CI 全 job 设超时并增加风控边界 e2e 回归。
- **取舍**：增加少量校验与版本切分成本，换取语义复用零错点、熔断真实可达与度量数据可信。

### D31：双口径评测基线、结构化离线快照集与脱敏录放缓存
- **决策**：
  1. 保留既有 10+4 确定性 A/B 基线零改动，新增独立双口径挑战集（`test_ab_challenge_scenarios.py` 与 `test_ab_booking_challenges.py`）：口径 A 覆盖同义文案、纯图标按钮、多同类列表项链式定位（强制 `assert_heuristic_must_fail` 自检），口径 B 覆盖容器漂移后 L3 召回与干扰负样本（强制前置 `lookup_knowledge is None` 与 `page_fingerprint` 同桶断言）；
  2. 离线评测集（`tests/fixtures/eval/` + `scripts/offline_eval.py`）直接保存浏览器 `_NATIVE_ATTRS_JS` 产出的结构化 `Element` 列表 JSON（4 页快照 / 30 条样本），配备 4 算子变异与强制 `match_count == 1` 唯一性门禁、与 `FixGenerator` 同源的候选唯一性过滤，以及「归档快照 vs 实时 Chromium」`max_abs_diff <= 1e-6` 相关性锚点；报告中 `L2.5` 显式标 `N/A (stage 3)`、`L4` 标 `N/A (offline)`；
  3. 落地无状态标注 CLI（`scripts/label_eval_cases.py`：`--import-from` / `--set` / `--stats`，按 `(strategy, embedding_version)` 分桶，防撞键导入 `healing-records.json`，不自动填充 `human_label`）；
  4. 新增纯标准库 `llm/replay.py` 与 `Settings.replay`（`.cache/llm-replay/`，gitignore），支持 `snapshot` / `scenario`（`replay_scenario_scope` 缺 ID 直接抛 `ValueError`）双模式精确键、跨平台 `<REPO_ROOT>` 路径归一 + 4 类 PII 正则脱敏 + `response` PII 告警、`overwrite=False` 写侧守卫、`mode="replay"` 零 API Key 离线回放，以及统一归属 `browser.screenshot_mask_selectors`（`try/except` 降级）与自动动画冻结；
  5. 将 `docs/architecture.md` 度量表重构为「运行时真实指标」与「受控基准评测指标」正交双区。
- **取舍**：放弃提交易碎静态 replay 哈希进 git（测试统一用 mock client 现场 `record` 到 `tmp_path` 再 `replay`）与低性价比 `image_dhash` 索引，换取零外部依赖与零 CI 脆性；阶段 2 不篡改 `VisualStrategy` 交叉降权公式（`0.4 + 0.6 * l2`），以双阈值实测如实暴露纯图标按钮的 `0.40` 天花板留待阶段 5 校准。

### D32：SQLite WAL 并发版本迁移（1 → 2）、L1/L3 统一保守负反馈与 `fastembed` v2 / L2.5 / `--reindex`
- **决策**：
  1. **并发安全版本迁移（`user_version 1 → 2`）**：`SqliteKnowledgeStore` 切换 `isolation_level=None`，封装全类统一写事务 `_write_tx()`（显式 `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK`）彻底淘汰 `executescript()` 隐式提交；`PRAGMA journal_mode=WAL` 包短退避重试且兼容 `:memory:`；`user_version >= 2` 走零写锁快路径；仅增 `fail_count`、`last_fail_at`、`locator_kind` 3 列（将历史 `dom_fingerprint IS NULL` 归一为 `''` 对齐唯一索引与 `CaseRef`，严禁提前引入留待阶段 5 的 `frame_chain`）；
  2. **L1/L3 统一保守负反馈与单动作跨轮去重**：引入 `CaseRef` 与独立通道 `HealOutcome.reuse_id`（不污染 L1 `attempt_id=None` / `_pending={}`，且 `dry_run=True` 绝不登记）；`SceneCollector` 维护独立 `_network_errors` 流与单调错误游标（免疫 200 条普通请求滑窗挤出重试期 5xx）及 `capture_dom()`；`PersistenceHandler.handle_reuse_failure` 仅依据**重试窗口新鲜现场与针对 `ref.new_selector` 的实时诊断（接受 4 类定位故障且置信 `>= 0.7`，不复用首轮原定位器诊断）**执行 4 重门控（含 `knowledge.write_negative_feedback` / `SELFHEAL_WRITE_NEGATIVE_FEEDBACK` 开关）；检索打分双端乘 `0.7 ** fail_count`，`fail_count >= 2` 自动撤销 `is_verified`；单次成功复用 `-1` 衰减，重新完整验证写回 `add_repair` 清零 `fail_count`（保留 `is_verified`）；非链式定位在单次动作跨轮维护 `excluded_selectors` 防重复撞墙；
  3. **`fastembed` v2 与 L2.5 零样本打分**：`pyproject.toml` 新增可选依赖 `semantic = ["fastembed>=0.3"]`，`FastEmbedClient` 默认 `BAAI/bge-small-zh-v1.5`（`v2-fastembed-bge-small-zh-v1.5-sem2`），采用原生 `local_files_only=True → False` 两段加载并受 `allow_fallback` 控制（运行时降级回 `NgramEmbedding`，离线基准与 `--reindex` 禁止静默降级）；L2.5 零样本候选打分硬绑 `embedding.is_semantic=True`，默认保守门槛 `min_sim=0.80`、`min_margin=0.05`（标准 9/10、单目标冷启动 0/5 全部安全交由 LLM、冷启动全集 6 条误愈 0%），并通过 `confidence.py` 统一常量表向 `HealingRecord.calibration_key` 与 `predictions.jsonl` 透传细粒度策略子键；
  4. **WAL 分批 `--reindex` 与双条独立离线门禁**：`scripts/knowledge_admin.py` 新增 `--reindex`（事务外 200 条/批批量推理 + `BEGIN IMMEDIATE` 短事务写入 + 原生 `busy_timeout=5000` + 与配置不一致 warning）、`--prune --min-fail-count` 与失效/版本/写法统计；`scripts/offline_eval.py` 扩展 `--embedding fastembed` 并复用生产 `_zero_shot_semantic`（注入离线 `selector_validator`），验收拆分为 `reports/regression-stage3-ngram/`（零劣化）与 `docs/evidence/offline-baseline-v2-fastembed.md`（不覆盖 v1 基线）。
- **取舍**：① 保持默认 `embedding.method="ngram"` 与 L2.5 硬绑 `is_semantic=True`，确保无 `fastembed` 环境与既有 CI 100% 零回归；② **关键实测架构结论**：在中文短 UI 按钮场景下，`BAAI/bge-small-zh-v1.5` 虽把跨词同义余弦从 `ngram` 的 `0.000` 提升至 `0.655–0.721`（`立即结账↔确认支付 0.655`、`账号登入↔登录按钮 0.710`、`确认下单↔提交订单 0.721`），但同域反义按钮余弦普遍高达 `0.684–0.858`（`取消支付↔确认支付 0.684`、`退出登录↔登录按钮 0.729`、`取消订单↔提交订单 0.754`、`退出登录↔立即登录 0.792`、`关闭弹窗↔打开弹窗 0.858`）——证明轻量级双塔语义向量适合做**粗召回与高置信近同形匹配**，但**单独做自动采纳无法替代精确身份护栏（`_identity_matches`）或 LLM 语义判别**；因此宁可维持保守门槛（L2.5 `min_sim=0.80, min_margin=0.05` 让 `a1a` 落回 LLM，L3 保持 `L3_MIN_SIM=0.75` + 身份护栏）守住 0% 误愈红线，也不为踩线抓 0.655 而放宽到反义词误点区间（后续阈值精调留待阶段 5 按 `(strategy, embedding_version)` 分桶校准）；③ 保留 `strategy`（粗粒度向后兼容）与 `calibration_key`（细粒度分桶）双字段，避免破坏既有看板与统计口径。

### D33：动作前离屏视觉取证看板与白名单 LibCST 代码补丁 PR 闭环
- **决策**：
  1. **动作前内存采集 + 验证后离屏画框落盘（零 DOM 副作用）**：在 `PersistenceHandler.stage()`（新定位器刚唯一命中、尚未执行 `click()`/`fill()`）调用 `collect/collector.py` 的 `capture_element_clip()`（经中立层 `resolve_playwright_locator` 解析并按视口钳位）获取纯内存 `ElementClip`（携带 `clip_width`/`clip_height` 自动适配任意 HiDPI/DPR）；仅在 `commit_pending()` 重试成功后由 `reporting/evidence.py` 离屏绘制 1px 白 + 3px `#E53935` 红双描边框（零系统字体依赖）并经 WebP 阶梯压缩落盘（Before `<= 45KB`、After `<= 25KB`，长页面先按 `max_width=1280` 缩放再裁顶部 `1600px` 防压窄变糊）；重试失败 `discard_pending()` 直接释内存零孤儿文件；L1 复用与 `dry_run` 在动作前同步取证，`orchestrator.run()` 入口及 `except` 分支必清 `_last_failure_evidence` 防高风险页豁免串图，且高风险页豁免明确不落盘截图。
  2. **配置单一归属 + 多 `mask` 逐条降级 + 轻量化 9 列看板**：复用阶段 2 已收口的 `browser.screenshot_mask_selectors`（严禁另建 `reporting:` 段或重复遮罩键），仅在 `BrowserConfig` 补充 `evidence_screenshots` 与 `evidence_dir`（纳入 `_PATH_FIELDS`）；`screenshot_with_safe_mask()` 多遮罩整批失败时逐条剔除故障选择器并跳过 `count()==0` 控件以保留其余有效遮罩（如密码框）；`pillow>=10` 升为核心依赖且保留缺包 + `> 5MB` 原始 PNG 跳过保护；`reporting/dashboard.py` 升级为 9 列主表 + 可展开取证抽屉（「失败现场（Before 脱敏图）」「命中目标预览（动作前采集）」+ 源码归因 + 只读 `playwright show-trace` 复制），默认外链 20 条 `< 100KB`（Windows 跨盘符 `relpath` 回退 `as_uri()`），支持 `python -m selfheal.reporting.dashboard --embed-images` 单文件导出（`<= 2MB`）；CI `selfheal-dashboard` 产物同步纳入 `reports/evidence`。
  3. **白名单 LibCST 补丁与 Trace 零泄露草稿 PR**：`pyproject.toml` 新增可选依赖 `patch = ["libcst>=1.1"]`，新增 `reporting/code_patcher.py` 仅处理 `verified=True`、`confidence >= 0.80`、非内部规范前缀且通过路径穿越与 `src/selfheal/` 保护的提案；统一从目标行 `cst.Call` 出发，跨类型改写（`get_by_*` → `locator`）严格消费 `proposal["locator_spec"]`（由 `PersistenceHandler._persist()` 从 `context.locator_spec` 透传），仅白名单保留 `description` / `fallback` 并剥离语义专用参数，任何上下游定位器链修饰（`.filter`/`.nth`/`.first`/`.last`/`.and_`/`.or_`/`.locator`/`.get_by_*`/`frame_locator`）或动态/正则参数保守跳过；单模块常量经 `ScopeProvider` 与同类属性扫描统计引用数（`ref_count == 1` 就地更新、`ref_count >= 2` 默认保守跳过并在 PR 正文列单模块全部引用行号、`--patch-multi-ref` 显式改单点调用，跨模块 `import` 或动态常量一律 `imported_or_dynamic_constant` 不改调用点）；同文件多补丁降序应用防行号漂移，写盘前强制 `ast.parse` 校验失败不写盘；`scripts/propose_pr.py` 默认保持零 `selfheal` 依赖不变，新增 `--apply-patches` / `--patch-multi-ref` / `--min-confidence` / `--repo-root`（缺 `libcst` 打 `::warning::` 退回纯 Markdown），并严禁将 `trace_path` / `.zip` 附进任何提案与 PR。
- **取舍**：① 选择动作前采集而非重试后采集，避免点击触发跳转/卸载导致 After 图大面积失效；② Before 图复用已脱敏 `Scene.screenshot` 避免额外浏览器 IPC 并保住阶段 2 录放键；③ 本阶段 CI `propose-pr` 暂留默认纯 Markdown 快路径、等本地充分验证 `--apply-patches` 后再切换，同时把 CI `unit` job 升级为 `.[dev,llm,patch]` 持续运行真实 LibCST 补丁单测，配合 `sys.meta_path` 缺包降级单测双保险。

### D34：跨 `iframe` / open Shadow DOM 自愈、向量版本分桶三档校准与默认休眠 `pytest11` 插件收官
- **决策**：
  1. **跨 `iframe` 与 open Shadow DOM 自愈（`P2-1`）**：
     - 在 `contracts.py` 新增 `normalize_frame_chain`（仅以 `frame:` 开头时按 `" >> frame:"` 拆段，绝不撕裂 `div >> iframe` 组合帧选择器）与 `format_frame_chain`，并扩展 `resolve_playwright_locator(..., frame_chain=())`；`engine/healing_locator.py` 新增独立代理 `HealingFrameLocator`（支持任意嵌套 `.frame_locator()` 与帧内 `locator` / 5 个 `get_by_*`，`HealingLocator._chain()` 全程保留 `_frame_chain`/`_frame_locator`；断言须用 `page.frame_locator(...).locator(...).native`）；
     - `collect/collector.py` 新增 `resolve_real_frame`（经公开 API `fl.owner.element_handle().content_frame()` 取真实 `Frame` 并在 `finally` 释放 handle；不可达/跨域返回 `real_frame=None` 时直接跳过 `target_fl` 采集避免 30s 卡死）、`(scope, sel)` 二元组跨帧安全遮罩与跨帧 `capture_element_clip`，同时保持 `scene.url` 为宿主顶层 URL 确保高风险页豁免对页内支付 `iframe` 有效；
     - `SqliteKnowledgeStore` 升至 `SCHEMA_VERSION = 3`（`_write_tx()` 内幂等完成 `2 → 3` 补 `frame_chain TEXT DEFAULT ''`、`NULL → ''` 并将 `idx_repairs_unique` 重建为 4 列 `(original_selector, new_selector, dom_fingerprint, frame_chain)`），主 frame `repair_key` 保持旧式逐字同形、非空帧链纳入哈希且 L1 / legacy / L3（`SemanticStrategy` 直接读取 `scene.frame_chain`）与 `handle_reuse_failure` 全链路强制帧隔离，`HealingRecord.frame_chain` 记入审计并在看板详情抽屉按需展示；
     - open Shadow DOM 复用 `scope.locator(_NATIVE_SELECTOR).evaluate_all(_NATIVE_ATTRS_JS)` 原生穿透任意嵌套 `shadowRoot`（守住 `page.eval_calls == 1`），`_NATIVE_ATTRS_JS` 改用 `el.getRootNode()` 算 AccName 并标记 `Element.in_shadow=True`，`_LIVE_EL_JS` 经 `getRootNode().host` 续走 `tag_path`，`dom/compact.py` 标 `[shadow]` 并接入 `LLMDiagnoser` 使 Shadow 控件对 LLM/VLM/诊断器全可见，`selector_builder` 与 `FixGenerator` 对 `in_shadow=True` 严格禁用 XPath（`is_xpath_selector`）。
  2. **按向量版本分桶的三档防过拟合置信度校准（`P2-3`）**：
     - 新增纯 `numpy` + 标准库脚本 `scripts/calibrate_confidence.py`（零 `scipy` / `scikit-learn` 重依赖）并同步 `scripts/label_eval_cases.py` 优先读取 `calibration_key` 对齐 7 个 `CALIBRATION_KEYS`；严格按 `(calibration_key, embedding_version)` 分桶（`CalibrationConfig` 拒绝空向量版本桶键如 `"semantic_l3@"`），实施三档防过拟合门控：`<50` 强制 `uncalibrated`（恒等）、`50–199` 仅 1 参数凸 Temperature、`>=200` 分层 5-Fold CV 对比带正斜率单调性守卫（`a > 0` + L2 `1e-3`）的 Platt 与同 `x` 先加权合并的 PAVA Isotonic（自然钳位 `[iso_y[0], iso_y[-1]]`），复杂校准须同时满足 `cv_ece_gain >= 0.01` 且 `max_fold_ece_degradation <= 0.02` 否则保守回退；
     - 运行时 `HealingConfig.calibration`（默认 `enabled=False` 零回归）仅保留全局 `prob_threshold` / `prob_early_accept`（与既有 `accept_threshold()` / `early_accept_for()` 原始分门槛双轨并存）；`FixGenerator` 实施互斥双通道择优（已校准主通道必优于未校准降级通道，`RepairCandidate` 保留 `raw_confidence` 供 `PersistenceHandler` 核验原分杜绝 `uncalibrated_prob_cap` 错杀，且仅当剩余下游策略链存在已校准桶时才抑制未校准候选的早接受短路，防止白烧 LLM/VLM 成本）。
  3. **默认休眠式 `pytest11` 插件交付（`P2-2`）**：
     - `pyproject.toml` 注册 `[project.entry-points."pytest11"] auto_ai_selfheal = "selfheal.plugin.pytest_plugin"`，`plugin/__init__.py` 改为 PEP 562 懒 `__getattr__`，`pytest_plugin.py` 顶层仅允许标准库与 `pytest`（严禁导入重包与 `selfheal.{config,engine,collect,agent,knowledge,llm,reporting}`）；
     - 激活只认显式 `--selfheal`（`is_plugin_active` 零文件 I/O、零 YAML 导入），`--selfheal-config` 仅作激活态路径覆写且缺失/非法直抛 `pytest.UsageError`；正式 CLI 统一 `--selfheal-*` 前缀，旧别名 `--no-selfheal` / `--trace-healing` / `--no-trace-healing` 经 `config.issue_config_time_warning` 发 `DeprecationWarning`；显式 `--selfheal` 非 worker 非 `--collect-only` 启动时仅按严格正则 `^ev-[0-9a-f]{12}-(before|after)\.(webp|png|jpg|gif)$` 清理旧取证图；公开夹具收敛为 `selfheal_settings` 与 `healing_page`（休眠态返零重依赖轻量透传代理 `_PassthroughPage` 且不覆写 `pytest-playwright` 的 `page`）；本仓 `tests/conftest.py` 保留自身 `dry_run` 基线守卫、票多星夹具与显式报告汇总（经 `config._selfheal_reports_finalized` 去重），保证既有不传 `--selfheal` 的 `pytest -m "e2e ..."` 零变化；以 `pytester.runpytest_subprocess` 在干净子进程实测真实 `pytest11` 自动发现与休眠零重导入。
- **取舍**：① 纯 `numpy` 手写凸 Temperature / 阻尼牛顿 Platt / PAVA Isotonic 仅约百余行且透明可控，换取零 `scikit-learn`（~150MB）重依赖；② 外部插件与本仓 `tests/conftest.py` 显式职责解耦，既守住外部工程“零侵入休眠”，又不破坏本仓既有 CI 与开发命令；③ 对当前真实离线数据集（每桶 `<50` 样本）诚实报告 `uncalibrated`，三档数学门控由确定性单测完整锁死，绝不拿小样本虚构校准参数。

### D35：全链路安全/并发/风控深度加固与统一打包 CLI（`selfheal`）收口
- **决策**：
  1. **风控与 Playwright 代理一致性加固**：`_resolve_uncertain` 对 `high_risk_page_excluded` / `dry_run` 强制抛错禁止回退 `fallback`，前置 `PopupGuard` 对豁免页与 `dry_run` 同步跳过；`resolve_playwright_locator` 在 CSS/XPath 根与 `op == "locator"` 剥离 `"has"`/`"has_not"` 占位符 `"*"` 并保留 `filter(visible=...)`/`nth(index=...)`；补齐 7 个语义入口（新增 `get_by_alt_text` / `get_by_title`）、`HealingPage.native`、`_PassthroughPage.close()` 无副作用与 `HealingFrameLocator` 的 `first`/`last`/`nth`；Round 2 修叶隔离根容器 `fallback`。
  2. **并发原子化、防穿越与脱敏加固**：`SqliteKnowledgeStore` 支持 `file:` URI（`uri=True`）、迁移先删旧索引再 NULL 归一、双端 `find_semantic` 过滤 `NaN/Inf` 并向量化、`ON CONFLICT` 保留非空索引字段且 L3 同 4 元组复用跳过 `add_repair`；`CircuitBreaker` 以 `is_probe` 隔离非探针迟到结果防破坏在飞探针；`ReplayStore.save(overwrite=False)` 改临时文件 + `os.link` 原子发布并修复 JSON 引号键与裸 JWT 脱敏；`FastEmbedClient` 启用进程级缓存防逐用例冷加载百 MB 模型；`dashboard.py` 对绝对路径执行 `.resolve()` 防穿越并拦截 `javascript:`/UNC 方案、前端 O(N) 索引检索与排序/暗色模式；`evidence.py` 拦截 `DecompressionBombError` 与非法 `evidence_id`；`code_patcher.py` 修复多补丁顺序 `line_shifts` 坐标变换、解包赋值 `Element`/`StarredElement` 与类常量 `if`/`try`/默认参数/子类篡改检测；`knowledge_admin.py` `BEGIN IMMEDIATE` + 二次 SQL 守卫，`propose_pr.py` 独立分支 `--only` 提交与 `--body-file -`，`notify.py` 脱敏路径型 Webhook Secret 并支持钉钉加签。
  3. **策略与诊断精度加固**：`Diagnoser` 识别 Playwright 确定性运行期特征（`covered`/`not_visible`/`not_interactive`）并过滤语法关键字，激活生产环境保守负反馈门控 4 分支 C；`HeuristicStrategy` 补齐中英文反义极性冲突守卫与惰性唯一性回退门槛（`>= 0.50`）；`SemanticStrategy` L3 改为多命中遍历、L2.5 防止非交互包装容器自杀原生按钮；校准双通道仅在下游策略实际可运行时抑制早接受。
  4. **统一打包 CLI 与工程守卫升级**：新增顶层零重库导入的 `src/selfheal/cli.py` 并在 `pyproject.toml` 注册 `[project.scripts] selfheal = "selfheal.cli:main"`（`doctor`/`dashboard`/`brief`/`kb`/`patch`，完全基于包内模块不依赖未入包的 `scripts/`），补齐 PEP 621 元数据、`all` 聚合 extra 与 `.gitattributes`；`test_layering.py` 补齐 `level >= 2` 跨层相对导入解析、`agent/` 守卫与 `reporting/` 按文件精细收敛；Ruff 门禁扩展启用 `PIE`/`C4`/`PERF`/`TRY203`/`TRY400`/`PLW1510`/`PLW0108`/`RUF012`。
- **取舍**：① `selfheal` CLI 在包内独立承载核心运维子命令而不 `import scripts.*`，换取外部工程 `pip install auto-ai-self-heal` 后开箱即用，同时保留仓内 `scripts/propose_pr.py`（默认零 `selfheal` 依赖）与基准脚本兼容既有 CI 工作流；② `HeuristicStrategy` 跳过静态重复仅在次优唯一候选 `>= 0.50` 时切换，避免无相关唯一候选时错退到低分无关控件污染人审建议。
