# AutoAiSelfHeal 阶段 5 详细设计方案（v1.1 定稿）

> 归属阶段：路线图 v4.1 收官阶段 5 —— `P2-1`（跨 `iframe` / open Shadow DOM）→ `P2-3`（按向量版本分桶三档校准）→ `P2-2`（默认休眠式 `pytest11` 插件交付）
> 当前状态：**v1.1 定稿**（已吸收审阅 6 项缺陷修正、3 项过度设计精简与 3 项拍板结论，归档至 `docs/stage5-design.md` 并进入编码实施）
> 上游基线：阶段 1–4 已全部签收（`899 unit passed` / `38 e2e passed` / `offline-baseline-v1-ngram` & `v2-fastembed` 零劣化 / `D1–D33` 双轨同步完成）

---

## 一、目标、实施顺序与 8 条核心不变量

### 1.1 实施顺序（严格按依赖自底向上）

1. **第一步 `P2-1`（跨 `iframe` 与 open Shadow DOM 自愈）**：完成 SQLite `user_version 2 → 3`（含 `frame_chain`）、`HealingFrameLocator`、全链路 `frame_chain` 贯通（含 `HealingLocator._chain()` 与 `handle_reuse_failure`）、L1 帧键隔离、跨帧隐私遮罩及 open Shadow DOM 穿透与禁 XPath。
2. **第二步 `P2-3`（按向量版本分桶三档防过拟合校准）**：复用阶段 3 统一的 `(calibration_key, embedding_version)` 与 `human_label`，落地纯 `numpy` + 标准库三档校准脚本（含 Platt `a > 0` 单调性守卫与 PAVA 同 `x` 加权合并）、全局双阈值口径与未校准策略独立降级通道。
3. **第三步 `P2-2`（默认休眠式 `pytest11` 插件交付）**：作为收官总装，将通用运行时抽离至 `src/selfheal/plugin/pytest_plugin.py` 并注册 `pytest11` 入口点，默认完全休眠且顶层零重模块导入，公开夹具收敛至 `selfheal_settings` / `healing_page`，规范 `--selfheal` / `--selfheal-*` 命令行参数并保留旧别名告警；在独立子进程 `pytester.runpytest_subprocess` 中完成自动发现与零重导入验收。

### 1.2 必须守住的 8 条硬边界

| 编号 | 不变量 / 硬边界 | 保障机制 |
| :---: | --- | --- |
| **B1** | **主 frame L1 `repair_key` 100% 逐字兼容，非空帧强隔离** | `frame_chain == ()` 时 `compute_repair_key` 保持 `"v2:" + md5(f"{page_fp}\|{tag_path}")` 同形；非空按 `frame:<sel1> >> frame:<sel2>` 纳入哈希（反解仅在 `frame:` 前缀时按 `" >> frame:"` 拆段，不撕裂 `div >> iframe`），且 L1 / legacy / L3 命中与 `handle_reuse_failure` 全链路强制对齐 `frame_chain` |
| **B2** | **SQLite `2 → 3` 幂等迁移与同页多帧唯一索引防覆写** | 复用阶段 3 `_write_tx()`（`BEGIN IMMEDIATE` + `user_version`）；新增 `frame_chain TEXT DEFAULT ''` 并同步将 `idx_repairs_unique` 升级为 `(original_selector, new_selector, dom_fingerprint, frame_chain)`，防止同结构不同 `iframe` 互相覆盖 |
| **B3** | **跨域 / 不可达 `iframe` 快速安全降级，绝不卡死 30s** | `FrameLocator` 经 `owner.element_handle(timeout=...).content_frame()` 解析真实 `Frame`（`finally` 释放 handle）；当 `real_frame is None`（跨域或 detached）时**直接跳过 `target_fl` 采集**并降级 `dom_snapshot=None`、`native_elements=None`，避免回退 `target_fl` 触发 Playwright 30s 默认超时 |
| **B4** | **open Shadow DOM 全链路可见且强制禁 XPath** | 浏览器原生解析经 `scope.locator(_NATIVE_SELECTOR).evaluate_all(_NATIVE_ATTRS_JS)` 穿透任意嵌套 open `shadowRoot` 并按 `el.getRootNode().nodeType === 11` 标记 `Element.in_shadow=True`；`dom/compact.py`、`SemanticStrategy`、`VisualStrategy` 与 `LLMDiagnoser` 全部优先消费 `interactive_candidates(scene)`；对 `in_shadow=True` 严格禁用 XPath（`//`/`..`/`xpath=`） |
| **B5** | **校准严格按 `(calibration_key, embedding_version)` 分桶与三档防过拟合** | `semantic_l25` / `semantic_l3` 强绑 `embedding_version` 绝不混用 `ngram` 与 `fastembed`；`<50` 恒等（`uncalibrated`）、`50–199` 仅单参凸 Temperature、`>=200` 分层 5-Fold CV 对比 Platt（强制 `a > 0` + L2 `1e-3`）与 Isotonic（PAVA 同 `x` 加权合并防除零），须同时满足 `cv_ece_gain >= 0.01` 与 `max_fold_ece_degradation <= 0.02` |
| **B6** | **校准全局双阈值与未校准策略隔离通道（不浪费成本、不错杀）** | 启用 `healing.calibration.enabled` 后仅维护全局 `prob_threshold` / `prob_early_accept`（与既有 `accept_threshold()` / `early_accept_for()` 原始分口径并存）；`<50` 未校准候选入独立降级通道、在 `RepairCandidate` 保留 `raw_confidence` 供 `PersistenceHandler` 校验原分（防 `uncalibrated_prob_cap` 错杀），且**仅当剩余下游策略链存在至少一个已校准桶时**才抑制未校准候选的早接受短路 |
| **B7** | **`pytest11` 插件默认完全休眠、顶层零重导入、子进程实测** | `plugin/__init__.py` 改用 PEP 562 懒 `__getattr__`；`pytest_plugin.py` 顶层仅导入标准库与 `pytest`，严禁任何重模块；外部工程未显式启用时即使请求 `healing_page` 也返回原生 `Page`、零 DB/报告产物；统一用 **`pytester.runpytest_subprocess(...)`** 验证真实 `pytest11` 自动发现与 `pytest --collect-only` 零重导入 |
| **B8** | **仓内守卫与既有 E2E 命令零破坏 + 受控清理 `ev-*.webp`** | `dry_run` 配置漂移守卫、票多星夹具与本仓自身 `pytest_sessionfinish` 报告汇总留在 `tests/conftest.py`（确保本仓不传 `--selfheal` 跑 `pytest -m "e2e ..."` 仍正常写看板）；正式 CLI 用 `--selfheal` / `--selfheal-*`，旧别名 `--no-selfheal` / `--trace-healing` / `--no-trace-healing` 输出 `DeprecationWarning`；仅显式 `--selfheal` 非 worker 非 `--collect-only` 会话启动时按 `ev-*.webp`/`ev-*.png`/`ev-*.jpg` 前缀清理旧取证图 |

