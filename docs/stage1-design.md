# AutoAiSelfHeal 阶段 1 详细设计方案（v2.1 定稿）

> **对应阶段**：`P0-2`（双栈归因与简报补全） + `P0-1`（`LocatorSpec` / `get_by_*` 代理 / W3C AccName 感知）  
> **基准路线图**：[docs/roadmap.md](file:///e:/Project/AutoAiSelfHeal/docs/roadmap.md)（v4.1 定稿）  
> **状态**：定稿（已合入全部审阅修订与精简收敛，可直接按本方案实施编码）

---

## 一、v1 → v2 审阅修订清单（9 项闭环表）

| 编号 | 原 v1/v2 隐患 | v2.1 明确改法 |
| :---: | --- | --- |
| **1** | `LocatorSpec` 的 `frozen=True` + `dict` 不可哈希，且 `re.Pattern` 既可出现在 `value` 也可出现在 `options["name"]` / `filter(has_text=...)`，直接 `json.dumps(asdict(spec))` 抛 `TypeError` | 构造 `LocatorSpec.create()` 时统一将所有 `re.Pattern` 规范化为纯 JSON 结构 `{"__regex__": pat.pattern, "flags": pat.flags}` 并**深拷贝隔离入参容器**，回放时用 `re.compile(...)` 还原；显式放弃 `hash(spec)` 假设，所有缓存/集合键统一取 `spec.canonical_selector()`，`asdict(spec)` 100% 可 JSON 序列化。 |
| **2** | 仅在 `HealingPage` 新增 5 个 `get_by_*`，漏掉 `HealingLocator` 链式代理，且 `filter(has=...)` 若写入可执行回调会破坏 `asdict(spec)` 可序列化性 | `HealingLocator` 显式实现 5 个 `get_by_*` 与 `filter()` 链式派生；`filter(has=...)` / `has_not=...` 运行期先解包 `.native` 供 `HealingLocator._chain_ops` 重放，`LocatorSpec.chain` 仅存可序列化的 `has_text`/`has_not_text` 及 `has=*` 占位（无 `_chain_ops`）；`BasePage` 同步补齐 `get_by_*` 透传并兼容原生 `Page`。 |
| **3** | `resolve_playwright_locator` 若放进 `engine/healing_locator.py`，`agent/context.py` 与 `agent/persistence.py` 调用会违反 `tests/unit/test_layering.py` 分层约束；双 API 与无 spec 反解析冗余 | 利用鸭子类型（不 import `playwright`），在中立层 `src/selfheal/contracts.py` 提供单一模块级 `resolve_playwright_locator(page, selector, spec=None)`（有 `spec` 走 `spec` 重放，无 `spec` 统一走 `page.locator(selector)`），零分层违规。 |
| **4** | 单测原预期「POM 类常量赋值行 != `click()` 行」在 Python 运行时不可实现；双栈跳过用 `getattr` 反查面对闭包/静态方法易失效；`HealingMeta` 与 `leaf_defined_at` 属冗余抽象 | 双栈归因区分「`__init__` / 方法 A 构造 vs 方法 B 触发」（链式统一归因到根构造点，删 `leaf_defined_at`）；去掉 `HealingMeta`，字段直接进 `HealingContext`；基类跳过收敛为 `@skip_selfheal_frame` 将 `fn.__code__` 注册进 `_SKIPPED_CODES`，栈遍历时 O(1) `frame.f_code in _SKIPPED_CODES`。 |
| **5** | `inspect.stack()` 在高频热路径 `page.locator()` 上每次扫描 30–50 层堆栈并触发 `linecache` 磁盘 I/O | 改用 `sys._getframe(1)` 沿 `frame = frame.f_back` 手动向上遍历，2–4 跳零磁盘 I/O 命中首个业务帧，并在 `try/finally: del frame` 及时释放引用。 |
| **6** | `canonical_selector()` 两处边界漏洞：① 把 `//button` / `xpath=//button` 改成 `xpath:` 会破坏历史 L1 `repair_key` 且 Playwright 不认 `xpath:`；② 文案含 `>>` 会与链分隔符冲突 | ① `kind in ("css", "xpath")` 且 `chain == ()` 一律原样返回 `value`；② 非 CSS/XPath 规范串的值统一使用 `json.dumps(val, ensure_ascii=False)` 双引号转义（如 `text:"下一步 >>"`、`label:"用户名"`）。 |
| **7** | W3C AccName 实现 3 处坑：`aria-labelledby` 用 `innerText` 会对隐藏节点返回空且触发回流；祖先 `<label>` 会混入 `<select><option>` 文案；`title` 高于 `alt` 倒挂且 `semantic_text` 重复计权 | ① `aria-labelledby` 改用 `textContent` 并折叠空白；② 祖先 `<label>` 遍历 `childNodes` 跳过 `INPUT`/`SELECT`/`TEXTAREA`/`BUTTON` 子树；③ 回退优先级调整为 `aria-labelledby` → `aria-label` → `<label for>` → 祖先 `<label>` → `placeholder` → `alt` → `title`；`ElementContext.semantic_text` 去重后再纳入 `accessible_name`。 |
| **8** | `auto_description` 输出 `role=button name="提交"` 英文壳会稀释 L2 词元重合与强包含判断 | `auto_description` 剥离语法外壳，直接提取干净意图词（如 `"提交"`、`"用户名"`）；`role` 仅保留在 `LocatorSpec` 与日志审计字段中。 |
| **9** | 需核查长生命周期（class/module）fixture 的 `test_nodeid` 与 `asdict()` 序列化 | 已逐行核查 `tests/conftest.py`：当前所有页面夹具（`healing_page`/`offline_healing_page`/`booking_*_page`）均为 **function-scope**，可直接注入 `request.node.nodeid`；同时设计上原生支持长生命周期夹具（未注入静态 `test_nodeid` 时，在触发自愈瞬间动态读取清洗后的 `PYTEST_CURRENT_TEST`）。已核查 `_write_shard` / `_write_healing_records_json` / `_attach_allure` 均严格使用 `dataclasses.asdict(rec)`；并在 `HealingRecord.__post_init__` 补充 `dict -> CallSite` 还原确保 xdist 往返后类型仍严格为 `CallSite \| None`。 |

---

## 二、完整阶段 1 设计规范（v2.1 定稿）

### 2.1 目标、不做清单与分层约束

- **核心交付**：
  1. 中立层 `contracts.py` 提供 `CallSite`、`LocatorSpec`（含防御性拷贝 `create()`）、`@skip_selfheal_frame` 与唯一解析入口 `resolve_playwright_locator(page, selector, spec=None)`。
  2. `engine/healing_locator.py` 与 `plugin/healing_page.py` 实现 `sys._getframe(1)` 轻量双栈采集、`get_by_*` + `filter()` 全链路自愈代理与 `.native` 解包、`test_nodeid` 双级采集。
  3. `dom/parser.py`、`dom/extractor.py`、`dom/compact.py` 与 `agent/strategies/heuristic.py` 实现 W3C AccName 感知闭环。
  4. `HealingRecord` 与 `scripts/heal_brief.py` 打通 `defined_at` / `invoked_at` / `test_nodeid` / `class_name` / `locator_kind`，消除原有 3 个「未采集」。
- **明确不做**：
  - 不更改 SQLite 表结构（保持 `user_version = 1`；`locator_kind` 在阶段 1–2 仅驻留内存 DTO 与审计/简报 JSON，阶段 3 随 `1 → 2` 迁移入库）。
  - `HealingRecord` 中的 `before_image` / `after_image` / `trace_path` 仅作 `None` 占位，不采集、不进阶段 1 验收。
- **分层约束**（`tests/unit/test_layering.py`）：
  - `contracts.py` 仅允许依赖 Python 标准库（绝不导入 `playwright` 或任何业务包）。
  - `engine/` 只依赖 `contracts` / `dom` / `config`，不反向导入 `agent` / `knowledge` / `reporting`。

---

### 2.2 中立契约层设计（`src/selfheal/contracts.py`）

#### 1. `CallSite`
```python
@dataclass(frozen=True)
class CallSite:
    """业务代码定位点（定义点或动作触发点）。"""
    file: str                      # 统一使用相对仓库根的正斜杠路径（仓外保留归一化路径）
    line: int
    function: str = ""
    class_name: str | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | CallSite | None) -> CallSite | None:
        if data is None or isinstance(data, cls):
            return data
        return cls(
            file=str(data.get("file", "")),
            line=int(data.get("line", 0) or 0),
            function=str(data.get("function", "")),
            class_name=data.get("class_name"),
        )
```

#### 2. 正则规范化与 `LocatorSpec`
- **正则规范化助手**（`contracts.py` 内部纯标准库函数）：
  - `encode_pattern_value(val)`: 若为 `re.Pattern`，返回 `{"__regex__": val.pattern, "flags": val.flags}`；若为 `dict` / `list` / `tuple`，递归编码；其余标量保持原样。
  - `decode_pattern_value(val)`: 若为含 `"__regex__"` 的映射，还原为 `re.compile(val["__regex__"], int(val.get("flags", 0)))`；供回放时原样喂给 Playwright。
  - `_format_spec_value(val)`: 规范串文本展示用；标量走 `json.dumps(str(val), ensure_ascii=False)`（双引号转义，天然隔离 `>>` 等分隔符）；正则格式为 `regex(/pattern/flags)`（也经转义或明确界定符隔离）。
- **`LocatorSpec` 定义**（**不设 `hash(spec)` 契约**，`asdict(spec)` 恒可 `json.dumps`）：
  ```python
  LocatorKind = Literal["css", "xpath", "role", "text", "label", "placeholder", "testid"]

  @dataclass(frozen=True)
  class LocatorSpec:
      kind: LocatorKind = "css"
      value: Any = ""
      options: dict[str, Any] = field(default_factory=dict)
      chain: tuple[dict[str, Any], ...] = ()
  ```
  - 构造规范化入口 `LocatorSpec.create(kind, value, options=None, chain=())`：`encode_pattern_value(...)` 递归编码所有 `re.Pattern` 并**始终返回全新 `dict` / `tuple` / `list` 容器**，天然保证深拷贝隔离外部传入参数（调用方事后篡改入参不影响已构造的 `LocatorSpec`），`asdict(spec)` 100% 可 JSON 序列化。
  - **识别规则**（`LocatorSpec.from_selector(selector: str)`）：以 `//`、`..` 或 `xpath=` 开头时识别为 `kind="xpath"`，其余默认 `kind="css"`。
  - **`canonical_selector() -> str`**：
    1. 若 `kind in ("css", "xpath")` 且 `chain == ()`：**原样返回 `str(value)`**（100% 兼容既有 CSS 与 `//button` / `xpath=//button` 的 L1 `repair_key` 及回放）。
    2. 根节点格式化：
       - `css` / `xpath`（带链时）：`str(value)`；
       - `role`：`role:{_format_spec_value(value)}` + 可选参数后缀（例如 `role:"button"[name="提交",exact=true]`）；
       - `label` / `placeholder` / `text` / `testid`：`{kind}:{_format_spec_value(value)}`（例如 `text:"下一步 >>"`、`label:"用户名"`）。
    3. 链段格式化（与阶段 5 跨帧 `frame_chain` 严格正交）：每项 `op` 按 `op:<...>`（如 `nth:1`、`first`、`last`、`locator:"..."`、`filter[has_text="..."]`、`filter[has=*]`）序列化，以 `" >> "` 拼接（因单段值已转义/带界定符，不再被文本中的 `>>` 误拆）。
  - **唯一解析入口 `resolve_playwright_locator(page: Any, selector: str, spec: LocatorSpec | None = None)`**：
    - `agent/` 与 `engine/` 均直接调用本函数（不再额外维护 `LocatorSpec.resolve()`，避免双 API）。
    - 解析顺序：
      1. `spec is None` 时统一走 `page.locator(selector)`（不做易错的规范串反向字符串解析）；
      2. `spec is not None` 时从根对象按 `kind` 分派（`css`/`xpath` → `page.locator(value)`；`role` → `page.get_by_role(value, **decode_pattern_value(options))`；其余同理），再逐环重放 `chain`（自动 `decode_pattern_value` 还原正则；属性 `first`/`last` 走 `getattr`；`filter` 仅重放可序列化的 `has_text`/`has_not_text`，跳过 `has`/`has_not` 占位）。

#### 3. `HealOutcome` 与 `HealingContext` 扩展
- 不引入多余的 `HealingMeta` 包装类，直接将 4 个归因字段（`defined_at`、`invoked_at`、`test_nodeid`、`locator_spec`）放入 `HealingContext` 并作为 `SelfHealOrchestrator.run()` / `record_escalation()` 的可选关键字参数透传。
- `HealOutcome` 增加可选字段：`locator_kind: str = "css"`（默认为 `"css"`，既有调用零影响）。

---

### 2.3 高性能双栈捕获与 `test_nodeid` 采集

#### 1. `sys._getframe(1)` 栈帧捕获（`engine/healing_locator.py`）
- 定义 `_capture_call_site(*, skip_selfheal: bool = True) -> CallSite | None`：
  - 使用 `frame = sys._getframe(1)` 手动沿 `frame = frame.f_back` 向上迭代（**零 `inspect.stack()`、零 `linecache` 磁盘读**）。
  - 帧跳过判定 `_should_skip_frame(frame)`（O(1) 字符串/局部检查）：
    1. 文件路径归属于 `selfheal` 包目录（`<repo>/src/selfheal/`），或 `pytest` / `_pytest` / `pluggy` / `importlib` 内部帧；
    2. 业务基类显式跳过标记：**O(1) 判断 `frame.f_code in _SKIPPED_CODES`**，通过中立装饰器 `@skip_selfheal_frame`（不包 wrapper、零运行开销，仅把 `fn.__code__` 注册进模块级 `_SKIPPED_CODES: set[CodeType]`）实现，兼容普通函数、方法、静态方法、闭包与叠层装饰器。
  - 命中首个业务帧：提取规范化相对 POSIX 路径 `file`、`frame.f_lineno`、`frame.f_code.co_name`；若 `frame.f_locals.get("self")` 存在且非 `HealingPage`/`HealingLocator`，提取 `type(self_obj).__name__` 作为 `class_name`。
  - 使用 `try ... finally: del frame` 释放帧引用避免循环垃圾回收延迟。
- **双栈分离语义**：
  - `HealingPage.locator(...)` / `get_by_*()` 构造根 `HealingLocator` 时立即捕获一次 `defined_at`（如 `AdminLoginPage.__init__` 第 12 行）；
  - **阶段 1 链式定位器（`_chain()`）统一沿用根构造点 `defined_at`**（不引入 `leaf_defined_at`），消除单测与下游归因歧义；
  - 仅当 `_run_action_with_healing()` **真正失败并准备进入自愈闭环时**才捕获 `invoked_at`（正常通过零额外栈遍历）。
  - **边界说明**：Python 运行时无法反查 `self.SUBMIT_BTN = "#submit"` 这类字符串常量赋值行号，阶段 1 精准解决「构造/封装点 A 与调用动作点 B 分离」的 POM 归因；类常量赋值行定位留待阶段 4 LibCST AST 符号回溯实现。

#### 2. `test_nodeid` 双级获取（保持可选、xdist 安全说明）
- 工具函数 `_resolve_test_nodeid(explicit: str | None) -> str | None`：
  1. 若夹具显式注入 `explicit`（非空），直接返回；
  2. 否则静默兜底读取 `os.environ.get("PYTEST_CURRENT_TEST")`，按正则 `re.sub(r"\s+\((?:setup|call|teardown)\)$", "", raw.strip())` 剥离 pytest 阶段后缀；为空返回 `None`（**不打 warning**，避免手动构造 `HealingPage` 的单测刷屏）。
- `HealingPage.__init__` 保持 `test_nodeid: str | None = None` **可选参数**（不破坏既有单测与外部调用）：
  - [tests/conftest.py](file:///e:/Project/AutoAiSelfHeal/tests/conftest.py) 全部页面夹具（均为 function-scope）强制注入 `request.node.nodeid`；
  - 在 docstring 注明：`PYTEST_CURRENT_TEST` 环境变量兜底在 `pytest-xdist` 多进程模式下彼此隔离不会串值，但不适用于同进程多线程或 `asyncio` 并发场景。

---

### 2.4 `HealingPage`、`HealingLocator` 与 `BasePage` 语义代理设计

#### 1. `HealingPage`（[src/selfheal/plugin/healing_page.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/plugin/healing_page.py)）
- 新增 5 个显式代理方法，提取共享私有构造助手 `_wrap_semantic(kind, value, options, raw_locator, description, fallback, defined_at)`，避免逻辑重复：
  - `get_by_role(role, *, description=None, fallback=None, **kwargs) -> HealingLocator`
  - `get_by_label(text, *, description=None, fallback=None, **kwargs) -> HealingLocator`
  - `get_by_placeholder(text, *, description=None, fallback=None, **kwargs) -> HealingLocator`
  - `get_by_text(text, *, description=None, fallback=None, **kwargs) -> HealingLocator`
  - `get_by_test_id(test_id, *, description=None, fallback=None, **kwargs) -> HealingLocator`
- 注意：构造 `LocatorSpec` 时使用 `LocatorSpec.create(...)` 将正则规范化；透传给 Playwright 原生 `self._page.get_by_*` 时传原始参数（含 `re.Pattern`）。
- 同步在 `locator()` 内根据 `selector` 构造 `LocatorSpec.from_selector(selector)`（识别 CSS vs XPath，原样保留 `value`）。

#### 2. `HealingLocator` 显式链式代理（[src/selfheal/engine/healing_locator.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/engine/healing_locator.py)）
- **显式补充方法**（不再仅靠 `__getattr__` 拦截）：
  - `locator(selector, *, description=None, fallback=None, **kwargs)`
  - `get_by_role` / `get_by_label` / `get_by_placeholder` / `get_by_text` / `get_by_test_id`
  - `filter(*, has=None, has_not=None, has_text=None, has_not_text=None, **kwargs)`
- **`has=` / `has_not=` `.native` 解包与严格 JSON 隔离**：若传入的 `has` 或 `has_not` 是 `HealingLocator`（带 `.native` 属性），调用原生 `self._locator.filter(...)` 前及存入 `HealingLocator._chain_ops` 前，均先执行 `has = getattr(has, "native", has)` 与 `has_not = getattr(has_not, "native", has_not)`；而同步写入 **`LocatorSpec.chain`** 的条目仅记录可序列化的 `has_text`/`has_not_text`，遇 `has`/`has_not` 对象时只记 `{"has": "*"}` / `{"has_not": "*"}` 占位（对应规范串 `filter[has=*]`），**严禁向 `LocatorSpec` 塞入 Playwright Locator 对象或可执行回调**，确保 `asdict(spec)` 恒可 JSON 序列化。
- **`_heal_and_resolve` 使用 `resolve_playwright_locator`**：若某次后续阶段或兜底需要解析非 CSS 选择器，统一通过 `contracts.resolve_playwright_locator` 获取定位器（阶段 1 自愈产出的新定位器仍是 CSS/Attribute/Text 选择器，可继续直接 `page.locator(outcome.new_selector)` 并支持重放整条 `chain_ops`）。

#### 3. `BasePage` 与 `auto_description` 优化
- [src/selfheal/engine/base_page.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/engine/base_page.py)：为 `BasePage` 对齐补充 `get_by_role` / `get_by_label` / `get_by_placeholder` / `get_by_text` / `get_by_test_id`（遵循与 `BasePage.locator()` 相同的 `supports_healing_kwargs` 透传 / 原生降级首告警逻辑，提取公共 kwargs 分派助手）。
- **`auto_description` 干净意图词规则**（`HealingLocator._build_auto_description`）：
  - 若存在 `LocatorSpec` 且未手写 `description`：
    - `role`：优先取 `options.get("name")`（若为正则字典则取 `pattern`），仅当无 `name` 时用 `value`（如 `"提交"` 而非 `'role=button name="提交"'`）；
    - `label` / `placeholder` / `text` / `testid`：直接提取纯文本/pattern（如 `"用户名"`、`submit-btn`）；
    - 若存在 `chain`（如 `.filter(has_text="删除")` 或尾随子 `get_by_*`），提取子链干净文本后缀拼接，绝不掺入 `role=` / `name=` 等英文属性壳稀释 L2 打分。
- 更新 [README.md](file:///e:/Project/AutoAiSelfHeal/README.md) FAQ：`expect(page.get_by_*(...).native)` 解包说明及 `get_by_*` 已纳入自愈范围的说明。

---

### 2.5 W3C AccName 感知设计（DOM 层 + 启发式）

#### 1. 浏览器端 `_NATIVE_ATTRS_JS`（[src/selfheal/dom/parser.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/dom/parser.py)）
在现有一趟 `els.map(...)` 中同步计算每个候选元素的 `accessible_name`，按 W3C AccName 核心优先级逐级落点：
1. **`aria-labelledby`**：按空白切分 ID 列表，逐个 `document.getElementById(id)`，使用 **`textContent`（而非 `innerText`）**并做 `.replace(/\s+/g, " ").trim()` 拼接（支持 `display: none` / `sr-only` 辅助标签且不触发浏览器回流）；
2. **`aria-label`**：`el.getAttribute("aria-label") || ""`；
3. **显式 `<label for="<id>">`**：若元素有 `id`，查找同根文档 `label[for="${CSS.escape(id)}"]`，抽取纯标签文本；
4. **祖先 `<label>`（`el.closest("label")`）**：
   - 使用专用 DOM 节点递归 helper `labelTextWithoutControls(labelEl)` 遍历 `childNodes`：遇到标签为 `INPUT` / `SELECT` / `TEXTAREA` / `BUTTON` 时**整棵子树跳过**（避免把 `<select>` 内全部 `<option>` 文案混进名称），仅累加文本节点与普通行内容器文本，再折叠空白；
5. **回退属性顺序**：**`placeholder` → `alt` → `title`**（严格 `alt` 高于 `title`）。

#### 2. 静态 `_DOMParser` 对齐（无浏览器单测路径）
- `Element.__slots__` 扩展为 `("tag", "attrs", "text", "accessible_name")`；`Element.field("accessible_name")` 返回 `self.accessible_name.strip()`。
- `_DOMParser` 在解析过程同步维护：
  - `label_for_map: dict[str, str]`（解析所有 `<label for="...">` 内的纯文本，跳过内部控件标签文本）；
  - `ancestor_label_stack`（在祖先 `<label>` 弹出时仅将非表单控件子文本赋给其直接包含的未命名表单控件）；
  - 所有元素解析完毕后在 `_finalize_accessible_names()` 统一按 `aria-label` → `<label for>` → 祖先 `<label>` → `placeholder` → `alt` → `title` 回填（静态 HTML 同样支持 `aria-labelledby` 查页面 `id -> text` 映射表！）。

#### 3. 上下文去重与启发式融合
- [src/selfheal/dom/extractor.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/dom/extractor.py)：
  - `_LIVE_EL_JS` 同步返回简化 `accessible_name`；`ElementContext` 新增 `accessible_name: str = ""`。
  - `ElementContext.semantic_text` 构造时按顺序去重收集特征文本（若 `accessible_name` 与已包含的 `text` / `aria-label` / `placeholder` / `title` 归一化后相同，**不重复追加**），防止同一属性在 L2/L3 被双倍计权。
- [src/selfheal/dom/compact.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/dom/compact.py)：仅当 `accessible_name` 非空且不同于 `text` 与 `aria-label` 时，在紧凑索引行追加 `acc="..."`。
- [src/selfheal/agent/strategies/heuristic.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/agent/strategies/heuristic.py)：
  - `_FIELDS` 加入 `"accessible_name"`；
  - `_score()` 强包含信号同时遍历 `(el.field("text"), el.attr("aria-label"), el.field("accessible_name"))`，彻底解决无 `innerText` 的受控 `<input>` 自愈能力。

---

### 2.6 编排器、审计记录与 `heal_brief.py` 全链路贯穿

1. **`HealingRecord`（[src/selfheal/reporting/hooks.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/reporting/hooks.py)）**：
   - 新增可选字段：
     ```python
     defined_at: CallSite | None = None
     invoked_at: CallSite | None = None
     test_nodeid: str | None = None
     locator_kind: str = "css"
     # 以下为阶段 4 预留字段（阶段 1 保持 None，不采集不校验）
     before_image: str | None = None
     after_image: str | None = None
     trace_path: str | None = None
     ```
   - 添加 `__post_init__`：当通过分片 JSON 反序列化 `HealingRecord(**d)` 时，自动把 `dict` 形式的 `defined_at` / `invoked_at` 用 `CallSite.from_mapping(...)` 还原为 `CallSite`，确保跨 xdist 汇总与读取后字段类型始终为 `CallSite | None`。
   - 序列化核查：确认 `tests/conftest.py`（`_write_shard` / `_write_healing_records_json`）与 `hooks.py`（`_attach_allure`）**全部**使用 `dataclasses.asdict(rec)`（不使用 `rec.__dict__`），嵌套 `CallSite` 天然序列化为 JSON。
2. **`SelfHealOrchestrator` / `ContextAssembler` / `PersistenceHandler`**：
   - `HealingContext` 直接扩展 4 个可选字段：`defined_at: CallSite | None = None`、`invoked_at: CallSite | None = None`、`test_nodeid: str | None = None`、`locator_spec: LocatorSpec | None = None`（直接透传至 `PersistenceHandler` 与 `Orchestrator`）。
   - 五类审计写点（首次自愈沉淀、知识复用命中、dry_run 建议、高风险页豁免、`record_escalation`）统一填充 `defined_at`、`invoked_at`、`test_nodeid` 与 `locator_kind = spec.kind if spec else "css"`；`write_fix_proposal` 可选写入 `defined_at`/`invoked_at`/`locator_kind` 供阶段 4 消费（不破坏现有 Markdown 格式）。
   - `PersistenceHandler._record` 使用 `selector_exists(self._page, original_selector, spec=context.locator_spec)` 校验原定位器是否仍失效，确保 `get_by_*` 定位器的 `verified` vs `flaky` 判定精准。
3. **`scripts/heal_brief.py`**：
   - 新增辅助函数格式化 `defined_at` / `invoked_at`（支持 `CallSite` 与 JSON 读入后的 `dict`）。
   - 若记录含新字段，原本 3 个「未采集」按精确分工填充（缺字段旧 JSON 仍保留原兜底文案）：
     - `模块 / 写法`：`{file} · {locator_kind}`（按 `defined_at.file` 或 `invoked_at.file` 展示所属模块文件与定位写法）；
     - `Page 或层`：`{class_name} · 定义 {def_file}:{def_line} → 触发 {inv_file}:{inv_line}`（无 `class_name` 时省略类名直接展示定义→触发链路）；
     - `失败阶段`：`{test_nodeid}`（展示完整 pytest 用例节点路径）。

---

### 2.7 文件修改清单与实施顺序

1. **契约层**：[src/selfheal/contracts.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/contracts.py)
2. **DOM 与策略层**：[src/selfheal/dom/parser.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/dom/parser.py) → [src/selfheal/dom/extractor.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/dom/extractor.py) → [src/selfheal/dom/compact.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/dom/compact.py) → [src/selfheal/agent/strategies/heuristic.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/agent/strategies/heuristic.py)
3. **报告契约与编排层**：[src/selfheal/reporting/hooks.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/reporting/hooks.py) → [src/selfheal/agent/context.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/agent/context.py) → [src/selfheal/agent/persistence.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/agent/persistence.py) → [src/selfheal/agent/orchestrator.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/agent/orchestrator.py)
4. **引擎与装配层**：[src/selfheal/engine/healing_locator.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/engine/healing_locator.py) → [src/selfheal/engine/base_page.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/engine/base_page.py) → [src/selfheal/plugin/healing_page.py](file:///e:/Project/AutoAiSelfHeal/src/selfheal/plugin/healing_page.py)
5. **夹具、简报与文档**：[tests/conftest.py](file:///e:/Project/AutoAiSelfHeal/tests/conftest.py) → [scripts/heal_brief.py](file:///e:/Project/AutoAiSelfHeal/scripts/heal_brief.py) → [README.md](file:///e:/Project/AutoAiSelfHeal/README.md)
6. **回归测试**：新增 `tests/unit/test_stage1_contracts_and_accname.py` + `tests/e2e/test_stage1_semantic_e2e.py`（及演示表单 HTML）。

---

### 2.8 阶段 1 验证矩阵与验收门禁

- **单元测试清单（无浏览器无网络）**：
  1. `LocatorSpec`：`re.Pattern` 出现在 `value` 与 `options["name"]` / `filter(has_text=...)` 时均可 `json.dumps(asdict(spec))` 且 `resolve_playwright_locator` 准确还原 `re.compile`；`LocatorSpec.create()` 隔离调用方后续对入参 `options`/`chain` 的原地修改；`kind in ("css", "xpath")` 零链与既有 `repair_key` 及 `xpath=` 一致；文案含 `>>` 的 `text:` 序列化不冲突、`filter(has=...)` 记为 `filter[has=*]` 且可 JSON 化。
  2. `HealingLocator` 链式 `get_by_*` 与 `filter(has=other_healing_locator)`：校验 `has.native` 正确解包、链操作重放与 `locator_kind` 保留，且链式定位器 `defined_at` 归因到根构造点。
  3. 双栈归因与装饰器跳过：模拟 `POM.__init__` 构造定位器 + `POM.submit()` 触发动作，验证 `defined_at` 与 `invoked_at` 精确指向两处不同行且识别 `class_name`；带 `@skip_selfheal_frame` 装饰的辅助方法/静态方法通过 O(1) `_SKIPPED_CODES` 跳过穿透至真实子类。
  4. `test_nodeid` 与分片往返：优先取 `request.node.nodeid`；兜底清洗 `PYTEST_CURRENT_TEST` 末尾 `(setup)`/`(call)`/`(teardown)`（不打 warning）；`asdict` + `_read_shards` 还原后 `defined_at`/`invoked_at` 类型仍为 `CallSite | None`。
  5. W3C AccName 静态解析：`aria-labelledby` → `aria-label` → `<label for>` → 祖先 `<label>`（不含嵌套 `<select><option>` 文本）→ `placeholder` → `alt` → `title`；`semantic_text` 不重复计入 `placeholder`/`title`；`HeuristicStrategy` 凭 `<label>` 命中无 `innerText` 的 `<input>` 且 `auto_description` 不含 `role=` 英文壳。
  6. `resolve_playwright_locator`：`spec=None` 走 `page.locator(selector)`；有 `spec` 校验 `get_by_*` 的 `verified` vs `flaky` 判定准确，且 [tests/unit/test_layering.py](file:///e:/Project/AutoAiSelfHeal/tests/unit/test_layering.py) 保持全绿。
  7. `heal_brief.py`：渲染阶段 1 真实记录时「模块 / 写法」「Page 或层」「失败阶段」三列各司其职，阶段 1 白名单断言 `defined_at`/`invoked_at`/`test_nodeid`/`class_name`/`locator_kind` 完整有效（明确不校验阶段 4 预留图像/trace 字段）。
- **端到端测试清单（Chromium）**：
  - 验证浏览器端 `_NATIVE_ATTRS_JS` 实算隐藏 `aria-labelledby`（`display:none` + `textContent`）、`<label for>` 与祖先 `<label>`（跳过 `<select>`）的 `accessible_name`；验证 `page.get_by_role(...)`、`page.locator(...).get_by_role(...)`、`page.get_by_label(...)` 失效自愈并经 `expect(... .native)` 断言成功。
- **门禁命令**：
  - `ruff check .` & `ruff format --check .`
  - `pytest -m unit -q`
  - `pytest -m "e2e and not booking and not live and not ab" -q`
