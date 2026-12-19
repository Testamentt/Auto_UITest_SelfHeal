# AutoAiSelfHeal 阶段 3 详细设计方案（v2.1 定稿：`P1-1` WAL 版本迁移与保守负反馈 + `P1-2` `fastembed` v2、L2.5 与 `--reindex`）

> **版本状态**：v2.1（最终定稿，已留档至 `docs/stage3-design.md` 并进入编码实施）  
> **上游依据**：`docs/roadmap.md`（v4.1 定稿）阶段 3 规划 + 阶段 1 `locator_kind` DTO + 阶段 2 离线结构化快照集（`v1-ngram-512-sem2` 基线）  
> **基准仓库**：`e:\Project\AutoAiSelfHeal`

---

## 0. 审阅修订摘要（v1.0 → v2.1 定稿）

| 编号 | 分类 | 审阅发现的问题 / 冗余 | 定稿改法 |
| :---: | :---: | --- | --- |
| **R1** | 隐患 1（高危） | `handle_reuse_failure` 复用首轮旧 `context.scene` 与原定位器诊断，且普通 200 条请求滑窗可能挤掉重试窗口内的 5xx | `SceneCollector` 维护**独立的 `_network_errors` 列表与独立错误游标**（彻底免疫 200 条普通请求滑窗挤出 5xx）及 `capture_dom()`；`report_reuse_failure` 基于**重试窗口独立错误流 + 实时页面/DOM + 针对 `ref.new_selector` 的新鲜实时诊断（接受 4 类定位故障且置信 `>= 0.7`，传真实 `page.url`）**独立裁决，删除诊断注入旁路 |
| **R2** | 隐患 2（高危） | 两轮自愈中首轮高分复用失败后，次轮可能重复命中同一条刚失利记录白烧轮次 | `HealingLocator` 在单次动作跨轮维护 `excluded_selectors: set[str]` 并透传至 `HealingContext`；`lookup_knowledge`、`_select_candidates`、L3（查 `k=1+len(excluded)` 跳过已失败项）、L2.5、LLM 统一跳过本动作已失败定位器 |
| **R3** | 隐患 3（高危） | `bge-small-zh-v1.5` 中文短文本存在各向异性聚集风险；L2.5 丢失策略子键且与 `predictions.jsonl` 值域未收口 | ① `ZeroShotSemanticConfig` 新增 `min_margin: float = 0.05`（top1−top2 间隔保护），`min_sim` 暂设 `0.75` 并在安装真实 `bge-small-zh-v1.5` 后按 30 条样本（重点 `a2`/`b3`）实测标定；② 在 `confidence.py` 统一收口 `calibration_key` 常量表（`knowledge_l1` / `knowledge_legacy` / `heuristic` / `semantic_l25` / `semantic_l3` / `semantic_llm` / `visual`），供 `RepairCandidate` / `HealOutcome` / `HealingRecord` 与 `offline_eval.py` 共用 |
| **R4** | 隐患 4（中危） | `isolation_level=None` 会让旧写块退化为 autocommit；多进程首次切 WAL 需独占锁且 `:memory:` 返回 `"memory"`；旧库 `NULL` 指纹需与唯一索引对齐 | `SqliteKnowledgeStore` 封装 `_write_tx()`（显式 `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK`）替换全类写块；`PRAGMA journal_mode = WAL` 包短退避重试且不对 `:memory:` 强断言返回 `"wal"`；迁移期将历史 `dom_fingerprint IS NULL` 归一为 `''` 与 `idx_repairs_unique` 及 `CaseRef` 的 `COALESCE(dom_fingerprint, '')` 严格对齐 |
| **R5** | 隐患 5（中危） | `add_repair` 无条件死保 `fail_count`，会让重新完整自愈并验证通过的案例永久带病 | `add_repair` 的 `DO UPDATE`（内存与 SQLite 双端对称）将 `fail_count` 重置为 `0`、`last_fail_at = NULL`，清晰区分「单次复用成功 `-1` 衰减」与「重新完整验证通过清零」（`is_verified` 仍保留原值） |
| **R6** | 简化与防呆 | 手写 `has_local_fastembed_cache()`、`ZeroShotSemanticConfig.early_accept_sim`、诊断注入旁路与 `--reindex` 应用层 `max_lock_retries` 均冗余 | 改用原生 `TextEmbedding(..., local_files_only=True → False)` 两段加载；删 `early_accept_sim` 并由 `FixGenerator` / `offline_eval.py` 统一显式注入 `selector_validator`；删诊断注入旁路；`capture_retry_dom()` 更名为 `capture_dom()`；`--reindex` 仅依赖 `PRAGMA busy_timeout = 5000`，`--apply` 与 `settings.embedding.method` 不一致时打 warning；`--stats` 顺手展示最近 `last_fail_at` |
| **R7** | 待定项确认 | 3 处待定项确认结果已定稿 | ① 选 **选项 A**：本机 `pip install -e ".[semantic]"` 跑真模型 `BAAI/bge-small-zh-v1.5` 与实测标定，单测保留 mock 保障无网 CI；② `zero_shot_semantic.enabled = True`（硬绑 `is_semantic=True`）；③ 采用独立 `HealOutcome.reuse_id` 通道，且 **`dry_run=True` 严禁登记 `_reuse_refs`** |

---

## 1. 目标、边界与不变量

### 1.1 阶段目标
打通知识库从「只进不退 + 字面 n-gram 向量」到「并发安全演进 + 自动淘汰坏经验 + 深度语义检索」的跃迁：