---

## 二、源码现状核查与关键衔接点（`S1`–`S9`，含实测验证）

动笔前逐文件核查并针对当前 Chromium + Playwright 做了实机探针验证，共锁定 **9 处必须对齐的真实衔接点**：

| 编号 | 位置 / 探针 | 现状实测事实 | 阶段 5 对齐方案 |
| :---: | --- | --- | --- |
| **S1** | Playwright `FrameLocator` 实机探针 | `FrameLocator` 无 `content()` / `url` / `evaluate()`；`Locator.content_frame` 是返回 `FrameLocator` 的 **property**；获取真实 `Frame` 必须走 **`fl.owner.element_handle(timeout=...).content_frame()`**（用完须 `dispose()`）；`fl.locator(sel).bounding_box()` 返回相对顶层视口坐标；`page.screenshot(mask=[fl.locator(...)])` 原生支持跨帧遮罩 | `collect/collector.py` 封装 `resolve_real_frame(page, frame_chain)`（`finally` 释放 handle）；当 `real_frame is None` 时**直接跳过 `target_fl` 采集**（防 30s 卡死）；`screenshot_with_safe_mask()` 以 `(scope, sel)` 二元组管理主页面与目标帧遮罩，恢复探测严禁退回 `page.locator(sel)` |
| **S2** | Playwright 嵌套 open Shadow DOM 与 `LLMDiagnoser` / `test_llm_replay.py:286` | 实测 `scope.locator(_NATIVE_SELECTOR).evaluate_all(_NATIVE_ATTRS_JS)` 已原生穿透任意深度嵌套 open Shadow DOM（守住 `page.eval_calls == 1`）；`SemanticStrategy._llm_semantic` 与 `VisualStrategy.repair` 已调用 `interactive_candidates(scene)`，但 **`diagnose_llm.py:51` 仍只传 `build_compact_dom(scene.dom_snapshot)`**；且 `_NATIVE_ATTRS_JS` 用 `document.getElementById` 看不到 Shadow 内部、`_LIVE_EL_JS` 在 `ShadowRoot` 处断链 | ① `_NATIVE_ATTRS_JS` 改用 `el.getRootNode()` 并标 `in_shadow = (root.nodeType === 11)`；② `_LIVE_EL_JS` 经 `node.getRootNode().host` 跨过 `ShadowRoot`；③ `diagnose_llm.py:51` 改为 `build_compact_dom(scene.dom_snapshot, elements=interactive_candidates(scene))`，`dom/compact.py` 为 `in_shadow=True` 加 `[shadow]` 标记；④ 纯 Shadow 页传 `elements=scene.native_elements` 给 `compute_page_fingerprint` |
| **S3** | `knowledge/sqlite_store.py:74` 与 `knowledge/store.py:79` | `idx_repairs_unique` 仅含 `(original_selector, new_selector, dom_fingerprint)`，同页双同结构 `iframe` 写入同名修复会冲突覆写 | `user_version 2 → 3` 在 `_write_tx()` 内补 `frame_chain TEXT DEFAULT ''`、`NULL → ''`、按 `PRAGMA index_info(idx_repairs_unique)` 升级为 4 列唯一索引 `(original_selector, new_selector, dom_fingerprint, frame_chain)`；同步更新内存库与全部读写侧帧过滤 |
| **S4** | `agent/persistence.py:321-356` 与 `engine/healing_locator.py` | `handle_reuse_failure` 调 `capture_dom()` 与 `selector_exists(page, ref.new_selector)` 未传 `frame_chain`，且 `HealingLocator._chain()` 派生子定位器时未保留 `_frame_chain` / `_frame_locator`；`semantic.py` 内 `find_semantic` / `_current_repair_key` / `selector_exists` 也未带 `frame_chain` | 全链路贯通 `frame_chain`：`HealingLocator._chain()`、`ContextAssembler.capture_dom(frame_chain=...)`、`selector_exists(..., frame_chain=...)`、`selector_actionable(..., frame_chain=...)`、`SemanticStrategy(..., frame_chain=...)`、`PersistenceHandler.handle_reuse_failure`（基于 `entry.ref.frame_chain` 做新鲜帧内 DOM 与唯一性判定） |
| **S5** | `tests/unit/test_low_priority_engine.py:143` | 既有单测断言 `assert not isinstance(hp.frame_locator("iframe"), HealingLocator)`，并校验 `HealingPage.__doc__` 与 `locator.__doc__` 含 `("get_by_", "page.click", "expect", "不自愈")` | `HealingPage.frame_locator(selector)` 返回独立类型 `HealingFrameLocator`（非 `HealingLocator`），天然兼容既有断言并保留 docstring 关键词 |
| **S6** | `scripts/label_eval_cases.py:29-61` | `VALID_STRATEGY_KEYS` 缺 `knowledge_l1` / `knowledge_legacy`，且未优先读取 `rec["calibration_key"]` | 升级 `label_eval_cases.py` 对齐 `confidence.CALIBRATION_KEYS` 全部 7 键并优先读 `calibration_key` |
| **S7** | `src/selfheal/plugin/__init__.py:18` | 顶层直接 `from selfheal.plugin.healing_page import HealingPage`，导致加载 `pytest11` 时提前把重模块拉入 `sys.modules` | `plugin/__init__.py` 改为 PEP 562 `__getattr__` 懒导出 `HealingPage` / `HealingFrameLocator` |
| **S8** | `tests/conftest.py` 与仓内单测/E2E 命令 | 既有单测直接导入 `tests.conftest` 多个符号；本仓常规 E2E 命令 `pytest -m "e2e ..."` 不传 `--selfheal` 却期望写看板；且 `pytest11` 与 `conftest.py` 不能重复注册 CLI 选项 | ① `pytest_plugin.py` 提供幂等 `register_cli_options(parser)`，状态挂 `config._selfheal_*`；② 外部无 `--selfheal` 时插件完全休眠（含 `healing_page` 退回原生 `Page`）；③ `tests/conftest.py` 保留仓内专属守卫、票多星夹具、既有导出符号及本仓显式报告汇总（按 `config._selfheal_reports_finalized` 去重防双写） |
| **S9** | `src/selfheal/agent/fix_generator.py:304-393` | 策略产出直接调无状态 `confidence.calibrate()`；`exclude_url_patterns` 依赖 `scene.url` | ① `FixGenerator._select_candidates()` 统一接管分桶校准、双通道隔离与条件早接受；② 跨帧采集保持 `scene.url` 为顶层页面 URL，支付页豁免对页内 `iframe` 同样生效 |

