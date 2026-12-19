# AutoAiSelfHeal 演进设计计划方案（v4.1 定稿）

> **规划范围**：P0（3 项）+ P1（4 项）+ P2（3 项），共 **10 项需求**（不含 P3）。  
> **版本状态**：v4.1（定稿——已合入全部 16 项审阅修订 + 11 条工程补丁，契约、迁移、基准、并发、隐私与插件边界全部收口）。  
> **基准仓库**：`e:\Project\AutoAiSelfHeal`

---

## 一、v3 → v4 修订清单（16 项审阅闭环表）

| 审阅编号 | 归属阶段 | 原 v3 问题 | v4 明确改法 |
| :---: | --- | --- | --- |
| **一.1** | 阶段 1 | `CallSite` 与 `HealingRecord.defined_at: dict` 类型未对齐；阶段 1 验收未排除阶段 4 预留字段 | `HealingRecord` 统一存 `CallSite \| None`（序列化边界再转 `dict`），`test_nodeid` 独立挂在 `HealingRecord`；阶段 1 门禁明确白名单仅校验 `defined_at` / `invoked_at` / `test_nodeid` / `class_name`。 |
| **一.3** | 阶段 3 / 5 | 原路线提及 `frame_chain` 前移或缺乏并发锁；`fastembed` 缺离线缓存探测 | 阶段 3 使用 **`BEGIN IMMEDIATE` + `PRAGMA user_version`（`1→2`）+ `PRAGMA table_info`** 幂等迁移，严格只加本阶段列并**撤出 `frame_chain`**（留阶段 5 走 `2→3`）；`FastEmbedClient` 初始化补本地缓存探测与断网降级。 |
| **一.4** | 阶段 1 / 3 / 5 | `LocatorSpec.chain` 未定义结构、序列化及与 `frame_chain` 关系；`locator_kind` 阶段 1–2 生命周期未明说 | 定义 `chain` 为同帧内子定位器链（`.locator()` / `.get_by_*()` / `.nth()` / `.first` / `.last` / `.filter()`），明确非空 `canonical_selector()` 拼接格式，与跨帧 `frame_chain` 独立正交；明示 `locator_kind` 在阶段 1–2 仅存内存 DTO 与审计/简报 JSON，阶段 3 随 `1→2` 入库。 |
| **二.6** | 阶段 2 | LLM/VLM 录放缓存未明确落盘目录、`.gitignore`、脱敏及边界 | 缓存落盘 `.cache/llm-replay/` 并加入 `.gitignore`（不进版本库）；录制前复用 `mask` 规则对图像/文本脱敏；明确声明：**回放仅保证调用可复现，不代表正确性标签**。 |
| **二.7** | 阶段 5 | 只增 `frame_chain` 数据库列，未纳入 L1 `repair_key` 或命中校验 | 明确主 frame（`frame_chain == ()`）保持旧 `repair_key` 同形兼容；非空 `frame_chain` 纳入 `repair_key` 哈希，且 L1 命中时强制校验 `case.frame_chain == current_frame_chain`。 |
| **二.8** | 阶段 5 | 置信度校准按策略键合并多阶段样本，混入 `ngram` 与 `fastembed` 截然不同的分布 | 对 `semantic_l25` 与 `semantic_l3` 强制按 **`(strategy, embedding_version)`** 分桶过滤，仅使用目标向量版本样本拟合。 |
| **二.9** | 阶段 3 | `knowledge_admin --reindex` 未说明与在线并发读库的事务隔离 | 启用 SQLite WAL 模式，在 **`BEGIN IMMEDIATE` 单事务内**批量重编码回填；在线查询严格按 `embedding_version` 过滤，版本不匹配时自动降级。 |
| **二.10** | 阶段 5 | `--selfheal` 命名与 `README.md` 现有 `--no-selfheal` / `--trace-healing` 口径不一致 | 插件新增 `--selfheal`（显式开启开关）与 `--selfheal-*` 前缀规范参数；保留 `--no-selfheal` / `--trace-healing` / `--no-trace-healing` 作为兼容别名并输出 `DeprecationWarning`。 |
| **二.11** | 阶段 4 / 5 | Before 图 `mask` 缺少失败兜底，且未注明跨 `iframe` 局限 | `page.screenshot(mask=...)` 包裹 `try/except` 降级（失败记 warning 并抓无遮罩截图，绝不阻断流程）；要求 `mask` 为独立稳定选择器，并在阶段 5 补 `iframe` 作用域遮罩。 |
| **三.#6** | 阶段 2 | 3 类“启发式必败”场景缺乏自检断言，可能悄悄被 L2 命中 | 每个“启发式必败”用例附带显式自检断言：`not l2_candidates or max(score) < l2_threshold`。 |
| **三.#7** | 阶段 2 | 静态 `dom_snapshot` 会丢失 React 运行时 `aria-*` / 受控状态 | 离线快照直接保存浏览器运行 `_NATIVE_ATTRS_JS` 后的**结构化 `Element` 列表 JSON**，并在基线报告注明离线适用范围 + 附在线/离线分数相关性锚点。 |
| **三.#13** | 阶段 4 | LibCST 直接替换类常量 `BTN = "#old"` 未统计同文件多处引用 | LibCST 做模块内引用计数：单引用自动改常量；多引用默认仅改调用点或保守跳过，并在草稿 PR 正文列出**全部引用行号**。 |
| **一.1（口径）** | 阶段 2 / 3 | 阶段 2 离线报告提前列出 L2.5，但 L2.5 到阶段 3 才启用 `fastembed` 实现 | 阶段 2 离线报告将 `L2.5` 显式标为 **`N/A (stage 3)`**（同时 `L4` 标为 `N/A (offline)`）；阶段 3 开启 `fastembed` 后产出 `L2.5` 实测列。 |
| **四.1** | 阶段 4 | 跨类型改写搬运 `get_by_role` kwargs 会在运行期报 `TypeError` | `code_patcher.py` 使用**参数白名单迁移**（仅保留 `description` / `fallback`），丢弃 `name` / `exact` / `level` 等原参数；含复杂过滤参数则保守跳过。 |
| **四.3 / 四.4** | 阶段 4 | 公开页面隐私泄露风险 + DOM 注入高亮框触碰 React 重渲染 | 复用 Playwright `page.screenshot(mask=...)` 遮罩密码等敏感字段，trace 永不附进 PR；After 采用 `clip` 截干净局部图 + **Pillow 图像层画框**（零 DOM 副作用）。 |
| **四（4条）** | 阶段 2 / 3 / 5 | 缺 CV-ECE 切换门槛、变异唯一性校验、人工标注存储协议、L1/L3 统一负反馈明示 | ① CV-ECE 切换需 `gain >= epsilon` 且折间稳定；② 变异后强制校验 `expected_selector` 唯一命中；③ 阶段 2 定义 `human_label: true \| false \| null` 存储与标注脚本入口；④ 显式写明 **L1 精确命中与 L3 历史检索复用失败**均触发同一保守负反馈路径。 |