1. **SQLite 并发安全版本迁移（`user_version 1 → 2`）**：`PRAGMA journal_mode=WAL`（带首次切换锁重试，兼容 `:memory:`）+ 统一 `_write_tx()` 显式 `BEGIN IMMEDIATE` 事务 + `PRAGMA user_version` 双重检查 + `PRAGMA table_info` 幂等列校验替换原有 `executescript()` 路径；只增 3 列 `fail_count`、`last_fail_at`、`locator_kind`。
2. **L1 / L3 统一保守负反馈与正向恢复**：L1（含 legacy）复用与 L3 语义检索复用重试失败均进入同一 `handle_reuse_failure(...)` 裁决路径（带 `knowledge.write_negative_feedback` 开关 + 重试窗口新鲜现场 4 重保守门槛，宁漏勿错）；单次动作跨轮去重（`excluded_selectors`）防二次撞墙；单次成功复用触发 `fail_count = max(0, fail_count - 1)`，重新完整验证写回 `add_repair` 清零 `fail_count = 0`；`fail_count >= 2` 自动撤销 `is_verified`；检索打分乘 `(0.7 ** fail_count)` 权重衰减。
3. **`fastembed` 本地 ONNX v2 + 断网降级**：`pyproject.toml` 新增 `semantic = ["fastembed>=0.3"]`，落地 `FastEmbedClient`（默认 `BAAI/bge-small-zh-v1.5`，批量推理 `embed_many`，原生 `local_files_only=True → False` 两段加载），缺包/断网无缓存/加载失败按 `allow_fallback` 安全降级回 `NgramEmbedding`。
4. **L2.5 零样本候选打分**：仅在真实语义向量后端（`embedding.is_semantic is True`）下启用，位于 L3 知识复用之后、L3 LLM 之前，带 `min_sim` + `min_margin` 双重防误截胡保护，并透传 `calibration_key="semantic_l25"` 供审计与阶段 5 分桶校准。
5. **WAL 并发安全 `--reindex` 与双条独立回归门禁**：`scripts/knowledge_admin.py --reindex` 按「事务外 200 条/批计算向量 + `BEGIN IMMEDIATE` 短事务写入 + `busy_timeout=5000` 冲突重试」升级历史向量；验收严格拆分 `reports/regression-stage3-ngram/`（验证零劣化）与 `reports/baseline-v2-fastembed/`（真模型实测，严禁覆盖 `docs/evidence/offline-baseline-v1-ngram.md`）。

### 1.2 硬边界（阶段 3 明确不做）
- **严禁提前引入 `frame_chain` 数据库列**：`user_version 1 → 2` 只加 `fail_count`、`last_fail_at`、`locator_kind` 3 列，`frame_chain` 严格留待阶段 5 `user_version 2 → 3`。
- **不改现有默认向量方法**：`embedding.method` 默认值保持 `"ngram"`；`L2.5` 硬绑 `embedding.is_semantic is True`，默认 `ngram` 路径行为 100% 零变动。
- **不破坏既有单测契约**：
  - 保留 `tests/unit/test_persist_after_verify.py::test_l1_cached_path_not_staged`（L1 复用 `attempt_id is None`、不进 `_pending`）；
  - 保留 `tests/unit/test_knowledge_sqlite.py` 中 `MigrationReport`、`last_migration_report` 与 `INFO/WARNING` 审计日志契约；
  - `tests/unit/test_config_strict.py::test_embedding_fastembed_rejected_until_implemented` 随 `fastembed` 正式解锁同步更新为接受 `"fastembed"`、继续拒绝拼错值。
- **分层铁律零违规**（`tests/unit/test_layering.py`）：
  - `engine/healing_locator.py` 仅经鸭子类型 `getattr(self._orch, ...)` 回调 `confirm_reuse_success` / `report_reuse_failure`，严禁 import `agent`/`knowledge`/`reporting`；
  - `collect/collector.py` 仅依赖 `contracts.py`、`dom/`、`config.py`。

---

## 2. 源码核查识别的 4 处关键架构衔接点

| 编号 | 现行源码事实 | 隐性坑点 | 阶段 3 定稿方案 |
| :---: | --- | --- | --- |
| **S1** | `sqlite_store.py:262` 使用 `conn.executescript(_SCHEMA)` 与默认隐式事务 | `executescript()` 执行前发隐式 `COMMIT` 破坏锁；切 `isolation_level=None` 后旧 `with self._conn:` 会退化为 autocommit；多进程首次切 WAL 可能锁冲突 | 全部 DDL 改为逐条 `conn.execute(...)` 置于显式 `BEGIN IMMEDIATE`；封装 `_write_tx()` 统一替换全类全部写方法；`_enable_wal_mode()` 包短退避重试且兼容 `:memory:`；`user_version >= 2` 走零写锁快路径 |
| **S2** | `test_persist_after_verify.py:145` 锁定 L1 `attempt_id is None` 且 `_pending == {}`；legacy 案例 `repair_key` 可为 `None` | 塞进 `_pending` 会炸旧单测；仅按 `repair_key` 追踪会漏掉 legacy 案例 | 新增不可变 `CaseRef(original_selector, new_selector, dom_fingerprint, repair_key)` 按 upsert 唯一键定位行；`HealOutcome` 新增独立 `reuse_id: str \| None = None`，`PersistenceHandler._reuse_refs`（上限 64，`dry_run=True` 不登记）统一追踪 L1/legacy 与 L3 复用 |
| **S3** | `SceneCollector._network_logs` 仅有 200 条滑窗且未监听 `requestfailed` | 首轮快照 `scene.network_errors` 抓不到重试窗口 5xx；重试期内超过 200 条普通请求会把前段的 5xx 挤出滑窗导致漏判 | `NETWORK_EVENTS` 增加 `"requestfailed"`；维护**独立的 `_network_errors` 列表与错误游标**（`network_error_cursor()` / `network_errors_since(cursor)`）与轻量 `capture_dom()`；`Scene.network_errors` 复用同一错误判定函数 |
| **S4** | 运行时需要缺包/断网安全降级 `ngram`，而离线基准与 `--reindex` 严禁静默降级 | 若不区分场景，`--embedding fastembed` 可能静默产出假的 `ngram` 基线 | `get_embedding_for_settings(..., allow_fallback=True)` 运行时默认降级并记 `warning`；`offline_eval.py --embedding fastembed` 与 `knowledge_admin.py --reindex --embedding fastembed` 显式传 `allow_fallback=False`，未就绪直接中止并提示 `pip install -e ".[semantic]"` |

---

## 3. 模块详细设计

### 3.1 模块 A：SQLite WAL 并发安全迁移（`user_version 1 → 2`）与双端 Schema 对齐