---

## 三、分步详细设计

### 3.1 第一步：`P2-1` 跨 `iframe` 与 open Shadow DOM 自愈

#### 1. 中立契约与帧链规范化（`src/selfheal/contracts.py`）

- 新增纯标准库辅助函数：
  ```python
  def normalize_frame_chain(frame_chain: Sequence[str] | str | None) -> tuple[str, ...]:
      """将帧链归一为选择器元组；空串 / None / 空序列返回 ()。
      仅当字符串以 'frame:' 开头时按 ' >> frame:' 拆段（绝不盲目按 ' >> ' 拆分，
      防止撕裂 'div >> iframe' 等合法 Playwright 组合帧选择器）。
      """

  def format_frame_chain(frame_chain: Sequence[str] | str | None) -> str:
      """主 frame 返回 ''；非空按与 LocatorSpec.canonical_selector() 同风格序列化：
      ('#f1', '#f2') → 'frame:#f1 >> frame:#f2'。
      """
  ```
- 扩展 `resolve_playwright_locator(page: Any, selector: str, spec: LocatorSpec | None = None, *, frame_chain: Sequence[str] | str = ()) -> Any`：
  - 先沿 `normalize_frame_chain(frame_chain)` 逐层 `scope = scope.frame_locator(frame_sel)`，再在 `scope` 上解析 `spec` 或 `scope.locator(selector)`；
  - `frame_chain` 为空时与现有行为完全一致（0 额外开销）。

#### 2. `HealingFrameLocator` 与 `HealingLocator` 跨帧全链路（`engine/healing_locator.py` & `plugin/healing_page.py`）

- 在 `src/selfheal/engine/healing_locator.py` 新增 **`HealingFrameLocator`**（严格遵守分层铁律，零 `agent`/`knowledge`/`reporting` 导入）：
  - 持有 `(_frame_locator, _page, _cfg, _orch, _popup_guard, _enabled, _frame_chain: tuple[str, ...], _test_nodeid)`；
  - `.frame_locator(selector: str) -> HealingFrameLocator`：累加 `frame_chain = (*self._frame_chain, selector)`，支持任意多层嵌套 `iframe`；
  - `.locator(...)` 与 5 个语义入口（`get_by_role` / `get_by_label` / `get_by_placeholder` / `get_by_text` / `get_by_test_id`）：捕获 `defined_at = _capture_call_site()`，构造与同帧 `LocatorSpec.chain` 正交的 `HealingLocator(..., frame_chain=self._frame_chain, frame_locator=self._frame_locator)`；
  - `.native` 返回底层原生 Playwright `FrameLocator`；其余属性经安全 `__getattr__`（`object.__getattribute__` 防递归）透传。