---

## 二、整体阶段与依赖图（v4）

```text
阶段 1（契约、双栈归因与语义感知地基）
  P0-2 CallSite 双栈归因 + heal_brief 补全
  P0-1 LocatorSpec（chain 正交、CSS 零破坏）+ get_by_*（.native）+ 浏览器 W3C AccName
        │
        ▼
阶段 2（双口径基准、结构化离线快照集与录放缓存）
  P0-3 冷库/二次漂移基准（含 L2 必败断言）+ 结构化 Element 快照 + 人工标注协议 + 录放缓存 + 正交度量口径
        │
        ├─────────────────────────────────────────────────────────┐
        ▼                                                         ▼
阶段 3（WAL 版本迁移、保守负反馈与 fastembed v2）        阶段 4（隐私取证看板与白名单 LibCST 补丁闭环）
  P1-1 user_version(1→2) + L1/L3 统一保守负反馈与衰减      P1-4 try/except mask + Pillow 离屏画框看板 + Trace 隔离
  P1-2 fastembed(断网降级) + L2.5 + WAL --reindex 回填     P1-3 LibCST 白名单参数迁移 + 常量引用计数 PR
        │                                                         │
        └────────────────────────────┬────────────────────────────┘
                                     ▼
阶段 5（跨帧/Shadow DOM、分桶三档校准与休眠式插件交付）
  P2-1 user_version(2→3) frame_chain（入 L1 键）+ FrameLocator + iframe mask + Shadow DOM（禁 XPath）
  P2-3 按 (strategy, embedding_version) 分桶 + 三档门控校准（<50 / 50–199 / >=200 折间稳定）
  P2-2 默认休眠 pytest11 插件（--selfheal & --selfheal-* + 兼容别名）+ 零副作用 pytester 验收
```

> **并行说明**：阶段 3 与阶段 4 均直接依赖阶段 2 产物，彼此无硬依赖，可串行亦可两路并行推进。

---

## 三、分阶段详细设计方案

### 阶段 1：契约、双栈归因与语义感知地基（`P0-2` + `P0-1`）

#### 1. 目标
确立跨层中立契约（`CallSite`、`LocatorSpec`），解决 POM 封装场景下“定位器定义行与动作执行行分离”的归因失真问题，填平 `heal_brief.py` 缺失字段，并使框架原生支持 `get_by_*` 与 W3C Accessible Name 感知。