#### A.1 数据模型与后端契约（`knowledge/schema.py`、`knowledge/base.py`、`knowledge/store.py`、`knowledge/sqlite_store.py`）
1. **`RepairCase`（`src/selfheal/knowledge/schema.py`）** 新增 3 个带默认值字段：
   ```python
   fail_count: int = 0
   last_fail_at: str | None = None
   locator_kind: str = "css"
   ```
2. **新增 `CaseRef`（`src/selfheal/knowledge/schema.py`）**：
   ```python
   @dataclass(frozen=True)
   class CaseRef:
       """知识库单条修复案例的唯一引用（对齐 upsert 唯一键，覆盖 repair_key 为 None 的 legacy 行）。"""
       original_selector: str
       new_selector: str
       dom_fingerprint: str | None = None
       repair_key: str | None = None

       @classmethod
       def from_case(cls, case: RepairCase) -> CaseRef:
           return cls(
               original_selector=case.original_selector,
               new_selector=case.new_selector,
               dom_fingerprint=case.dom_fingerprint or None,
               repair_key=case.repair_key,
           )
   ```
3. **`KnowledgeBackend` Protocol（`src/selfheal/knowledge/base.py`）** 新增 2 个对称方法（内存与 SQLite 双端逐值对齐）：
   - `record_reuse_failure(self, ref: CaseRef) -> RepairCase | None`：
     - 按 `(original_selector, new_selector, COALESCE(dom_fingerprint, ''))` 定位行；
     - `fail_count = COALESCE(fail_count, 0) + 1`、`last_fail_at = utc_now_iso()`；
     - 若新 `fail_count >= 2`：自动置 **`is_verified = False`**（SQLite 写 `0`）；
     - 返回更新后的 `RepairCase`（未命中返回 `None`）。
   - `record_reuse_success(self, ref: CaseRef) -> RepairCase | None`：
     - 按同一 upsert 键定位行；
     - **`fail_count = max(0, COALESCE(fail_count, 0) - 1)`**（单次复用成功温和 `-1` 衰减恢复，不重复修改 `hit_count`）；
     - 返回更新后的 `RepairCase`（未命中返回 `None`）。
   - **`add_repair` 重新验证清零语义（R5）**：
     - 同一修复再次经完整自愈闭环并过活体重试验证写回 `add_repair` 时，`DO UPDATE`（及内存端 upsert）将 **`fail_count = 0`、`last_fail_at = NULL`**、更新 `locator_kind = excluded.locator_kind`；
     - **`is_verified`、`hit_count`、`last_hit_at`、`created_at` 仍保持原值**：若此前因 `fail_count >= 2` 已撤销 `is_verified`，清零 `fail_count` 会立即恢复其有效置信度与检索权重，但人工审核标记 `is_verified` 不越权自动置 `True`（仍需人审）；若本来就是 `is_verified=True` 且未撤权，则继续保留。

#### A.2 事务化 `user_version 1 → 2` 迁移与统一 `_write_tx()`（`src/selfheal/knowledge/sqlite_store.py`）
- 定义常量 `SCHEMA_VERSION = 2`；拆分为逐条语句元组 `_TABLE_DDL` 与 `_INDEX_DDL`（完全废除 `executescript()`）；`_REPAIR_COLUMNS` 严格包含且仅包含阶段 3 的 3 列（`fail_count`、`last_fail_at`、`locator_kind`，**不含 `frame_chain`**）。
- **WAL 启用重试 `_enable_wal_mode(conn, path)`（R4）**：
  - 事务外先设 `PRAGMA busy_timeout = 30000`；
  - 执行 `PRAGMA journal_mode = WAL` 包短退避重试（最多 5 次、指数/微随机退避 `0.02s..0.2s`），捕获首次由 `DELETE` 切 `WAL` 的短暂 `locked`/`busy`；
  - 不对 `:memory:`（或 `mode=memory`）强断言返回 `"wal"`（SQLite 内存库恒返回 `"memory"`）。
- **统一写事务上下文 `@contextmanager def _write_tx(self)`（R4）**：
  ```python
  @contextmanager
  def _write_tx(self):
      self._conn.execute("BEGIN IMMEDIATE")
      try:
          yield
      except Exception:
          if self._conn.in_transaction:
              self._conn.execute("ROLLBACK")
          raise
      else:
          if self._conn.in_transaction:
              self._conn.execute("COMMIT")
  ```
  全类**全部写路径**统一改走 `with self._write_tx():`：`__init__` 迁移、`add_repair`、`add_popup`、`bump_hit`、`set_verified`、`record_reuse_failure`、`record_reuse_success`，消除 `isolation_level=None` 下任何隐式 autocommit 漏洞。
- **`__init__(self, path: str)` 迁移快慢路径**：
  1. `sqlite3.connect(path, timeout=30, isolation_level=None)` + `row_factory = sqlite3.Row` + `_enable_wal_mode(...)`；
  2. **零写锁快路径**：读 `PRAGMA user_version`，若 `>= SCHEMA_VERSION` 直接置 `self.last_migration_report = MigrationReport([], [])` 返回，不拿写锁；
  3. **单事务双重检查迁移**：进入 `with self._write_tx():` → 再次读 `PRAGMA user_version` → 若仍 `< SCHEMA_VERSION`，依次逐条执行 `_TABLE_DDL`、`_migrate_legacy_tables(self._conn)`（`PRAGMA table_info` 幂等补列）、`_dedupe_legacy_rows(self._conn)`、将历史 `dom_fingerprint IS NULL` 归一为 `''`（与 `idx_repairs_unique` 及 `CaseRef` 的 `COALESCE(dom_fingerprint, '')` 对齐）、`self._ensure_unique_popup_index()`、逐条 `_INDEX_DDL`、`PRAGMA user_version = 2` → 提交；
  4. 完整保留既有 `last_migration_report` 与 `INFO/WARNING` 审计日志契约；`_row_to_repair` 读侧对 NULL 归一：`fail_count = max(0, int(row["fail_count"] or 0))`、`last_fail_at = _normalize_utc_iso(...)`、`locator_kind = row["locator_kind"] or "css"`。