- `HealingPage.frame_locator(selector: str)`：`self._enabled` 为 `False` 时直接透传 `self._page.frame_locator(selector)`；为 `True` 时返回 `HealingFrameLocator(...)`。
- `HealingLocator` 跨帧适配：
  - 新增可选构造参数 `frame_chain: tuple[str, ...] = ()` 与 `frame_locator: Any = None`；
  - **`HealingLocator._chain()`** 派生任意子定位器（`locator` / `get_by_*` / `filter` / `nth` / `first` / `last`）时必须透传 `frame_chain=self._frame_chain, frame_locator=self._frame_locator`；
  - 触发自愈时通过 `run_kwargs["frame_chain"] = self._frame_chain` 透传给 `orchestrator.run()`（兼容无 `supports_attribution_kwargs` 替身）；
  - 自愈重试（`outcome.new_selector` / `fallback`）经 `scope = self._frame_locator if self._frame_locator is not None else self._page` 构造 `scope.locator(...)`；
  - `pause` 兜底经 `resolve_playwright_locator(self._page, self._selector, self._spec, frame_chain=self._frame_chain)` 还原。

#### 3. 跨帧采集、跨帧隐私遮罩与 open Shadow DOM（`collect/collector.py` & `dom/`）

- **`dom/parser.py`（open Shadow DOM 穿透 + AccName 修复）**：
  - `Element` 在 `__slots__` 增加 `in_shadow: bool = False`；`to_dict()` 仅当 `in_shadow=True` 时写出 `"in_shadow": True`（保持旧快照零格式变动）；`from_dict()` 读取 `bool(data.get("in_shadow", False))`。
  - `_NATIVE_ATTRS_JS` 升级：
    - `const root = (el.getRootNode && el.getRootNode()) || document;`
    - `const inShadow = Boolean(root && root.nodeType === 11);`
    - `aria-labelledby` 优先用 `root.getElementById ? root.getElementById(refId) : document.getElementById(refId)`；
    - `label[for]` 查询 `root.querySelectorAll('label[for]')`；
    - 返回对象增加 `in_shadow: inShadow`；
    - 复用 Playwright 原生 `scope.locator(_NATIVE_SELECTOR).evaluate_all(_NATIVE_ATTRS_JS)`（已实测穿透任意深度嵌套 open Shadow DOM 且保持 `page.eval_calls == 1`）。
- **`dom/selector_builder.py` & `dom/compact.py`（Shadow DOM 强制禁 XPath + LLM/VLM 全可见）**：
  - 新增公开纯函数 `is_xpath_selector(selector: str | None) -> bool`（识别 `//`、`..`、`xpath=`、`(//` 前缀）；
  - `build_stable_selector(el)` 对 `el.in_shadow=True` 保证绝不产出 XPath，且在上述 4 项常规键皆空时按需补 `name` / `placeholder` / `title` 纯 CSS 属性选择器兜底（Light DOM 优先级零变动）；
  - `dom/compact.py` 对 `el.in_shadow=True` 在紧凑行中添加 `[shadow]` 提示标记；
  - `agent/diagnose_llm.py` 的 `build_compact_dom` 改为传入 `elements=interactive_candidates(scene)`，与 `SemanticStrategy._llm_semantic`、`VisualStrategy.repair` 保持一致，确保 Shadow DOM 对 L3-LLM / L4-VLM / LLMDiagnoser 全可见；
  - `FixGenerator._select_candidates()` 当场景含 `in_shadow=True` 元素且候选命中 `is_xpath_selector(candidate.selector)` 时直接拒绝（记入 `rejected` 不采纳）。
- **`dom/extractor.py` & `dom/fingerprint.py`**：
  - `_LIVE_EL_JS` 向上构建 `tag_path` 时遇 `ShadowRoot` 经 `node.parentElement || (node.getRootNode && node.getRootNode().host)` 跨宿主续走；
  - `extract_element_context(page, dom_snapshot, failed_selector, description=None, *, scope=None)` 支持传入帧 `scope`；
  - `compute_repair_key(page_fingerprint, tag_path, *, frame_chain="")`：`fc == ""` 与旧主 frame 键**逐字同形**；非空按 `f"{fc}|{page_fingerprint}|{tag_path}"` 哈希。
- **`collect/collector.py`（真实 `Frame` 解析、快速降级与跨帧 `(scope, sel)` 遮罩）**：
  - `resolve_real_frame(page, frame_chain, *, timeout_ms=1000) -> tuple[Any | None, Any | None]`：逐层 `frame_locator(sel)` 得到 `target_fl`，经 `handle = target_fl.owner.element_handle(timeout=timeout_ms)` → `handle.content_frame()` 取真实 `Frame`（`finally` 中安全 `handle.dispose()`）；超时/跨域/detached 记 warning 并返回 `(target_fl, None)`。
  - `screenshot_with_safe_mask(page, mask_selectors, *, full_page=True, clip=None, extra_mask_scopes=())`：
    - 将所有遮罩收集为 **`list[tuple[Any, str]]`**（`(scope, sel)` 二元组，包含主页面 `page` 与各 `extra_mask_scopes`）；
    - 快路径失败回退逐条探测时，严格在每条自带的 **`scope.locator(sel)`** 上调用 `.count()` 验证与构筑有效 `mask` 列表（绝不把帧内遮罩错误退回 `page.locator(sel)`！）。
  - `Scene` 新增 `frame_chain: str = ""`；`SceneCollector.capture(frame_chain=())`：
    - 非空 `frame_chain` 时 `scene.url = self._safe_url()`（保持顶层页面 URL）、`scene.frame_chain = format_frame_chain(frame_chain)`；
    - 调 `target_fl, real_frame = resolve_real_frame(self._page, fc)`；
    - 若 `real_frame is None`（不可达/跨域/detached）：**立即降级 `dom_snapshot=None, native_elements=None`，绝不回退调 `target_fl.locator(...).evaluate_all(...)`（避免 30s 卡死）**；
    - 若 `real_frame is not None`：采集 `real_frame.content()` 与 `parse_interactive_elements_native(real_frame)`，截图透传 `extra_mask_scopes=(target_fl,)`。
  - `capture_dom(frame_chain=())` 与 `capture_element_clip(..., frame_chain=())` 同步支持 `frame_chain`（`capture_element_clip` 在目标帧内查相对顶层视口的 `bounding_box()`，并对主页面+目标帧联合遮罩）。