#### 2. 核心契约与生命周期约定
- **`src/selfheal/contracts.py`**（仅依赖标准库，守住分层铁律）：
  - **`CallSite`**：
    - 字段：`file: str`、`line: int`、`function: str = ""`、`class_name: str | None = None`。
  - **`LocatorSpec`**：
    - 字段：`kind: Literal["css", "xpath", "role", "text", "label", "placeholder", "testid"]`、`value: str`、`options: dict[str, Any] = field(default_factory=dict)`、`chain: tuple[dict[str, Any], ...] = ()`。
    - **`chain` 定义（与阶段 5 `frame_chain` 严格正交）**：`chain` 仅描述**同一 frame 内部**的子定位器链操作（支持 `.locator()`、`.get_by_*()`、`.nth()`、`.first`、`.last`、`.filter()`），每个节点保存规范化操作字典（如 `{"op": "nth", "index": 1}`、`{"op": "role", "value": "button", "options": {"name": "删除"}}`）；跨 `iframe` 边界由阶段 5 独立字段 `frame_chain` 承担，二者互不混杂。
    - **`canonical_selector()` 序列化规则**：
      - 当 `kind == "css"` 且 `chain == ()` 时：**原样返回 `value`**（与现有 CSS L1 `repair_key` 逐字同形，确保历史库 100% 平滑兼容）；
      - 当 `kind != "css"` 且 `chain == ()` 时：生成确定性规范串，例如 `role:button[name="提交"]`、`label:用户名`、`placeholder:请输入手机号`、`text:立即下单`、`testid:submit-btn`、`xpath://button[@id="ok"]`；
      - 当 `chain != ()` 时：按 `<root_canonical> >> <op1_canonical> >> <op2_canonical>` 拼接（如 `.order-item >> nth(1) >> role:button[name="删除"]`）。
- **`src/selfheal/reporting/hooks.py`**（`HealingRecord` 扩展，均带默认值零破坏）：
  - `defined_at: CallSite | None = None`（`page.locator(...)` / `get_by_*` 构造点）
  - `invoked_at: CallSite | None = None`（动作失败进入自愈触发点）
  - `test_nodeid: str | None = None`（优先从 pytest fixture `request.node.nodeid` 获取；仅在兜底读 `PYTEST_CURRENT_TEST` 时按正则 `re.sub(r"\s+\((?:setup|call|teardown)\)$", "", raw)` 剥离末尾阶段后缀，并补单测覆盖）
  - `locator_kind: str = "css"`
    - **生命周期说明**：`locator_kind` 在阶段 1–2 **仅驻留内存 DTO（`LocatorSpec`/`HealingRecord`）与审计/简报/修复建议 JSON**，不写入 SQLite；阶段 3 随 SQLite `user_version 1 → 2` 迁移正式落库持久化。
  - 阶段 4 预留字段：`before_image: str | None = None`、`after_image: str | None = None`、`trace_path: str | None = None`。
  - 序列化约定：`HealingRecord` 内部始终持有 `CallSite | None` 类型对象，仅在 `asdict(rec)` / JSON 落盘边界转为普通 `dict`（读取 JSON 时反序列化或按字典安全兼容）。

#### 3. 涉及模块与实现要点
- **`src/selfheal/plugin/healing_page.py` & `src/selfheal/engine/healing_locator.py`**：
  - 代理 `get_by_role`、`get_by_label`、`get_by_placeholder`、`get_by_text`、`get_by_test_id`，构造对应 `LocatorSpec` 并返回 `HealingLocator`。
  - **复用 `.native` 逃生口**：所有 `get_by_*` 返回的代理统一支持 `HealingLocator.native` 解包供原生 Playwright `expect()` 使用，并同步更新 `README.md` FAQ（补充 `expect(page.get_by_*(...).native)` 示例）。
  - **双栈提取**（纯 `engine/` 实现，跳过 `selfheal/` 包栈帧）：`HealingLocator.__init__` 捕获 `defined_at`（含 POM `class_name`）；`_run_action_with_healing` 触发自愈时捕获 `invoked_at`；仅经中立 DTO 向上传递，不违反分层约束。
- **`src/selfheal/dom/parser.py` & `src/selfheal/agent/strategies/heuristic.py`**：
  - **浏览器端直算 W3C AccName**（不依赖 `aria_snapshot()` 做脆弱节点对齐）：在 `_NATIVE_ATTRS_JS` 遍历 DOM 候选元素时，同步按 **W3C AccName 核心优先级**（`aria-labelledby` → `aria-label` → `<label for>` / 祖先 `<label>` → `placeholder` / `title` / `alt`）直接算出每个元素的 `accessible_name`，天然与 DOM 节点 1:1 对齐且零额外 IPC；`Element` 同步扩展 `accessible_name` 字段，静态 HTMLParser 同步解析 `<label for>` 与祖先 `<label>` 映射。
  - `HeuristicStrategy` 将 `accessible_name` 纳入强包含与词元匹配打分，直接解决 React 受控 `<input>` 无 `innerText` 的问题；`aria_snapshot()` 若需引入仅作为可选紧凑上下文供 LLM prompt 使用。
- **`scripts/heal_brief.py`**：
  - 消费 `defined_at`、`invoked_at`、`test_nodeid` 与 `class_name`，真实填充「模块 / 写法」「Page 或层」「失败阶段」字段。