#### A.3 检索打分衰减权重 `(0.7 ** fail_count)`（双端同口径）
- 公共函数 `fail_decay_weight(fail_count: int) -> float`（`src/selfheal/knowledge/base.py`）：`return 0.7 ** max(0, int(fail_count or 0))`。
- **L3（`find_semantic`）**：
  - `effective_sim = float(raw_sims[idx]) * fail_decay_weight(case.fail_count)`；
  - 按 `effective_sim` 降序排序并执行 `effective_sim >= threshold` 过滤，返回 `(case, effective_sim)`（双端逐值一致）。
- **L1（`find_by_repair_key` & `FixGenerator.lookup_knowledge`）**：
  - `find_by_repair_key` 排序键升级为：`(is_verified DESC, COALESCE(fail_count, 0) ASC, COALESCE(hit_count, 0) DESC, rowid DESC)`（双端一致）；
  - `FixGenerator.lookup_knowledge` 以有效置信度 `effective_conf = conf * fail_decay_weight(case.fail_count)` 对齐 `accept_threshold(...)`（例：`0.9 * 0.7^2 = 0.441 < 0.6`，连败 2 次的 L1 案例自动退出短路）。

---

### 3.2 模块 B：L1 / L3 统一保守负反馈、新鲜重试现场与跨轮去重

#### B.1 配置与单调网络异常游标
1. **`KnowledgeConfig`（`src/selfheal/config.py`）** 新增：
   ```python
   write_negative_feedback: bool = True  # 不稳定 CI 可设 false 或 SELFHEAL_WRITE_NEGATIVE_FEEDBACK=false
   ```
   提供纯函数 `should_write_negative_feedback(cfg: KnowledgeConfig) -> bool`：优先读取环境变量 `SELFHEAL_WRITE_NEGATIVE_FEEDBACK`（`true/1/yes/false/0/no`，非法值抛 `ValueError`），未设置则取 `cfg.write_negative_feedback`。
2. **`Scene` & `SceneCollector`（`src/selfheal/collect/collector.py`）（R1）**：
   - 公共辅助函数 `_is_network_error(entry: dict) -> bool` / `_filter_network_errors(logs: Sequence[dict]) -> list[dict]`：匹配 `type == "requestfailed"` 或（`type == "response"` 且整型 `status >= 500` 或 `status == 0`）；
   - `NETWORK_EVENTS = ("request", "response", "requestfailed")`，`_on_request_failed(req)` best-effort 记录 `{"type": "requestfailed", "url": ..., "method": ..., "failure": ...}`；
   - **独立错误列表与单调错误游标**：`self._network_errors: list[dict] = []`（上限 200，仅存错误事件，彻底免疫 200 条普通请求滑窗挤出重试期内的 5xx）+ `self._network_error_seq: int = 0`；
   - 暴露 3 个轻量公共接口（`ContextAssembler` 同名透传）：
     - `network_error_cursor() -> int`：返回当前 `_network_error_seq`；
     - `network_errors_since(cursor: int) -> list[dict]`：计算 `delta = max(0, self._network_error_seq - cursor)`，取 `_network_errors[-min(delta, len(_network_errors)):]`；
     - `capture_dom() -> str | None`：轻量采集当前页面 DOM（不触发全页截图与 inline trace）；
   - `Scene.network_errors`（`@property`）复用 `_filter_network_errors(self.network_logs)`。

#### B.2 统一 L1 & L3 复用追踪链路 + 跨轮去重（R1 + R2 + R3 + R8）
1. **中立契约与策略 DTO 扩展**：
   - `contracts.py::HealOutcome` 新增：
     - `reuse_id: str | None = None`
     - `calibration_key: str | None = None`
   - `reporting/hooks.py::HealingRecord` 新增：`calibration_key: str | None = None`（默认 `None`，不破坏既有构造与聚合口径，使审计记录精准区分 `semantic_l25` / `semantic_l3` / `semantic_llm`）。
   - `agent/strategies/base.py::RepairCandidate` 新增：
     - `reused_case: Any = None`、`reused_source: str | None = None`
     - `calibration_key: str | None = None`
   - `agent/context.py::HealingContext` 新增：`excluded_selectors: frozenset[str] = frozenset()`；`FixProposal` 新增 `reused_case: Any = None`、`reused_source: str | None = None`。
2. **复用来源登记（`dry_run=True` 严禁登记！）**：
   - **L1 / legacy**：`FixGenerator.lookup_knowledge` 返回 `(outcome, case_ref, source)`（保留旧 `_lookup_knowledge` 仅返 `outcome` 兼容单测），设置 `outcome.calibration_key = f"knowledge_{source}"`；`PersistenceHandler.resolve` 保持 `attempt_id = None`、不进 `_pending`，调用 `_register_reuse(...)` 记录 `_ReuseEntry(ref, source, element_context, network_cursor)` 并写入 `outcome.reuse_id`。
   - **L3**：`SemanticStrategy._knowledge_semantic` 产出的 `RepairCandidate` 携带 `reused_case=CaseRef.from_case(case)`、`reused_source="l3"`、`calibration_key="semantic_l3"`；`PersistenceHandler.resolve` 在 `not dry_run` 时既 `stage()` 生成 `attempt_id`，也调用 `_register_reuse(...)` 生成 `outcome.reuse_id`（**`dry_run=True` 分支直接返回建议，绝不登记 `_reuse_refs`**）。