#### 4. SQLite `user_version 2 → 3` 与全链路帧隔离（`knowledge/` & `agent/`）

- `RepairCase`、`CaseRef`、`RepairQuery` 新增 `frame_chain: str = ""`；`HealingContext` 新增 `frame_chain: tuple[str, ...] = ()` 及属性 `frame_chain_key -> str`。
- `SqliteKnowledgeStore` 升至 `SCHEMA_VERSION = 3`：
  - 在 `_write_tx()` 内幂等迁移 `2 → 3`：补 `frame_chain TEXT DEFAULT ''` → `NULL → ''` → 若 `PRAGMA index_info(idx_repairs_unique)` 缺 `frame_chain` 则先按 4 列去重再重建 `UNIQUE(original_selector, new_selector, dom_fingerprint, frame_chain)` → `PRAGMA user_version = 3`；
  - `find_by_repair_key`、`find_repair`、`find_semantic`、`record_reuse_failure`、`record_reuse_success` 全部按 `COALESCE(frame_chain, '') = ?` 强过滤，与内存 `KnowledgeStore` 100% 等价。
- `agent/` 全链路对齐：
  - `selector_exists(page, selector, *, spec=None, frame_chain=())` 与 `selector_actionable(page, selector, *, frame_chain=())` 均支持 `frame_chain`；
  - `FixGenerator`（L1 命中显式断言 `(case.frame_chain or "") == context.frame_chain_key`、`SemanticStrategy` 注入 `frame_chain=context.frame_chain_key` 与带帧 `selector_validator`）；
  - `PersistenceHandler`：`_persist` / `_record` 落库与 verified 校验均带 `context.frame_chain`；**`handle_reuse_failure` 严格传入 `entry.ref.frame_chain` 调 `_capture_live_dom(frame_chain=...)`、`selector_exists(..., frame_chain=...)` 与新鲜 `Scene(..., frame_chain=...)` 诊断**，彻底杜绝 `iframe` 复用失败误降权。

---

### 3.2 第二步：`P2-3` 按向量版本分桶的三档防过拟合置信度校准

#### 1. 配置模型与全局双阈值口径（`src/selfheal/config.py`）

在 `HealingConfig` 下新增 `calibration: CalibrationConfig = CalibrationConfig()`（默认 `enabled=False`，零回归）；既有 `HealingConfig.accept_threshold()` / `early_accept_for()` 即原始分口径（补充清晰注释，不新增同义别名方法）：

```python
class CalibrationBucketParams(_StrictModel):
    method: Literal["identity", "temperature", "platt", "isotonic"] = "identity"
    status: Literal["uncalibrated", "calibrated"] = "uncalibrated"
    sample_count: int = Field(default=0, ge=0)
    embedding_version: str = ""
    temperature: float = Field(default=1.0, gt=0.0)
    platt_a: float = Field(default=1.0, gt=0.0)  # 强制正斜率单调性守卫
    platt_b: float = 0.0
    iso_x: list[float] = Field(default_factory=list)
    iso_y: list[float] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_isotonic(self) -> CalibrationBucketParams:
        if self.method == "isotonic":
            if len(self.iso_x) < 2 or len(self.iso_x) != len(self.iso_y):
                raise ValueError("isotonic 校准要求 iso_x 与 iso_y 等长且至少 2 个点")
            if any(self.iso_x[i] >= self.iso_x[i + 1] for i in range(len(self.iso_x) - 1)):
                raise ValueError("isotonic iso_x 必须严格递增（同 x 需先加权合并）")
            if any(not (0.0 <= y <= 1.0) for y in self.iso_y):
                raise ValueError("isotonic iso_y 必须落在 [0, 1]")
        return self


class CalibrationConfig(_StrictModel):
    enabled: bool = False
    # 启用校准后的全局后验概率门槛（与既有 raw 门槛 healing.confidence_threshold / early_accept_threshold 严格拆分）
    prob_threshold: float = Field(default=0.65, ge=0.0, le=1.0)
    prob_early_accept: float = Field(default=0.85, ge=0.0, le=1.0)
    # 未校准策略降级通道的对外展示置信度封顶（不参与原分核验，防错杀）
    uncalibrated_prob_cap: float = Field(default=0.75, ge=0.0, le=1.0)
    # 键格式：非向量策略用 "<calibration_key>"；semantic_l25 / semantic_l3 用 "<calibration_key>@<embedding_version>"
    buckets: dict[str, CalibrationBucketParams] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_prob_thresholds(self) -> CalibrationConfig:
        if self.prob_early_accept <= self.prob_threshold:
            raise ValueError("calibration.prob_early_accept 应 > calibration.prob_threshold")
        return self
```

#### 2. 运行时校准映射与跨策略双通道择优（`agent/confidence.py` & `strategies/base.py` & `fix_generator.py` & `persistence.py`）

- **`RepairCandidate`** 新增字段：
  - `raw_confidence: float | None = None`（保存校准前的原始策略分，供 `PersistenceHandler` 复核未校准候选与离线审计）；
  - `is_calibrated: bool = False`（标记该候选是否已映射到统一概率空间）。