#### 4. 阶段 1 验收门禁
- **字段白名单门禁**：阶段 1 仅验收 `defined_at`、`invoked_at`、`test_nodeid`、`class_name` 与 `locator_kind` 的准确采集与简报展示（明确排除阶段 4 预留的 `before_image`、`after_image`、`trace_path`）；
- POM 类常量 / `__init__` 定义 + 独立业务方法触发失效的单元测试中，`defined_at` 与 `invoked_at` 精确指向两处不同行号；
- `kind == "css"` 零链条件下 `canonical_selector()` 与历史 `repair_key` 完全一致，历史回归零破坏；
- `get_by_*`（含链式 `chain` 与 `.native`）及绑定 `<label>` 的受控输入框自愈 unit + e2e 通过；`tests/unit/test_layering.py`、`ruff check .`、`ruff format --check .` 全通过。

---

### 阶段 2：双口径评测基线、结构化离线快照集与录放缓存（`P0-3`）

#### 1. 目标
解决当前 10+4 基准集 100% 由 L2 启发式命中导致的 L3/L4 盲区，构建**可运行、可复现、与阶段 3–5 演进严格对齐**的离线+在线双轨基准与人工标注协议。

#### 2. 核心设计
- **在线 E2E 双口径基准**（`tests/e2e/test_ab_scenarios.py`、`tests/e2e/test_ab_booking_scenarios.py`）：
  - **口径 A（冷库零样本挑战）**：新增 3 类“启发式必败”场景——① 同义文案改版（无 `testid`/词元重叠）；② 无文案纯图标按钮改版（需 L4 视觉）；③ 多同类按钮列表项链式定位（`.item` + `get_by_role("button", name="删除")`）。
  - **口径 B（L3 跨版本二次漂移挑战）**：独立测试集——预置历史修复案例并刻意改变外层容器路径使 L1 `repair_key` 失效，再以同义改版/不同表达触发查询，专门测量 L3 检索召回率与误愈率。
  - **启发式必败自检断言**：每个“启发式必败”构造与真实用例在运行前/测试内必须附带显式断言：**`not l2_candidates or max(score) < l2_threshold`**，防止测试数据意外被 L2 启发式短路导致假对照。
- **结构化离线 DOM 快照评测集 & 变异门禁**：
  - **直接保存浏览器运行时结构化元素**：离线快照不再仅存易失 React 运行时状态的静态 HTML，而是直接存储由浏览器端 `_NATIVE_ATTRS_JS` 采集输出的**结构化 `Element` 列表 JSON**（保留运行时 `accessible_name`、动态 `aria-*` 与受控状态），辅以页面元数据。
  - **变异唯一性强制校验**：任何批量 DOM 变异脚本在写入离线评估集前，必须校验 `expected_selector` 在当前快照候选集中**唯一命中（`match_count == 1`）**，不唯一或无命中的无效变异直接丢弃。
  - **离线报告能力边界约定**：阶段 2 离线评估脚本覆盖 **`L1` / `L2` / `L3-local`**，其中 **`L2.5` 显式标注为 `N/A (stage 3)`**（阶段 3 实现 `fastembed` 后产出该列实测值），**`L4` 显式标注为 `N/A (offline)`**。基线报告同步注明离线快照适用范围，并附一组「在线 E2E 分数 vs 离线元素快照分数」的相关性锚点。
  - **人工标注存储与 CLI 入口**：定义样本统一结构（`sample_id`, `strategy`, `embedding_version`, `raw_confidence`, `expected_selector`, `predicted_selector`, **`human_label: true | false | null`**），新增只读/交互标注脚本 `scripts/label_eval_cases.py`，为阶段 5 校准提供规范真值源。
- **LLM / VLM 确定性录制/回放缓存**：
  - 缓存目录统一设为 **`.cache/llm-replay/`**，同步加入 **`.gitignore`**（绝不提交至代码仓）。
  - 录放键分双模式：离线固定快照用 `sha256(provider + model + canonical_messages + canonical_image_bytes)`；在线 E2E 基准需冻结动画/光标并用 `sha256(provider + model + canonical_messages + scenario_id)`（可选 dHash 汉明距离匹配索引）；支持环境变量/配置 `off | record | replay`。
  - **文本与图像双重脱敏边界**：在录制过滤器中内置可配置脱敏正则表（默认替换 11 位手机号、邮箱、订单号 `ORD-\w+`、Bearer/Token 凭据），写盘前对 prompt 文本与经 `mask` 遮罩后的图像双重脱敏；在工具 docstring 与文档中明确声明：**「回放仅保证模型调用输出的可复现性，不代表真值/正确性标签（human_label）」**。
- **唯一事实源口径重构（`docs/architecture.md`）**：
  - 将「可复现度量与口径」表拆分为**正交两区**：
    1. **运行时真实指标**：`success_rate`、真自愈 vs Flaky、`escalate` 人工升级率、真实请求数成本 `cost_summary`；
    2. **受控基准评测指标**：口径 A（冷库零样本）、口径 B（L3 跨版本漂移）、离线结构化快照集（L1 / L2 / L2.5 / L3-local）。

#### 3. 验收门禁
- 全部“启发式必败”用例通过 `not l2_candidates or max(score) < l2_threshold` 自检；
- 离线快照脚本无网、无浏览器运行通过，基线报告 `L2.5` 标 `N/A (stage 3)`、`L4` 标 `N/A (offline)`，并归档升级前 `NgramEmbedding` 基准至 `docs/evidence/`；
- `.cache/llm-replay/` 在 `.gitignore` 生效且 L4 录制→离线回放单测通过；`docs/architecture.md` 完成正交双区更新。