3. **跨轮去重防止二次撞墙（R2）**：
   - `HealingLocator._run_action_with_healing` 在单次动作局部维护 `excluded_selectors: set[str] = set()`；
   - 首轮重试失败时（无论超时还是 strict-mode 等非超时异常）：
     1. 若 `outcome.reuse_id` 非空，先鸭子类型回调 `report_reuse_failure(outcome.reuse_id, failure=FailureContext(type(retry_exc).__name__, str(retry_exc)))`；
     2. 丢弃暂存 `_discard_last_pending()`；
     3. 若超时且进入次轮：把 `stale_outcome.new_selector` 加入 `excluded_selectors` 并传入次轮 `_heal_and_resolve(..., excluded_selectors=frozenset(excluded_selectors))`（透传给 `orchestrator.run(..., excluded_selectors=...)`，仅在非空且 `supports_attribution_kwargs` 时传参以兼容旧单测替身）；
   - 次轮重试失败（`action_exc`）同样在 `_discard_last_pending()` 前回调 `report_reuse_failure(...)`（覆盖次轮 L3 复用失败场景！）；
   - 重试成功（`_commit_success`）：除 `commit_pending(attempt_id)` 外，若 `outcome.reuse_id` 非空，鸭子类型回调 `confirm_reuse_success(outcome.reuse_id)` → `knowledge.record_reuse_success(ref)` 执行 `fail_count = max(0, fail_count - 1)`（消费后即删，幂等）；
   - 消费侧过滤：`FixGenerator.lookup_knowledge`、`_select_candidates`、`SemanticStrategy._knowledge_semantic`（`find_semantic(..., k=max(1, 1 + len(excluded_selectors)))` 跳过已排除项）、`_zero_shot_semantic`、`_llm_semantic`（从 `real_selectors` 剔除）全线跳过 `context.excluded_selectors`。
4. **保守负反馈新鲜现场裁决 `PersistenceHandler.handle_reuse_failure(...)`（R1，无诊断注入旁路）**：
   - 绝不使用首轮 `context.scene` 或首轮原定位器的诊断结果！调用 `orchestrator.report_reuse_failure(reuse_id, failure=...)` 时，先从 `self._assembler` 现场采集 `RetryFailureEvidence`：
     - `retry_network_errors = self._assembler.network_errors_since(entry.network_error_cursor)`（重试窗口内新增的 5xx / `requestfailed` / `status==0`，独立错误流不受普通请求滑窗挤压）；
     - `live_dom = self._assembler.capture_dom()`（无 page 时为 `None`）；
     - `live_url = getattr(self._page, "url", "")`（best-effort 安全获取真实 URL）；
     - `selector_unique = selector_exists(self._page, entry.ref.new_selector)`（仅当 `self._page is not None` 时采样，否则 `None`）。
   - 返回结构化 `ReuseFeedbackResult(recorded: bool, reason: str, source: str, fail_count: int | None = None, verified_revoked: bool = False)`，**4 重门控全部满足才递增 `fail_count`**：
     1. **环境回写开关**：`should_write_negative_feedback(settings.knowledge)` 为 `True`（否则 `disabled_by_config`）；
     2. **重试现场上下文完整**：`entry.element_context is not None and not entry.element_context.is_empty`，且 `bool(live_dom)` 为真（否则 `incomplete_context`）；
     3. **重试窗口无网络/后端故障**：`not retry_network_errors`（重试期间发生 5xx / 断连 / 超时一律豁免，`network_error_present`）；
     4. **针对复用定位器 `ref.new_selector` 的新鲜定位类故障判定**：
        - **情况 A（strict-mode 多命中）**：`failure.message` 含 `"strict mode violation"` 或 `"resolved to "` → 通过（`locator_strict_mode`）；
        - **情况 B（实时页面复查失效）**：`selector_unique is False`（即 `self._page is not None` 且 `ref.new_selector` 在当前实时 DOM 不存在或非唯一）→ 通过（`selector_not_unique`）；
        - **情况 C（统一实时诊断，无旁路注入）**：使用 `self._rule_diagnoser.diagnose(Scene(url=live_url, dom_snapshot=live_dom), ref.new_selector, failure)` 对 **`ref.new_selector`**（非原定位器！）做新鲜实时诊断，接受 4 类定位故障集合 `{"not_found", "covered", "not_visible", "not_interactive"}`（规则式返回置信映射 `0.85 >= 0.7`，`unknown` / `timeout` 为 `0.0` 不满足）→ 通过（`fresh_locator_diagnosis`）；单测通过 mock `Diagnoser.diagnose` 覆盖 4 类归因，生产签名不保留额外诊断注入旁路；
        - 其余一律豁免（如 `ref.new_selector` 在当前页面仍唯一存在却超时、或新鲜诊断为 `"unknown"` / `"timeout"` → `ambiguous_or_non_locator_failure`）。
   - 同时 `PersistenceHandler._persist()` 正式将 `locator_kind` 写入 `RepairCase.locator_kind`，并在 `HealingRecord` 落盘统一常量值域的 `calibration_key`。

---

### 3.3 模块 C：`fastembed` 本地 ONNX v2、L2.5 零样本打分与 WAL `--reindex`

#### C.1 依赖与配置（`pyproject.toml`、`src/selfheal/config.py`、`config/settings.example.yaml`）
1. **`pyproject.toml`**：`[project.optional-dependencies]` 新增：
   ```toml
   semantic = [
       "fastembed>=0.3",
   ]
   ```
2. **`src/selfheal/config.py`**：
   - `_IMPLEMENTED_EMBEDDING_METHODS = frozenset({"ngram", "fastembed"})`；
   - `EmbeddingConfig` 新增：
     - `model_name: str = "BAAI/bge-small-zh-v1.5"`
     - `cache_dir: str | None = None`（相对路径随 `_PATH_FIELDS` 解析至 `PROJECT_ROOT`，`None` 走 fastembed 默认目录）
     - `local_files_only: bool = False`（离线 CI 显式置 `True` 强制零联网）
   - 新增瘦身版 `ZeroShotSemanticConfig(_StrictModel)`（**R7：删除冗余 `early_accept_sim`**，仅保留 3 字段），挂于 `HealingConfig.zero_shot_semantic`：
     - `enabled: bool = True`（硬绑 `embedding.is_semantic is True`，默认 `ngram` 零行为变化）
     - `min_sim: float = Field(default=0.80, ge=0.0, le=1.0)`（基于真实 `BAAI/bge-small-zh-v1.5` 同义 `0.655–0.721` vs 反义 `0.684–0.792` 实测收紧为保守值 `0.80`：守住反义按钮误点防线，宁可让 `a1a` `0.655` 落回 LLM 判别，误愈 `0%`）
     - `min_margin: float = Field(default=0.05, ge=0.0, le=1.0)`（top1 − top2 最小余弦间隔保护；页内仅 1 个带文本候选时自动豁免间隔检查）