- **`agent/confidence.py`** 新增：
  - `VECTOR_CALIBRATION_KEYS = frozenset({KEY_SEMANTIC_L25, KEY_SEMANTIC_L3})`
  - `calibration_bucket_key(calibration_key: str, embedding_version: str = "") -> str`：向量策略返回 `f"{calibration_key}@{embedding_version}"`（空版本永不匹配带版本桶）；其余返回 `calibration_key`。
  - `is_bucket_calibrated(cal_key, cal_cfg, *, embedding_version="") -> bool` & `strategy_has_calibrated_bucket(strategy_name, cal_cfg, *, embedding_version="") -> bool`（用于判断某策略或其语义子键是否持有有效 `>=50` 已校准桶）。
  - `apply_bucket_calibration(calibration_key, raw, cal_cfg, *, embedding_version="") -> tuple[float, bool]`：
    - `not cal_cfg.enabled` → `(round(raw, 3), False)`；
    - 桶缺失 / `status != "calibrated"` / `sample_count < 50` → `(round(min(raw, cal_cfg.uncalibrated_prob_cap), 3), False)`；
    - 否则按 `temperature` / `platt` / `isotonic` / `identity` 映射至 `[0.0, 1.0]`，返回 `(round(prob, 3), True)`。
- **`FixGenerator._select_candidates()` 跨策略双通道交互（仅 `calibration.enabled=True` 激活）**：
  - 维护互斥双通道：
    1. **已校准主通道（`calibrated_best`）**：`is_calibrated=True` 的候选按全局 `cal_cfg.prob_threshold` 过滤、按校准后概率排序；满足 `>= cal_cfg.prob_early_accept`（+可交互）立即早接受短路；
    2. **未校准降级通道（`uncalibrated_best`）**：`is_calibrated=False` 的候选先用 **`raw_confidence >= accept_threshold(name)`** 过滤原分，通过后保存 `raw_confidence` 并将对外 `confidence` 封顶为 `min(raw, uncalibrated_prob_cap)`；**绝不与主通道同池比原分**；
       - **条件早接受规则（防成本爆炸）**：检查 `strategy_order[idx + 1:]` 中是否存在至少一个持有已校准桶的下游策略——**存在时抑制早接受短路**（让已校准下游有机会接管）；**不存在时照常按 `raw_confidence >= early_accept_for(name)` 短路**（避免无意义触发未校准的高成本 LLM/VLM）；
  - **最终出池裁决**：`calibrated_best` 非空则必选主通道最优；仅主通道为空时回退 `uncalibrated_best`。
- **`PersistenceHandler.resolve()` & `FixGenerator.generate()` 双口径采纳核验**：
  - 若 `best.is_calibrated`：校验 `best.confidence >= cal_cfg.prob_threshold`；
  - 若 `not best.is_calibrated`：取 `raw = best.raw_confidence if best.raw_confidence is not None else best.confidence`，校验 **`raw >= accept_threshold(best.strategy)`**（杜绝 `uncalibrated_prob_cap < accept_threshold` 时的封顶错杀！）。

#### 3. 离线三档校准脚本（新增 `scripts/calibrate_confidence.py`，纯 `numpy` + 标准库）

- 同步升级 `scripts/label_eval_cases.py`：支持全部 7 个 `CALIBRATION_KEYS` 并优先读取 `rec.get("calibration_key")`。
- `scripts/calibrate_confidence.py`（纯 `numpy` + 标准库，零 `scipy`/`sklearn` 依赖）：
  - 输入 `--labels <labels.jsonl>`（过滤 `human_label in (True, False)`），可选 `--out-report <md>`、`--out-yaml <yaml>`。
  - 严格按 `(calibration_key, embedding_version)` 分桶（非向量键归一 `""`；向量键缺 `embedding_version` 跳过并告警）。
  - 全同类保护：单类桶直接输出 `status="uncalibrated", reason="single_class"`。
  - **档位 1（`n < 50`）**：强制 `method="identity", status="uncalibrated"`。
  - **档位 2（`50 <= n < 200`）**：1D 凸 Temperature Scaling（网格粗搜 + 黄金分割精搜最小化 NLL）；经分层 5-Fold CV 校验 `cv_ece_gain >= 0.0` 且 `max_fold_ece_degradation <= 0.02` 才标 `calibrated`，否则保守回退 `identity`。
  - **档位 3（`n >= 200`）**：分层 5-Fold CV 对比 `identity`、`temperature`、`platt`（阻尼牛顿法 + L2 `1e-3`，**强制单调性 `a > 0`，拟合出 `a <= 0` 直接拒用回退**）与 `isotonic`（精确 PAVA，**拟合前先对相同 `x` 合并加权均值与权重，确保 `iso_x` 严格递增零除零**）：
    - `platt` / `isotonic` 须相对基线同时满足 **`cv_ece_gain >= 0.01`** 与 **`max_fold_ece_degradation <= 0.02`** 才允许胜出；否则保守回退 `temperature`（满足稳定门控时）或 `identity`。
  - 对本仓当前 ~30 条真实离线标注样本诚实输出各桶实际样本数与 `uncalibrated` 状态；三档全部数学门控与回退边界由确定性单测完整验证。

---

### 3.3 第三步：`P2-2` 默认休眠式 `pytest11` 插件交付

#### 1. 零重导入边界与包初始化改造