---

### 阶段 3：并发安全迁移、保守负反馈与 `fastembed` v2（`P1-1` + `P1-2`）

#### 1. 目标
建立正规事务化、并发安全的 SQLite 版本迁移框架；实现同时覆盖 L1 与 L3 复用失败路径的保守负反馈；落地断网可控降级的 `fastembed` ONNX 向量引擎、L2.5 零样本打分与 WAL 原子重索引工具。

#### 2. 核心设计
- **SQLite 并发安全版本迁移（`user_version 1 → 2`）**（`src/selfheal/knowledge/sqlite_store.py`、`store.py`、`schema.py`）：
  - 连接初始化启用 **`PRAGMA journal_mode=WAL`** 与合理 `busy_timeout`。
  - 所有 DDL 升级封装在 **`BEGIN IMMEDIATE` 事务 + `PRAGMA user_version` + `PRAGMA table_info(repairs)` 幂等列校验**中，彻底杜绝 `pytest-xdist` 多 worker 并发启动撞 `ALTER TABLE`。
  - `user_version 1 → 2` 严格只加本阶段消费的 3 列：**`fail_count INTEGER DEFAULT 0`、`last_fail_at TEXT`、`locator_kind TEXT DEFAULT 'css'`**（完成阶段 1 DTO 中 `locator_kind` 的正式入库；**`frame_chain` 不在此列，明确留给阶段 5 `user_version 2 → 3`**）。
- **L1 / L3 统一保守负反馈与正向衰减**（`src/selfheal/agent/persistence.py`、`fix_generator.py`、`knowledge/`）：
  - **显式双入口覆盖**：明确规定无论是 **`L1` 精确键/旧式复用（`Lookup` 命中）**还是 **`L3` 语义检索复用（`SemanticStrategy` 命中）**，只要复用修复后重试动作仍失败，均进入同一负反馈裁决函数 `handle_reuse_failure(...)`。
  - **保守过滤原则（宁漏勿错）与环境回写开关**：新增配置 `knowledge.write_negative_feedback: bool = True`（支持环境变量覆写），不稳定 CI 流水线可显式设 `false`，避免 flaky 失败污染共享知识库。开启时须同时满足以下全部条件才递增 `fail_count`：① 规则/LLM 诊断归类为定位类故障（`not_found` / `covered` / `not_interactive` / strict-mode 多命中）；② 诊断自身置信度达到明确门限且现场 DOM/元素上下文采集完整；③ `Scene.network_errors` 无后端 5xx/断连/超时异常。否则（例如疑似 SPA 接口 200 业务异常卡顿或诊断不确定）**不记负反馈**。
  - **正向衰减恢复**：知识条目每次被成功复用且验证通过时，执行 **`fail_count = max(0, fail_count - 1)`**，防止偶发波动永久封杀高价值案例。
  - 生效阈值：`fail_count >= 2` 自动撤销 `is_verified`，检索打分权重乘 `(0.7 ** fail_count)`；`knowledge_admin.py --stats` 展示高失效统计与可选清理条件。
- **`fastembed` 本地 ONNX v2 + L2.5 + WAL 原子 `--reindex`**（`pyproject.toml`、`config.py`、`llm/embedding.py`、`factory.py`、`agent/strategies/semantic.py`、`scripts/knowledge_admin.py`）：
  - `pyproject.toml` 新增可选依赖 `semantic = ["fastembed>=0.3"]`。
  - `FastEmbedClient`（默认 `BAAI/bge-small-zh-v1.5`，`embedding_version = "v2-fastembed-<model>-sem2"`）初始化执行**本地模型缓存探测**；缺包、本地无缓存且断网或加载抛错时，记录明确 warning 并**安全降级回 `NgramEmbedding`**。
  - **L2.5 零样本候选打分**（`healing.zero_shot_semantic`）：当 L2 与 L3 未短路且使用真实语义向量后端时，对 `description` 与候选 `text + accessible_name` 计算余弦相似度，高分唯一命中即可截胡免调 LLM；阶段 2 离线报告中 `L2.5` 列由 `N/A (stage 3)` 切换为真实实测指标。
  - **`knowledge_admin.py --reindex`**（支持 dry-run + `--apply`）：在 WAL 模式下采用「事务外按 **200 条/批**计算向量 + **`BEGIN IMMEDIATE` 短事务写入**」策略，配合 `busy_timeout=5000` 与写冲突重试批量更新 `embedding` / `embedding_version`；在线并发读库始终按当前 `embedding_version` 过滤行，读取过程中若遇到尚未重编码的不匹配行直接安全跳过并走降级策略（读写零阻塞、零混算）。