#### C.2 `FastEmbedClient` 与原生两段加载降级（`src/selfheal/llm/embedding.py`）（R6）
1. **`EmbeddingClient` 基类扩展**：
   - 类属性 `is_semantic: bool = False`（`NgramEmbedding.is_semantic = False`、`FastEmbedClient.is_semantic = True`）；
   - 方法 `embed_many(self, texts: Sequence[str]) -> list[bytes]`（默认循环调 `embed`，`FastEmbedClient` 覆写为单次 ONNX 批量推理）。
2. **`FastEmbedClient(EmbeddingClient)`（彻底砍掉手写缓存目录探测！）**：
   - `embedding_version = f"v2-fastembed-{_model_slug(model_name)}-{NgramEmbedding.SEMANTIC_TEXT_EPOCH}"`（如 `v2-fastembed-bge-small-zh-v1.5-sem2`）；
   - 原生两段初始化：
     1. 惰性导入 `from fastembed import TextEmbedding`（缺包抛 `ImportError`）；
     2. 先尝试 `TextEmbedding(model_name=model_name, cache_dir=cache_dir, local_files_only=True)`（本地缓存命中则零网络秒开）；
     3. 若抛出异常且 `cfg_local_files_only is False`，再尝试 `TextEmbedding(model_name=model_name, cache_dir=cache_dir, local_files_only=False)` 允许首次下载；
     4. 仍失败（或 `local_files_only=True` 且无缓存）则抛出明确 `RuntimeError`；
   - 构造完成即确定 `dim`，`embed` / `embed_many` 对纯空白返回 `UNCOMPARABLE`，非空向量做 L2 归一化后转为小端 `float32` bytes。
3. **`get_embedding_for_settings(settings: Settings, *, allow_fallback: bool = True) -> EmbeddingClient | None`**：
   - `cfg.method == "ngram"` → 返回 `NgramEmbedding(dim=cfg.dim)`；
   - `cfg.method == "fastembed"` → 尝试构造 `FastEmbedClient(...)`：
     - 任一步失败且 `allow_fallback=True`：记 `warning` 并安全降级返回 `NgramEmbedding(dim=cfg.dim)`；
     - 任一步失败且 `allow_fallback=False`：抛出 `RuntimeError`（严禁拿 `ngram` 冒充 `fastembed`）。

#### C.3 L2.5 零样本候选打分（`src/selfheal/agent/strategies/semantic.py` + `agent/confidence.py` + `agent/fix_generator.py`）（R3 + R7）
1. **`agent/confidence.py`**：统一收口全部 `calibration_key` 常量表（`KEY_KNOWLEDGE_L1 = "knowledge_l1"`、`KEY_KNOWLEDGE_LEGACY = "knowledge_legacy"`、`KEY_HEURISTIC = "heuristic"`、`KEY_SEMANTIC_L25 = "semantic_l25"`、`KEY_SEMANTIC_L3 = "semantic_l3"`、`KEY_SEMANTIC_LLM = "semantic_llm"`、`KEY_VISUAL = "visual"`），新增 `KEY_SEMANTIC_L25` 登记入 `CALIBRATORS`（默认恒等），供 `HealingRecord.calibration_key` 与 `offline_eval.py` `predictions.jsonl` 共用，杜绝双端值域漂移。
2. **`SemanticStrategy` 新增 `_zero_shot_semantic(scene, original_selector, description, *, selector_validator=None)`**（`FixGenerator` 与 `offline_eval.py` 均通过构造函数 `selector_validator` 显式注入唯一性校验函数，解耦策略层对 `page` 的强绑定；未注入时才回退 `selector_exists(self._page, sel)`）：
   - 调度顺序：`repair()` 依次尝试 `_knowledge_semantic`（L3） → `_zero_shot_semantic`（L2.5） → `_llm_semantic`（L3 LLM）。只要 L2.5 命中合格候选即直接返回、跳过 `_llm_semantic`；跨策略早接受由 `FixGenerator` 唯一负责。
   - 触发前置条件：
     1. `self._zero_shot_cfg.enabled` 为 `True`；
     2. `self._embedding is not None and getattr(self._embedding, "is_semantic", False)`；
     3. `(description or "").strip()` 非空。
   - 算法步骤：
     1. 提取交互候选 `elements = interactive_candidates(scene)`；
     2. 过滤掉无文本纯图标元素，为每个元素构造去重语义文本 `cand_text`（依次拼接 `text`、`accessible_name`、`aria-label`、`placeholder`、`title`），同时跳过 `build_stable_selector(el)` 为空或在 `self._excluded_selectors` 中的候选；
     3. 单次批量推理 `vecs = self._embedding.embed_many([description, *cand_texts])`；
     4. 对可比较向量算余弦相似度 `sims = matrix @ qv`，按 `(sim, is_native_control(el), -len(el.field("text")))` 降序排序；
     5. **双门槛防误截胡**：
        - 若最优候选 `top1_sim < self._zero_shot_cfg.min_sim` → 返回 `None`；
        - 若存在至少 2 个已打分候选，且 `top1_sim - top2_sim < self._zero_shot_cfg.min_margin` → 记 debug 日志（余弦聚集/歧义，交后续 LLM 或 VLM）并返回 `None`；
     6. **唯一性校验（兼容在线与离线 `page=None`）**：
        - 默认 `validator = selector_validator or (lambda sel: selector_exists(self._page, sel))`；
        - 校验 `validator(top1_sel)` 为 `True`（在线走 Playwright `count() == 1`，离线由 `offline_eval.py` 注入 `count_selector_matches(elements, sel) == 1`）；未通过则返回 `None`；
     7. 返回：
        ```python
        RepairCandidate(
            selector=top1_sel,
            confidence=calibrate(KEY_SEMANTIC_L25, round(top1_sim, 3)),
            strategy=self.name,
            calibration_key=KEY_SEMANTIC_L25,
        )
        ```
   - 同步为 `_knowledge_semantic`（`KEY_SEMANTIC_L3`）、`_llm_semantic`（`KEY_SEMANTIC_LLM`）、`HeuristicStrategy`（`KEY_HEURISTIC`）、`VisualStrategy`（`KEY_VISUAL`）统一填充 `calibration_key`，并在 `FixGenerator._select_candidates` 归一 `strategy` 时保留 `calibration_key`。