- **`pyproject.toml`**：新增 `[project.entry-points."pytest11"]`：`auto_ai_selfheal = "selfheal.plugin.pytest_plugin"`，并刷新本地可编辑元数据。
- **`src/selfheal/plugin/__init__.py`**：PEP 562 懒 `__getattr__` 导出 `HealingPage` / `HealingFrameLocator`。
- **`src/selfheal/plugin/pytest_plugin.py` 顶层导入红线**：仅允许标准库（`__future__`、`contextlib`、`json`、`os`、`re`、`warnings`、`pathlib.Path`、`typing.Any`）与 `pytest`；顶层严禁导入 `playwright`、`sqlite3`、`PIL`、`libcst`、`fastembed`、`openai`、`numpy`、`bs4`、`pydantic`、`yaml` 及 `selfheal.{config,engine,collect,agent,knowledge,llm,reporting}`。

#### 2. CLI 参数、兼容别名与严格休眠边界

| 正式参数（推荐） | 兼容别名（输出 `DeprecationWarning`） | 语义 |
| --- | --- | --- |
| `--selfheal` | — | 显式启用自愈插件 |
| `--selfheal-disable` | `--no-selfheal` | 显式强制关闭自愈（最高优先级） |
| `--selfheal-trace` | `--trace-healing` | 启用 Playwright trace 录制 |
| `--selfheal-no-trace` | `--no-trace-healing` | 关闭 Playwright trace 录制 |
| `--selfheal-config <path>` | — | 指定 `settings.yaml` 路径 |

- **幂等注册 `register_cli_options(parser)`**：检查是否已注册防 `pytest11` 与 `tests/conftest.py` 冲突。
- **兼容别名告警**：旧别名采用独立 `dest`（`legacy_no_selfheal` / `legacy_trace_healing` / `legacy_no_trace_healing`），仅显式传入时在 `pytest_configure` 发 `DeprecationWarning`。
- **休眠判定 `is_plugin_active(config) -> bool`**（纯轻量、不触发重导入）：
  1. 传了 `--selfheal-disable` / `--no-selfheal` → `False`；
  2. 传了 `--selfheal` → `True`；
  3. 传了 `--selfheal-config <path>` → 仅在该路径存在且轻量解析配置 `healing.enabled` 为 `True` 时激活；
  4. 其余默认情况 → **完全休眠（`False`）**！`pytest_sessionstart` / `pytest_sessionfinish` 立即 return，零目录/DB/报告写入、零重模块导入。
- **受控清理 `ev-*.webp`**：仅在 `is_plugin_active(config)` 为 `True`、显式传 `--selfheal`、非 xdist worker 且非 `--collect-only` 时，于 `pytest_sessionstart` 清理 `evidence_dir` 内仅匹配 `ev-*.{webp,png,jpg}` 前缀的历史取证图。

#### 3. 精简公开夹具与仓内 `tests/conftest.py` 隔离

- **插件公开夹具仅收敛为 2 个**（其余中间夹具 `_selfheal_knowledge` / `_selfheal_browser_manager` / `_selfheal_context` 均带下划线前缀）：
  1. **`selfheal_settings`**（session）：惰性加载配置并应用 CLI 覆盖；休眠态返回 `enabled=False` 配置。
  2. **`healing_page`**（function）：
     - 外部激活态（`is_plugin_active(config)` 为 `True`）：自包含创建上下文与 `HealingPage`（绝不覆写 `pytest-playwright` 的 `page`），并向 `config._selfheal_reporters` 登记 reporter，会话结束由插件写出 `dashboard.html` + `healing-records.json`（支持 xdist 分片汇总）；
     - 外部休眠态（`is_plugin_active(config)` 为 `False`）：即使被显式请求，仅返回原生 Playwright `Page`（不建知识库、不登记 reporter、不落任何报告/DB 文件！）。
- **本仓库 `tests/conftest.py` 边界**：
  - 保留本仓专属能力：`_e2e_baseline_guard`、`_allure_auto_labels`、`_reset_circuit_breakers`、`disabled_page`、`offline_healing_page`、4 个票多星 `booking_*` 夹具、全部既有单测导入符号，**以及本仓自身的 `pytest_sessionfinish` 报告汇总（通过 `config._selfheal_reports_finalized` 与插件互斥去重）**，确保本仓现有不传 `--selfheal` 的 `pytest -m "e2e ..."` 命令照常产出 `reports/dashboard.html` 与 `healing-records.json`，零回归。

---

## 四、文件变更清单