#### 3. 验收门禁
- 多进程并发初始化同一旧版 SQLite 数据库压测 0 锁报错；
- 内存 & SQLite 双端一致性覆盖 `fail_count`、`locator_kind`、L1 与 L3 双路径负反馈触发、`write_negative_feedback=false` 开关拦截、低置信/不完整现场豁免、成功 `-1` 恢复及 `fail_count >= 2` 撤销 `is_verified`；
- `FastEmbedClient` 断网无缓存自动降级单测通过；`--reindex` 200 条分批短事务与并发读压测通过；
- **阶段 3 双条独立回归验收门禁**：① 默认 `ngram` 跑阶段 2 离线集输出至 `regression-stage3-ngram/` 验证迁移零劣化；② 显式开启 `fastembed` 跑同集另存为 `baseline-v2-fastembed/`（严禁覆盖 v1 基线）并量化对比 L2.5 / 口径 B L3 召回提升。

---

### 阶段 4：隐私取证看板与白名单 LibCST 补丁闭环（`P1-4` + `P1-3`）

#### 1. 目标
升级看板为轻量、脱敏、零 DOM 副作用的可视化审阅台；构建按模块引用分析、跨类型参数白名单迁移的安全 LibCST 代码补丁草稿 PR 闭环。

#### 2. 核心设计
- **P1-4 隐私脱敏、离线 Pillow 高亮与轻量化看板**（`collect/collector.py`、`engine/healing_locator.py`、`reporting/dashboard.py`）：
  - **独立稳定 `mask` + `try/except` 降级**：直接复用阶段 2 统一归属的 `browser.screenshot_mask_selectors: list[str] = ["input[type='password']"]`（文档要求须为独立稳定的单定位器，不另起重复配置键）。调用 `page.screenshot(mask=...)` 一律包裹 **`try/except` 兜底**：若某个 mask 定位器超时/报错/匹配异常，记一条 `warning` 并退回无该问题定位器的截图或干净截图，**绝不因遮罩失败阻断测试与取证主流程**（阶段 5 扩展进 `iframe` 作用域）。
  - **Trace 隔离**：Trace 路径仅在报告与审阅面板提供只读路径/查看命令，**`propose_pr.py` 严禁将 trace `.zip` 附进任何 PR**，避免泄露敏感网络载荷。
  - **零 DOM 副作用截图策略**：
    - **Before**：失败瞬间直接对当前视口截全图（不画框），经 Pillow 压为 WebP/JPEG（目标 20–50KB）落盘至 `reports/evidence/<id>-before.webp`。
    - **After**：新定位器验证命中后读取元素 `bounding_box`，用 `page.screenshot(clip=..., mask=...)` 截取带 padding（如 80px）的**干净局部图**——**严禁向页面注入临时高亮 DOM 边框**（防止触发 React 重渲染污染现场）；由 **Pillow 在图像层直接绘制高亮框**并压缩落盘为 `<id>-after.webp`。
  - **看板展示**：审计行点击展开取证对比区（Before 视口图 + After 局部高亮图 + `defined_at`/`invoked_at` 源码坐标 + `playwright show-trace` 一键复制）；默认采用相对路径外链避免 HTML 体积失控，并提供 `render_dashboard(..., embed_images=False)` / `--embed-images` 按需输出单文件版。
- **P1-3 白名单参数迁移 + 引用计数 LibCST 补丁闭环**（新增 `src/selfheal/reporting/code_patcher.py`，集成 `fix_proposals.py` 与 `propose_pr.py`）：
  - `libcst` 为可选依赖（缺失时自动退回原 Markdown 建议模式）；仅处理 `verified=True` 且高置信真自愈记录，优先读取 `defined_at`（回退 `invoked_at`）。
  - **跨类型参数白名单迁移**：当原代码为语义定位器（如 `page.get_by_role("button", name="旧", exact=True, description="提交")`）而新定位器为 CSS 时，使用 LibCST 重写整段调用为 `page.locator('[data-testid="new"]', description="提交")`：**仅白名单保留 `description` 与 `fallback` 关键字参数**，强制丢弃 `name` / `exact` / `level` / `checked` / `pressed` 等语义专用参数；若原调用含 `.filter(...)`、嵌套复杂参数或动态表达式，则**保守跳过**并记录明确跳过原因。
  - **模块内类/模块常量引用计数**：若 `defined_at` 指向类常量或模块常量赋值（如 `SUBMIT_BTN = "#old"`），LibCST 先扫描整个模块 AST 统计该常量的实际引用次数与行号：
    - **单处引用**：直接就地更新常量字面量；
    - **多处引用（>= 2）**：默认策略定死为**保守跳过**并在草稿 PR 正文中**完整列出该常量的全部引用位置（行号清单）**交人工决断；「仅改写失效调用点」作为显式 `--patch-multi-ref` 选项按需开启。
  - **语法与安全底线**：应用补丁前强制执行 `ast.parse` 校验（可选触发对应单测/E2E 验证），始终经 `--apply-patches` 仅产出草稿 PR，绝不自动合并。