#### C.4 WAL 并发安全 `knowledge_admin.py --reindex` 与运维增强
1. **统计与清理增强（`scripts/knowledge_admin.py`）**：
   - `collect_stats` / `render_stats` 新增 `failed_cases`（`fail_count > 0`）、`high_fail_cases`（`fail_count >= 2`）、`latest_fail_at`（最近一次 `last_fail_at`）、`by_embedding_version`、`by_locator_kind`（经 `PRAGMA table_info` 安全探测兼容旧库）；
   - `_EXPORT_COLUMNS` 追加 `fail_count`、`last_fail_at`、`locator_kind`；
   - `prune_stale` 新增 `min_fail_count: int | None = None`（CLI `--min-fail-count N`），额外纳入「未人审 + `fail_count >= N`」的高失效案例（默认 dry-run，`--apply` 生效，`is_verified=1` 仍受保护）。
2. **`reindex_embeddings(db_path, embedding, *, batch_size=200, apply=False, busy_timeout_ms=5000)`**：
   - CLI：`--reindex [--batch-size 200] [--embedding ngram|fastembed] [--model-name ...] [--cache-dir ...] [--local-files-only] [--apply]`；
   - `--apply` 前若 `--embedding` 与 `settings.embedding.method` 不一致，输出 `warning` 提醒同步配置（防止重编码库后运行时仍按旧配置分桶读不到）；
   - 先用 `SqliteKnowledgeStore(db_path)` 确保完成 `1 → 2` 迁移并启用 WAL；
   - dry-run（默认）：统计 `semantic_text IS NOT NULL AND TRIM(semantic_text) != '' AND COALESCE(embedding_version, '') != target_version` 的待重编码条数与旧版本分布，不写库；
   - `--apply` 分批短事务：
     1. 独立连接 `isolation_level=None` + `PRAGMA busy_timeout = 5000` + WAL（仅依赖 SQLite 原生 `busy_timeout`，移除多余应用层重试循环）；
     2. **事务外分页读取 + 批量算向量**：按 `rowid > last_rowid ... ORDER BY rowid LIMIT batch_size` 取 200 条，锁外 `embedding.embed_many(...)` 产出合法更新元组（不可比较向量跳过记 `skipped`）；
     3. **短事务写入**：`BEGIN IMMEDIATE` → `executemany("UPDATE repairs SET embedding = ?, embedding_version = ? WHERE rowid = ?", updates)` → `COMMIT`（失败 `ROLLBACK`）；
     4. 在线并发 `find_semantic` 按 `WHERE page_fingerprint = ? AND embedding_version = ?` 隔离过滤，重索引期间读写零阻塞、零混算。

#### C.5 离线评测与双条独立回归门禁（`scripts/offline_eval.py`）
- `--embedding` 扩展为 `choices=["ngram", "fastembed"]`（并支持 `--model-name`、`--cache-dir`、`--local-files-only`）；
- `--embedding fastembed` 时强制 `allow_fallback=False` 获取真实语义后端；
- **L2.5 离线评测复用生产 `_zero_shot_semantic`**：向其注入 `selector_validator=lambda sel: count_selector_matches(elements, sel) == 1`（彻底消除离线/在线逻辑漂移），对 `l2_standard` + `cold_zero_shot` 输出真实 `L2.5` 实测列（默认 `ngram` 仍明确标 `N/A (ngram)`）；
- `predictions.jsonl` 每条记录显式写入 `strategy`（精确子键 `semantic_l25` / `semantic_l3` / `heuristic` / `knowledge_l1`）与 `embedding_version`，承接阶段 5 `(strategy, embedding_version)` 分桶校准；
- **实施期实测标定流程（选项 A 已确认）**：
  1. 本机执行 `pip install -e ".[semantic]"` 下载并缓存 `BAAI/bge-small-zh-v1.5`；
  2. 跑门禁 1：`python scripts/offline_eval.py --embedding ngram --out-dir reports/regression-stage3-ngram`（验证较阶段 2 `offline-baseline-v1-ngram.md` 零劣化，严禁覆盖 v1 基线）；
  3. 跑门禁 2：`python scripts/offline_eval.py --embedding fastembed --out-dir reports/baseline-v2-fastembed`；检查真实 `bge-small-zh-v1.5` 在 `a1b`、`a2`、`b2`、`b3` 上的余弦分布与 top1−top2 间隔，据此微调并定稿 `ZeroShotSemanticConfig.min_sim` / `min_margin` 默认值，并将最终 v2 基线归档至 `docs/evidence/offline-baseline-v2-fastembed.md`。

---

## 4. 变更文件清单