| 模块 | 文件路径 | 变更类型 | 变更摘要 |
| :---: | --- | :---: | --- |
| **P2-1** | `src/selfheal/contracts.py` | 修改 | 新增 `normalize_frame_chain`（防撕裂 `div >> iframe`）/ `format_frame_chain`，扩展 `resolve_playwright_locator(..., frame_chain=())` |
| **P2-1** | `src/selfheal/dom/{parser,selector_builder,fingerprint,extractor,compact,__init__}.py` | 修改 | `Element.in_shadow`、Shadow AccName（`el.getRootNode()`）与跨宿主 `tag_path`、`is_xpath_selector` 禁 XPath、`[shadow]` 标记、`compute_repair_key(..., frame_chain=)` |
| **P2-1** | `src/selfheal/collect/collector.py` | 修改 | `resolve_real_frame`（`real_frame is None` 立即跳过 `target_fl` 防 30s 卡死）、`(scope, sel)` 跨帧安全遮罩、`Scene.frame_chain`、跨帧 `capture` / `capture_dom` / `capture_element_clip` |
| **P2-1** | `src/selfheal/knowledge/{schema,base,sqlite_store,store}.py` | 修改 | `SCHEMA_VERSION = 3`（`2 → 3` 补 `frame_chain` + 4 列 `idx_repairs_unique`）、双端 `frame_chain` 强过滤 |
| **P2-1** | `src/selfheal/engine/healing_locator.py` & `src/selfheal/plugin/healing_page.py` | 修改 | `HealingFrameLocator`、`HealingPage.frame_locator()`、`HealingLocator`（含 `_chain()`）跨帧透传与帧内重试 |
| **P2-1** | `src/selfheal/agent/{context,diagnose_llm,fix_generator,persistence,orchestrator}.py` & `agent/strategies/semantic.py` | 修改 | 全链路 `frame_chain`（含 `handle_reuse_failure` 与 `SemanticStrategy`）、Shadow DOM 对 `LLMDiagnoser` 可见、L1/L3 帧强校验、Shadow 禁 XPath、纯 Shadow 页指纹 |
| **P2-3** | `src/selfheal/config.py` & `config/settings.example.yaml` | 修改 | 新增 `CalibrationBucketParams`（`platt_a > 0`、`iso_x` 严格递增）/ `CalibrationConfig`（仅全局 `prob_threshold` / `prob_early_accept` + `uncalibrated_prob_cap` + `buckets`，默认 `enabled=False`） |
| **P2-3** | `src/selfheal/agent/{confidence,fix_generator,persistence}.py` & `agent/strategies/base.py` | 修改 | `RepairCandidate.raw_confidence` / `is_calibrated`、`apply_bucket_calibration`、向量版本强分桶、双通道隔离 + 条件早接受 + 原分防错杀复核 |
| **P2-3** | `scripts/calibrate_confidence.py` & `scripts/label_eval_cases.py` | 新增 / 修改 | 纯 `numpy` 三档防过拟合校准（Platt `a > 0` + PAVA 同 `x` 合并 + 5-Fold CV 双门槛）+ 7 键对齐 |
| **P2-2** | `pyproject.toml` & `src/selfheal/plugin/__init__.py` & `src/selfheal/plugin/pytest_plugin.py` | 修改 / 新增 | 注册 `pytest11`、PEP 562 懒导出、默认休眠零重导入插件、仅公开 `selfheal_settings`/`healing_page`、`--selfheal-*` + 旧别名 `DeprecationWarning`、显式 `--selfheal` 清理 `ev-*.webp` |
| **P2-2** | `tests/conftest.py` | 修改 | 复用插件选项注册与分片助手，保留仓内守卫、票多星夹具、全部既有符号与本仓 E2E 报告汇总 |
| **测试** | `tests/e2e/pages/iframe_shadow_page.html` & `tests/e2e/test_stage5_iframe_shadow_e2e.py` | 新增 | 同结构双 `iframe` 互斥、嵌套 `iframe`、链式帧内定位、跨域/detached 快速降级、跨帧密码框遮罩、嵌套 open Shadow DOM 穿透与零 XPath |
| **测试** | `tests/unit/test_stage5_iframe_shadow_and_migration.py`、`test_stage5_calibration.py`、`test_stage5_pytest_plugin.py` | 新增 | `2 → 3` 并发迁移与帧内 `handle_reuse_failure`、三档校准数学门控与双通道防成本爆炸/防错杀、`pytester.runpytest_subprocess` 真实 `pytest11` 休眠零重导入与启用实测 |

---

## 五、阶段 5 验收门禁

1. **`P2-1` 门禁**：真实 Chromium E2E 全绿（双同结构 `iframe` L1 互斥、嵌套 `iframe`、链式帧定位、跨域/不可达快速降级、跨帧密码框遮罩含坏遮罩降级、嵌套 open Shadow DOM 穿透零 XPath）；SQLite `2 → 3` 并发迁移零锁错、4 列唯一索引生效、主 frame L1 键逐字同形、Memory/SQLite 全量一致、帧内 `handle_reuse_failure` 精确归因。
2. **`P2-3` 门禁**：单测全覆盖 `<50` / `50–199` / `>=200`（Platt `a > 0` 守卫、PAVA 同 `x` 合并、双门槛 `cv_ece_gain >= 0.01` & `max_fold_ece_degradation <= 0.02` 与回退）、全同类保护、`(semantic_l25/l3, embedding_version)` 严格隔离、双通道隔离 + 条件早接受 + `raw_confidence` 防错杀；对当前真实离线样本跑通 `scripts/calibrate_confidence.py` 诚实输出 `uncalibrated`。
3. **`P2-2` 门禁**：使用 **`pytester.runpytest_subprocess`** 在干净子进程验证真实 `pytest11` 自动发现、默认休眠 `pytest --collect-only` 零重模块进 `sys.modules`、零 DB/报告产物、显式 `--selfheal` 零配置跑通、旧别名触发 `DeprecationWarning`、仅清理 `ev-*.webp` 不伤其他文件，且本仓无 `--selfheal` 的 `pytest -m "e2e ..."` 照常产出看板。
4. **全局收官门禁**：`ruff check .`、`ruff format --check .`、marker 门禁（exit 5）、`pytest -m unit`（含分层/编码/严格配置及无 `fastembed` 隔离）、`pytest -m "e2e and not booking and not live and not ab"`、阶段 5 离线快照回归（`ngram` & `fastembed`）全部零劣化；完成 `README.md`、`docs/architecture.md`、`docs/decisions.md`（`D34`）、`AGENTS.md` 与 `E:\Project\docs-study\AutoAiSelfHeal\` 双轨终版同步（不提交镜像仓）。