#### 3. 验收门禁
- `mask` 选择器失效时拍照自动降级（记 warning 且产物完整）的回归测试通过；After 截图确认页面 DOM mutation 计数为 0；
- 20 条带图记录默认外链 `dashboard.html` `< 100KB`，`--embed-images` 模式下 `<= 2MB`；
- `code_patcher` 单测覆盖同类型替换、跨类型重写（确认 `exact`/`name` 剥离与 `description`/`fallback` 保留，运行期零 `TypeError`）、单引用常量更新、多引用常量引用行号汇总清单与动态拼接保守跳过；
- 阶段收尾跑离线快照集回归验证无劣化。

---

### 阶段 5：跨帧/Shadow DOM、分桶三档校准与休眠式插件交付（`P2-1` → `P2-3` → `P2-2`）

#### 1. 目标
攻克 `iframe` 与 open Shadow DOM 复杂场景（补全 L1 帧键与跨帧隐私遮罩）；按向量版本分桶、三档防过拟合校准置信度；最终打包为默认完全休眠的规范 `pytest11` 外部插件。

#### 2. 顺序与核心设计
- **第一步：P2-1 跨 `iframe` 与 open Shadow DOM 自愈**
  - **SQLite 版本迁移 `user_version 2 → 3`**：复用阶段 3 的 `BEGIN IMMEDIATE` + `user_version` 幂等迁移框架，新增 `frame_chain TEXT DEFAULT ''` 列。
  - **`HealingFrameLocator` 与 L1 帧键隔离**：
    - 在 `healing_page.py` / `healing_locator.py` 新增 `HealingFrameLocator`，沿链累计 `frame_chain`（支持 `.frame_locator(...)` 嵌套，与同帧 `LocatorSpec.chain` 保持正交）。
    - **L1 `repair_key` 兼容与隔离契约**：主 frame（`frame_chain == ()`）保持旧 `repair_key` 公式逐字同形；非空 `frame_chain` 规范序列化与 `LocatorSpec.canonical_selector()` 保持同风格（`frame:<sel1> >> frame:<sel2>`），作为非空帧前缀纳入 `repair_key` 哈希计算，且 L1 缓存命中时**强制校验 `case.frame_chain == current_frame_chain`**，严防不同 `iframe` 中同结构元素错误互用缓存。
  - **跨 `iframe` 隐私遮罩**：扩展阶段 4 截图流程，在进入 `frame_chain` 作用域采集/取证时同步应用 `screenshot_mask_selectors`（依旧保留 `try/except` 降级）。
  - **open Shadow DOM**：扩展 `dom/parser.py` 浏览器端 JS 采集脚本递归遍历 open `shadowRoot` 并为节点标记 `in_shadow=True`；在 `selector_builder.py` 中对 `in_shadow=True` 的元素**强制禁用 XPath**，仅生成原生 CSS/属性穿透定位器。
  - 新增 `tests/e2e/pages/iframe_shadow_page.html` 与端到端回归用例。
- **第二步：P2-3 按向量版本分桶的三档防过拟合置信度校准**
  - 新增 `scripts/calibrate_confidence.py`，读取阶段 2 定义的 `human_label: true | false` 标注数据（来自结构化离线快照集与真实 E2E 记录）。
  - **向量版本严格分桶**：对 `semantic_l25` 与 `semantic_l3` 强制按 **`(strategy, embedding_version)`** 过滤样本，绝不混用 `ngram` 与 `fastembed`（或不同 ONNX 模型）的分值分布。
  - **三档样本量门控 + 稳定性校验 + 跨策略交互规则**：
    - **样本 `< 50` 条**：强制保持恒等映射，输出报告标注状态 `uncalibrated`；
    - **样本 `50–199` 条**：仅使用单参数 **Temperature Scaling**；
    - **样本 `>= 200` 条**：运行 5-Fold 交叉验证对比 Platt Scaling 与 Isotonic Regression，仅当同时满足 **`cv_ece_gain >= 0.01`** 且**`max_fold_ece_degradation <= 0.02`** 时才允许切换，否则回退 Temperature Scaling 或恒等；
    - **跨策略校准交互**：① `< 50` 样本的 `uncalibrated` 策略不与已校准策略在同一候选池直接按原分混排（设独立降级通道或保守概率上限）；② 启用校准后，早接受阈值与策略采纳阈值独立拆分为 `raw_threshold` / `prob_threshold` 两套口径并同步重标定。
  - 校准报告逐策略展示 `(strategy, embedding_version)`、有效样本数、采用方法/状态与 CV-ECE 变化；参数外置至 `config.py` 并由 `agent/confidence.py` 消费（默认恒等可一键关闭）。