| 动作 | 路径 | 职责摘要 |
| :---: | --- | --- |
| 修改 | `pyproject.toml` | 新增可选依赖 `semantic = ["fastembed>=0.3"]` |
| 修改 | `src/selfheal/config.py` & `config/settings.example.yaml` | 解锁 `fastembed`、`EmbeddingConfig` 增 3 项、`KnowledgeConfig` 增 `write_negative_feedback`、`HealingConfig` 增瘦身版 `ZeroShotSemanticConfig(enabled, min_sim, min_margin)` |
| 修改 | `src/selfheal/contracts.py` & `reporting/hooks.py` | `HealOutcome` 增 `reuse_id` / `calibration_key`；`HealingRecord` 增 `calibration_key` |
| 修改 | `src/selfheal/collect/collector.py` | 监听 `"requestfailed"`、独立错误流游标 `network_error_cursor()` / `network_errors_since(cursor)`、轻量 `capture_dom()`、`Scene.network_errors` |
| 修改 | `src/selfheal/knowledge/schema.py` & `base.py` | `RepairCase` 增 3 列、`CaseRef`、`fail_decay_weight`、`record_reuse_failure` / `record_reuse_success` |
| 修改 | `src/selfheal/knowledge/store.py` & `sqlite_store.py` | WAL 重试 + `_write_tx()` 全类显式事务 + `user_version 1→2`（无 `frame_chain`）、`add_repair` 验证清零 `fail_count`、双端负反馈与衰减排序对齐 |
| 修改 | `src/selfheal/llm/embedding.py` & `llm/__init__.py` | `is_semantic`、`embed_many`、`FastEmbedClient`（原生 `local_files_only=True→False` 两段加载 + `allow_fallback` 降级） |
| 修改 | `src/selfheal/agent/confidence.py` | 统一收口 `calibration_key` 常量表并注册 `KEY_SEMANTIC_L25 = "semantic_l25"` |
| 修改 | `src/selfheal/agent/strategies/{base,heuristic,semantic,visual}.py` | `RepairCandidate` 携 `reused_case`/`reused_source`/`calibration_key`；新增带 `min_margin` 与 `selector_validator` 的 `_zero_shot_semantic`；全策略跳过 `excluded_selectors` |
| 修改 | `src/selfheal/agent/{context,fix_generator,persistence,orchestrator}.py` | 贯通 `excluded_selectors`、L1/L3 `reuse_id`（`dry_run=True` 不登记）、新鲜重试现场 4 重保守过滤、`locator_kind` 落库、`calibration_key` 审计透传 |
| 修改 | `src/selfheal/engine/healing_locator.py` | 重试成功/失败经鸭子类型回调 `confirm_reuse_success` / `report_reuse_failure`，单次动作跨轮累积 `excluded_selectors` 防二次撞墙 |
| 修改 | `scripts/knowledge_admin.py` | `--stats` 增高失效/最近失败时间/版本/写法分布、`--prune --min-fail-count`、`--export` 补 3 列、`--reindex`（200 条/批 + `BEGIN IMMEDIATE` 短事务 + `busy_timeout=5000` + 配置不一致 warning） |
| 修改 | `scripts/offline_eval.py` | 支持 `--embedding fastembed` 与复用生产 `_zero_shot_semantic` 的真实 `L2.5` 列，`predictions.jsonl` 写精确 `calibration_key` 与 `embedding_version` |
| 修改 | `tests/unit/test_config_strict.py` | 更新 `fastembed` 配置已实现断言 |
| 新增 | `tests/unit/test_stage3_migration_and_feedback.py` | 多进程并发 `1→2` 迁移 0 锁错、`:memory:` WAL 兼容、全类 `_write_tx` 事务回滚、双端一致与 `add_repair` 清零 `fail_count`、新鲜重试窗口 5xx 豁免、首轮原定位器诊断不泄漏、单次动作跨轮 `excluded_selectors` 去重、`dry_run=True` 不登记 `_reuse_refs`、L1/L3 统一负反馈与 `fail_count>=2` 撤权 |
| 新增 | `tests/unit/test_stage3_fastembed_and_l25.py` | `FastEmbedClient` 两段加载/缺包/断网降级（纯 mock 无网绿灯）、L2.5 `min_sim`/`min_margin`/唯一性与 `calibration_key`、离线 `page=None` 分支、`--reindex` 200 条短事务 + 并发读压测、`offline_eval` 双回归门禁单测 |
| 更新 | `docs/stage3-design.md`、`docs/evidence/offline-baseline-v2-fastembed.md`、`docs/architecture.md`、`docs/decisions.md`（新增 `D32`）、`README.md`、`AGENTS.md`、`E:\Project\docs-study\AutoAiSelfHeal\*` | 留档 + 阶段 3 验收后按 Rule 5 双轨同步 |

---

## 5. 阶段 3 验收门禁清单

1. **多进程并发迁移零锁错 & 事务完整**：多进程并发打开旧版 v1 SQLite 库均安全升至 `user_version=2`，0 `OperationalError`，`frame_chain` 列**不存在**；`:memory:` 库正常初始化；`isolation_level=None` 下全类写方法均经 `_write_tx()` 原子提交/回滚。
2. **新鲜现场保守负反馈 + 跨轮去重 + 双端对齐**：
   - 重试窗口新增 5xx/`requestfailed` 能被 `network_errors_since(cursor)` 精确拦截豁免；首轮 `original_selector` 的 `not_found` 诊断不会泄漏进 `ref.new_selector` 的判定；
   - 首轮 L1/L3 复用失败后，次轮在 `excluded_selectors` 保护下不再重复命中同一失败选择器；
   - `dry_run=True` 不登记 `_reuse_refs`；`write_negative_feedback=false` / `SELFHEAL_WRITE_NEGATIVE_FEEDBACK=false` 豁免；
   - 内存与 SQLite 对 `fail_count`、`-1` 复用恢复、`add_repair` 清零 `fail_count`、`fail_count >= 2` 自动撤销 `is_verified`、`(0.7 ** fail_count)` 权重逐值一致。
3. **`fastembed` 降级与 L2.5 门禁**：
   - 无网/缺包单测全绿（原生 `local_files_only=True→False` 降级 `NgramEmbedding`）；
   - 本机实装 `fastembed`（`BAAI/bge-small-zh-v1.5`）后实测标定 `min_sim` 与 `min_margin`，确认 L2.5 在 `a1b` 零 LLM 命中且不在 `a2`/`b3` 负样本误截胡；`calibration_key` 在 `HealingRecord` 与 `predictions.jsonl` 准确区分 `semantic_l25` / `semantic_l3` / `semantic_llm`。
4. **`--reindex` 并发安全**：200 条/批事务外算向量 + `BEGIN IMMEDIATE` 短事务写入 + `busy_timeout=5000` 压测通过，重索引期间在线并发 `find_semantic` 零阻塞零报错。
5. **双条独立离线回归门禁（严禁覆盖 v1）**：
   - `reports/regression-stage3-ngram/` 较 `docs/evidence/offline-baseline-v1-ngram.md` 零劣化；
   - `reports/baseline-v2-fastembed/`（并归档至 `docs/evidence/offline-baseline-v2-fastembed.md`）记录真实 `BAAI/bge-small-zh-v1.5` 下 L2.5 与口径 B L3 召回率与误愈率。
6. **全仓门禁全绿**：`ruff check .`、`ruff format --check .`、`pytest -m unit -q`（含 `test_layering.py`、`test_file_encoding.py`）、`pytest -m "e2e and not booking and not live and not ab" -q` 与 Rule 5 主线/学习镜像双轨同步。