- **第三步：P2-2 默认休眠式 `pytest11` 插件封装**
  - 将通用运行时逻辑抽离至 `src/selfheal/plugin/pytest_plugin.py`，并在 `pyproject.toml` 注册 `[project.entry-points."pytest11"] auto_ai_selfheal = "selfheal.plugin.pytest_plugin"`。
  - **默认完全休眠、懒加载与隔离边界**：`pytest_plugin.py` 顶层**禁止导入** `playwright`、SQLite 存储、LLM/VLM 模型客户端等重模块（仅在启用时延迟导入）；未传 `--selfheal` 且配置文件未显式开启时，插件**零 hook 实质介入**（不改页面对象、不创建知识库、不产出报告、不拦截任何用例）；本仓库专属的 `dry_run` 配置漂移基线守卫与票多星业务夹具**严格留在 `tests/conftest.py`**。
  - **规范 CLI 参数命名与向后兼容**：
    - 插件正式采用 `--selfheal`（显式开启）与统一 `--selfheal-*` 前缀参数（`--selfheal-disable`、`--selfheal-trace`、`--selfheal-no-trace`、`--selfheal-config`）；
    - 将现有 `--no-selfheal`、`--trace-healing`、`--no-trace-healing` 保留为**兼容别名**，触发时输出清晰 `DeprecationWarning` 指引迁往 `--selfheal-*`，并同步更新 `README.md` 命令行文档。
  - 新增 `pytester` 独立工程集成测试：同时验证「安装且启用 `--selfheal` 零配置跑通」与「仅安装未启用时 `pytest --collect-only` 断言 `sys.modules` 不含 `playwright`/SQLite/模型客户端等重模块且零副作用」。

#### 3. 验收门禁
- `iframe`（含嵌套帧同结构定位器互斥、跨帧遮罩）与 open Shadow DOM（零 XPath）E2E 全绿；
- 校准脚本单测验证 `<50` / `50–199` / `>=200` 三档门控、折间稳定检查以及 `(strategy, embedding_version)` 分桶隔离；
- `pytester` 启用态与默认休眠态双测试全绿，兼容别名告警验证通过；
- 最终运行离线快照全集回归无劣化；同步完成 `docs/architecture.md` 与 `docs/decisions.md` 收口更新。

---

## 四、跨阶段 Schema、配置与依赖演进总表（v4.1 定稿）

| 阶段 | SQLite `user_version` 与表结构 | 新增配置 / CLI / 可选依赖 / 目录 | 兼容性与防御护栏 |
| :---: | --- | --- | --- |
| 阶段 1 | 无 DB 变更（`user_version = 1`） | 无新依赖；`contracts.py` 新增 `CallSite`、`LocatorSpec` | `kind=="css"` & `chain==()` 与旧 L1 键逐字同形；`locator_kind` 阶段 1–2 仅存 DTO/JSON；`test_nodeid` 优先 `request.node.nodeid` |
| 阶段 2 | 无 DB 变更 | `.cache/llm-replay/`（写入 `.gitignore`）；`scripts/label_eval_cases.py`；双模式录放 key + 文本/图像脱敏 | 离线报告 `L2.5=N/A (stage 3)`、`L4=N/A (offline)`；必败断言 + 变异唯一性校验；回放不代表正确性标签 |
| 阶段 3 | **`1 → 2`**（WAL + `BEGIN IMMEDIATE` 幂等）：加 `fail_count`、`last_fail_at`、`locator_kind` | `semantic = ["fastembed>=0.3"]`；`healing.zero_shot_semantic`；`knowledge.write_negative_feedback`；`knowledge_admin --reindex` | `fastembed` 缺包/断网降级 `ngram`；L1/L3 保守负反馈 + 成功 `-1` 衰减；`--reindex` 200 条批处理 + 短事务写入；回归双目录隔离 |
| 阶段 4 | 无 DB 变更 | `libcst`；复用 `browser.screenshot_mask_selectors`；`--embed-images`；`propose_pr --apply-patches` / `--patch-multi-ref` | `mask` `try/except` 降级；Pillow 离屏画框零 DOM 副作用；LibCST 白名单迁移；多引用常量默认跳过并列行号清单 |
| 阶段 5 | **`2 → 3`**（WAL + `BEGIN IMMEDIATE` 幂等）：加 `frame_chain` | `healing.calibration`（拆分 `raw_threshold` / `prob_threshold`）；`pytest11`；`--selfheal` / `--selfheal-*`（保留旧别名告警） | `frame:<sel>` 前缀入 L1 键 + 禁 XPath；分桶三档校准 + `cv_ece_gain >= 0.01` & `max_fold_ece_degradation <= 0.02`；插件顶层懒加载且默认休眠 |

---

## 五、全程 4 条执行纪律

1. **阶段回归阻断门禁**：从阶段 2 起，每个阶段结束必须重跑离线结构化快照集回归对比；任一核心指标（`L1` / `L2` / `L2.5` / `L3-local` 召回率或误愈率）劣化超过约定阈值直接阻断合入。
2. **分层与编码红线**：严格通过 `tests/unit/test_layering.py`（`engine/`、`collect/` 不反向 import 上层）与 `tests/unit/test_file_encoding.py`（全仓文本 UTF-8 无 BOM）。
3. **特性开关与优雅降级**：`fastembed`、L2.5 零样本、图像取证、LibCST 补丁、置信度校准均保持可配置开关与降级通道，持续确保既有单元测试全绿。
4. **文档同批同步**：每阶段验收通过后同步更新 `docs/architecture.md`（正交双区度量表与系统边界）及 `docs/decisions.md`。
