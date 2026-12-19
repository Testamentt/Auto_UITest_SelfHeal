# AutoAiSelfHeal 阶段 4 详细设计方案（v1.1 定稿）

> 归属阶段：路线图 v4.1 阶段 4 —— 隐私取证看板（`P1-4`）+ 白名单 LibCST 代码补丁闭环（`P1-3`）
> 当前状态：**v1.1 定稿（已审阅拍板，留档至 `docs/stage4-design.md` 并进入编码实施）**
> 上游基线：阶段 1–3 已完成并签收（`859 unit passed` / `34 e2e passed` / `offline-baseline-v2-fastembed` 已归档）

---

## 一、目标、硬边界与核心不变量

### 1.1 阶段目标

1. **P1-4 隐私取证看板**：在**零 DOM 副作用**前提下采集脱敏的 Before / After 视觉证据，以 WebP 轻量化落盘并升级 `reports/dashboard.html` 为可展开对比、可一键复制 `playwright show-trace` 的审计审阅台，支持默认外链轻量版与 `--embed-images` 单文件导出。
2. **P1-3 白名单 LibCST 补丁闭环**：构建保留注释与格式的 LibCST 定位器代码补丁引擎，通过「跨类型 `description`/`fallback` 严格白名单迁移 + 单模块常量引用计数 + `ast.parse` 语法门禁」将高置信真自愈建议接入 `scripts/propose_pr.py --apply-patches` 草稿 PR 链路，缺包自动退回纯 Markdown 建议。

### 1.2 必须守住的 7 条硬边界

| 编号 | 不变量 / 硬边界 | 保障机制 |
| :---: | --- | --- |
| **B1** | **After 图必须在重试动作执行之前采集，验证通过后再落盘** | 在 `PersistenceHandler.stage()`（新定位器刚唯一命中、尚未执行 `click()`/`fill()`）采集内存态裁剪图；重试成功走 `commit_pending()` 压缩落盘并绑定 `HealingRecord`，失败走 `discard_pending()` 直接释放内存，零 DOM 脱离失败、零孤儿文件 |
| **B2** | **页面 DOM mutation 计数严格为 0** | 严禁向页面注入高亮框/浮层 DOM；Playwright 仅读取 `bounding_box` + `page.screenshot(clip=..., mask=...)` 截干净局部图，高亮框由 **Pillow 在图像层离屏绘制** |
| **B3** | **遮罩配置单一归属，零重复配置键** | 直接复用阶段 2 已收口的 `browser.screenshot_mask_selectors: list[str] = ["input[type='password']"]`，**严禁**另建 `reporting.screenshot_mask_selectors` 或顶层 `reporting:` 段 |
| **B4** | **复用阶段 1 预留字段，无 DB Schema 变更** | 直接填充 `HealingRecord.before_image` / `after_image` / `trace_path`（`src/selfheal/reporting/hooks.py:45-47`）；SQLite 保持 `user_version = 2` 不变（`2 → 3` 留给阶段 5 `frame_chain`） |
| **B5** | **Trace 文件严禁附进任何 PR** | `write_fix_proposal()` 不接收、不持久化 `trace_path`；`propose_pr.py` 强制忽略任何 `trace_path` 且永不打包/链接 `.zip`；CI `propose-pr` job 不下载 `traces` 产物 |
| **B6** | **LibCST 跨类型白名单 + 多引用默认跳过 + 绝不自动合并** | 跨类型改写严格基于 `locator_spec` 匹配，仅保留 `description`/`fallback`，剥离语义专用参数；类/模块常量 `ref_count >= 2` 默认保守跳过并在 PR 正文列单模块全量引用行号（`--patch-multi-ref` 显式开关才改单点调用）；PR 始终 `--draft` |
| **B7** | **分层铁律与可选依赖优雅降级** | 严格通过 `tests/unit/test_layering.py`（`collect/` 与 `engine/` 零 `reporting`/`agent` 导入）；`Pillow` 缺失降级无框原图 PNG，`libcst` 缺失降级纯 Markdown 建议，不破坏无可选包 CI |

---

## 二、源码现状核查与关键衔接点（`S1`–`S6`）

| 编号 | 位置 | 现状事实 | 阶段 4 对齐方案 |
| :---: | --- | --- | --- |
| **S1** | `agent/persistence.py:160-212, 334-372` 与 `engine/healing_locator.py:801-875` | `stage()` 在动作重试前被调用，`commit_pending()` 在 `click()`/`fill()` 成功之后才被调用；L1 缓存命中（`proposal.cached_outcome`）直接在 `resolve()` 返回前调 `_record()`（也在动作之前） | 在 `stage()` 内同步采集内存态 After 裁剪数据并挂入 `_pending[attempt_id]`，`commit_pending()` 时统一压缩落盘 Before/After，`discard_pending()` 时释放内存（链式定位 Round 1 失败转 Round 2 不会留孤儿图）；L1 路径同样在 `resolve()` 返回前（动作前）采集并落盘，**`engine/` 协议零改动** |
| **S2** | `collect/collector.py:416-435` 与 `tests/unit/test_llm_replay.py:286-288` | `SceneCollector._safe_screenshot()` 调 `page.screenshot(full_page=True, mask=...)` 供 VLM 与阶段 2 录放键；且 `test_llm_replay.py` 硬断言 `page.eval_calls == 1` 与 `len(page.calls) == 2`；多 mask 任一失败时当前会一次性丢掉全部 mask | ① Before 证据直接复用 `Scene.screenshot`（**零新增 `page.screenshot` / `page.evaluate` 调用**，保住 VLM 与阶段 2 录放键），长页面先按 `max_width=1280` 等比缩放再对超出 `1600px` 的高度裁剪顶部，避免压窄成细长条；② 升级 `screenshot_with_safe_mask()`：多 mask 整批失败时剔除报错与 `count()==0` 的选择器后重试有效子集，全失败再降级无遮罩并记 warning |
| **S3** | `reporting/fix_proposals.py:66-107` 与 `agent/persistence.py:432-442` | `write_fix_proposal()` 当前未落盘 `defined_at / invoked_at / locator_kind / locator_spec / calibration_key` | 扩展向后兼容的可选关键字参数写入提案 JSON（`fix-proposals.md` 6 列表格不变）；**不写入 `before_image` / `after_image`（不给 PR diff 增加无意义噪音）且严禁写入 `trace_path`** |
| **S4** | `scripts/propose_pr.py:64-69` 与 `.github/workflows/ci.yml:244-264` | `propose_pr.py` 默认零 `selfheal` 导入；本阶段 CI `propose-pr` 维持默认纯 Markdown 模式 | 默认模式保持 100% 零 `selfheal` 依赖与既有单测零改动；脚本新增 `--apply-patches`、`--patch-multi-ref`、`--min-confidence`、`--repo-root` 四个精简参数，传 `--apply-patches` 时惰性导入 `code_patcher`，缺 `libcst` 输出 `::warning::` 降级纯 Markdown |
| **S5** | `reporting/dashboard.py:126-137`、`tests/unit/test_dashboard.py:53` 与 `reporting/allure_bridge.py:44-66` | ① `test_dashboard.py:53` 按单行匹配汇总行；② `allure_bridge.py` 白名单不含 `"WEBP"`；③ 旧单元测试 fake page 返回 `b""` 或 `b"shot"` | ① 汇总行 `<tr data-kind="...">` 保持单行，展开详情行 `<tr class="detail-row" hidden><td colspan="9">` 另起一行并与表头 9 列严格对齐；② WebP 不强塞 `allure_bridge.attach_file`；③ `evidence.py` 校验魔术字节，假字节返回 `None` 零污染 `reports/evidence/` |
| **S6** | `.github/workflows/ci.yml:130-136` 与 `tests/e2e/pages/*.py` | ① CI `selfheal-dashboard` artifact 只传 `reports/dashboard.html`，缺 `reports/evidence`；② 仓库 POM 广泛使用 `self.locator(...)`、`self.page.locator(_CONST)` 与多行调用 | ① CI 产物上传同步纳入 `reports/evidence`，`unit` job 升级为 `pip install -e ".[dev,llm,patch]"`；② LibCST 补丁支持任意 receiver、统一从目标行 `cst.Call` 出发反查单模块常量、用 `PositionProvider` 行区间包含适配多行调用 |

---

## 三、分模块详细设计

### 3.1 模块 A：`P1-4` 隐私脱敏取证、离屏 Pillow 高亮与轻量化看板

#### A.1 配置设计与依赖边界（`config.py`）

- 直接复用唯一遮罩键 `BrowserConfig.screenshot_mask_selectors: list[str] = ["input[type='password']"]`（严禁建顶层 `reporting:` 段或重复遮罩键）。
- 在 `BrowserConfig` 新增 2 个最小控制项，并将 `("browser", "evidence_dir")` 加入 `_PATH_FIELDS`（与 `browser.trace_dir` 同构，加载期按 `PROJECT_ROOT` 归一）：
  ```python
  evidence_screenshots: bool = True
  evidence_dir: str = "reports/evidence"
  ```
- 同步更新 `config/settings.example.yaml`。

#### A.2 页面采集原语（`src/selfheal/collect/collector.py`，保持零 Pillow / 零 reporting 依赖）

1. **`ElementClip` 数据模型**：
   ```python
   @dataclass(frozen=True)
   class ElementClip:
       image_bytes: bytes    # Playwright 截出的原始 PNG 字节（已应用 mask）
       box_x: float          # 目标元素相对 clip 左上角的 X（CSS px，已钳位至 clip 边界内）
       box_y: float          # 目标元素相对 clip 左上角的 Y（CSS px，已钳位至 clip 边界内）
       box_width: float      # 目标元素宽（CSS px，已钳位）
       box_height: float     # 目标元素高（CSS px，已钳位）
       clip_width: float     # 裁剪区总宽（CSS px，供离屏按 img.width / clip_width 适配任意 DPR）
       clip_height: float    # 裁剪区总高（CSS px）
   ```
2. **统一遮罩降级截图 `screenshot_with_safe_mask(...)`**：
   - 快路径：一次传全量 `mask=[page.locator(s) for s in mask_selectors]`；
   - `TypeError` 兼容：降级无遮罩（记 debug）；
   - 多遮罩异常降级（`len(mask_selectors) >= 2`）：记 `warning`，逐条探测 `page.locator(sel)` 与 `loc.count()`：
     - 抛错的选择器：记 `warning` 并剔除；
     - `loc.count() == 0` 的选择器：说明当前页无此敏感控件，直接跳过（不当作报错、避免无密码框页做无谓重试）；
     - 保留有效且存在（`count > 0` 或替身无 `count` 方法）的子集；若子集非空且严格缩小，用该子集重试 `page.screenshot(..., mask=valid)`；
   - 单遮罩失败、有效子集为空或子集仍报错时：记 `warning` 并退回无遮罩 `page.screenshot(...)`，绝不阻断主流程。
3. **动作前局部裁剪采集 `capture_element_clip(...)`**：
   - 通过中立层 **`contracts.resolve_playwright_locator(page, selector, spec)`** 解析定位器（与阶段 1 对齐），校验 `loc.count() == 1`；
   - `target = getattr(loc, "first", loc)`，best-effort 执行 `target.scroll_into_view_if_needed(timeout=timeout_ms)`（0 DOM mutation）；
   - 读取 `bounding_box(timeout=timeout_ms)`，缺失或宽/高 `<= 0` 返回 `None`；
   - 按 `padding=80` 并钳位至视口 `[0, vp_w] × [0, vp_h]` 计算 `clip`；对部分超出视口的元素同步把 `box_x` / `box_y` / `box_width` / `box_height` 钳位至 `[0, clip_width] × [0, clip_height]`，保证有效高亮区域宽/高 `> 0`；
   - 调用 `screenshot_with_safe_mask(page, mask_selectors, full_page=False, clip=clip)`，纯内存返回 `ElementClip`（不写盘）。
   - `ContextAssembler` 暴露薄委托 `capture_after_clip(selector, *, spec=None)` 透传 `browser.screenshot_mask_selectors`。

#### A.3 离屏高亮与 WebP 压缩落盘（新增 `src/selfheal/reporting/evidence.py`）

1. **魔术字节防线**：校验 PNG / JPEG / WebP / GIF 魔术字节；空字节或单测假字节（如 `b"shot"`）直接返回 `None`，不建目录、不写盘。
2. **Before 图长页防糊处理**：
   - 先仅在 `img.width > BEFORE_MAX_WIDTH (1280)` 时按宽度等比缩放（**绝不因高度过大把宽度压成 300–400px 细长条**）；
   - 缩放后若 `img.height > BEFORE_MAX_HEIGHT (1600)`，裁剪顶部视口区域 `img.crop((0, 0, img.width, BEFORE_MAX_HEIGHT))`；
   - 经 WebP 质量阶梯 `78 → 62 → 46 → 34` 压缩至 `<= BEFORE_MAX_BYTES (45_000)`（仍超限时再配合轻度等比缩放 `0.85 → 0.7`）。
3. **After 图离屏双描边画框**：
   - 解码 `ElementClip.image_bytes` 转 RGB，按 `sx = img.width / clip.clip_width`、`sy = img.height / clip.clip_height` 换算 DPR 像素矩形并钳位至 `[0, w-1] × [0, h-1]`；
   - 用 `PIL.ImageDraw.Draw(img)` 绘制 1px 白色外描边 + 3px `#E53935` 高亮红框（零系统字体依赖）；
   - 经 WebP 质量阶梯 `80 → 65 → 50 → 35` 压控在 `<= AFTER_MAX_BYTES (25_000)`；若 Pillow 未编入 WebP 则记一次 warning 降级 JPEG（`.jpg`）。
4. **Pillow 缺失优雅降级**：
   - `ImportError` 时记一次 `warning`，Before / After 直接原子写入原始脱敏/裁剪 PNG（`.png`），零崩溃、零 DOM 副作用。
5. **xdist 并发原子写盘**：
   - 文件名 `ev-<uuid12>-{before,after}.{webp|jpg|png}`，同目录临时文件 + `os.replace()`；路径在 `PROJECT_ROOT` 内时返回相对 POSIX 路径，仓外返回绝对 POSIX 路径。

#### A.4 动作前采集 → 验证后落盘全路径状态机（`PersistenceHandler` & `SelfHealOrchestrator`）

- **`SelfHealOrchestrator.run()` 入口第一时间执行 `self._last_failure_evidence = None`**，彻底消除高风险页豁免或连续调用间旧现场图串图隐患。
- **6 类分支**：
  - 正常新策略成功（`stage → commit`）：`stage()` 内存采 `ElementClip` 挂入 `_pending[attempt_id]`，`commit_pending()` 压缩落盘 Before/After 并写 `HealingRecord`；`discard_pending()` 仅释内存，零孤儿文件。
  - 链式二次修复（Round 1 失败 → Round 2 修叶）：Round 1 `discard_pending()` 释内存，仅 Round 2 最终生效的叶子落盘。
  - L1 缓存复用（`proposal.cached_outcome`）：`resolve()` 返回前（动作前）采集并落盘 Before/After 并写 `HealingRecord`。
  - `dry_run=True`：落盘 Before + 候选局部 After 供人审（`trace_path` 同步透传）。
  - 轮次耗尽升级（`record_escalation`）：一次性消费并清空 `_last_failure_evidence`（仅非豁免失败路径填充），产出 Before 图 + `trace_path`（`after_image=None`）。
  - 高风险页豁免（`high_risk_page_excluded`）：入口已清缓存且显式不落盘截图与 trace（`before_image=after_image=trace_path=None`）。

#### A.5 轻量化视觉取证看板（`src/selfheal/reporting/dashboard.py`）

- 签名：`render_dashboard(records, cost=None, *, embed_images=False, base_dir=None)` 与 `write_dashboard(records, out_path, cost=None, *, embed_images=False, base_dir=None)`，外加 `python -m selfheal.reporting.dashboard --records ... --out ... --embed-images`。
- **主表列数严格对齐**：最左侧新增「取证」展开按钮列，共 **9 列**（展开按钮 / 原定位器 / 新定位器 / 策略 / 置信度 / 根因 / 轮次 / 类型 / 结果）；空表占位行与全部 `<tr class="detail-row">` 统一使用 **`<td colspan="9">`**（单测显式断言 `<th>` 列数 == `colspan`）。
- 汇总行 `<tr data-kind="...">` 保持单行（守住 `test_dashboard.py:53`），详情行 `<tr class="detail-row" data-detail-for="{idx}" hidden>` 另起一行，包含源码归因（`defined_at`/`invoked_at`/`test_nodeid`/`locator_kind`/`calibration_key`）、Before/After 双栏对比卡片（支持原生 `<dialog>` 放大查看）与只读 `playwright show-trace <path>` 一键复制按钮。
- **Windows 跨盘符安全相对路径**：`embed_images=False` 计算外链相对路径时捕获 `os.path.relpath` 的 `ValueError`，回退为 `resolved_path.as_uri()`；`embed_images=True` 按魔术字节判定 MIME 内联 `data:<mime>;base64,...`，缺失文件降级为占位文案不崩溃。

---

### 3.2 模块 B：`P1-3` 白名单参数迁移与引用计数 LibCST 补丁闭环

#### B.1 可选依赖与降级口径（`pyproject.toml`）

- 新增 `[project.optional-dependencies].patch = ["libcst>=1.1"]`；`pillow>=10` 保持在 `llm` 并补齐注释；CI `unit` job 升级为 `pip install -e ".[dev,llm,patch]"`，配合 `sys.meta_path` 屏蔽 `libcst`/`PIL` 专项单测验证无包降级。

#### B.2 建议 JSON 扩展（`src/selfheal/reporting/fix_proposals.py`）

- `write_fix_proposal()` 新增向后兼容可选参数：`defined_at`、`invoked_at`、`test_nodeid`、`locator_kind`、`locator_spec`、`calibration_key`。
- **不写入 `before_image` / `after_image`**（不污染 PR diff），**严禁接收或写入 `trace_path`**；`fix-proposals.md` 保持原有 6 列不变。

#### B.3 LibCST 白名单补丁引擎（新增 `src/selfheal/reporting/code_patcher.py`）

1. **前置准入与防线**：
   - 仅处理 `verified is True`、`confidence >= min_confidence`（默认 `0.80`）、`new_selector` 非空且 `!= original_selector`；
   - **禁止可执行选择器含内部规范前缀**：若 `new_selector` 以 `("role:", "text:", "label:", "placeholder:", "testid:", "frame:")` 开头，保守跳过（`reason="canonical_selector_not_executable"`）；
   - 坐标优先 `defined_at`（回退 `invoked_at`），路径穿越校验确保目标在 `repo_root` 内、后缀 `.py` 且不在 `src/selfheal/` 内；
   - 同 `(file, line, original_selector)` 重复提案自动去重，不同 `new_selector` 冲突全跳过（`reason="conflicting_proposals"`）。
2. **统一从目标行 `cst.Call` 出发匹配**（删除无实际运行态来源的“`defined_at` 直接落常量赋值行”死分支）：
   - 通过 `MetadataWrapper` + `PositionProvider` + `ParentNodeProvider` + `ScopeProvider` 在 `pos.start.line <= target_line <= pos.end.line` 区间锁定接收者任意的定位器调用（`locator` / `get_by_role` / `get_by_text` / `get_by_label` / `get_by_placeholder` / `get_by_test_id`）；
   - **同类型匹配（`locator`）**：比对首参字面量或解析出的单模块常量字面量是否等于 `original_selector`；
   - **跨类型匹配（`get_by_*`）**：**严格消费 `proposal["locator_spec"]`**（比对 `kind`、`value` 与 `options`）；若提案缺失 `locator_spec`，立即保守跳过（`reason="missing_locator_spec"`），绝不拿规范串与首参硬比对。
3. **完整的定位器链保守跳过边界**：
   - 若 `locator_spec.chain` 非空 → 跳过（`reason="chained_locator_call"`）；
   - 定义禁用链式修饰集合 `_CHAIN_MODIFIERS = {"locator", "get_by_role", "get_by_text", "get_by_label", "get_by_placeholder", "get_by_test_id", "get_by_alt_text", "get_by_title", "filter", "nth", "first", "last", "and_", "or_", "frame_locator"}`：
     - **上游**：若目标 `Call` 的接收者本身源自上述任一链式修饰 → 跳过（`chained_locator_call`）；
     - **下游**：若目标 `Call` 的直接父节点属性访问属于上述任一链式修饰 → 跳过（`filter` 记 `has_filter_chain`，其余记 `chained_locator_call`）；下游接终结动作（`.click()` / `.fill()` / `.wait_for()` / `.native` 等）或赋值/返回则放行！
4. **跨类型白名单迁移与字面量安全引用**：
   - 仅保留 `{"description", "fallback"}` 两个 kwarg，强制剥离 `{"name", "exact", "level", "checked", "pressed", "selected", "expanded", "disabled", "include_hidden"}`；出现白名单外未知 kwarg、`*args`/`**kwargs`、动态表达式/f-string/嵌套调用（含 `re.compile`）或语义常量实参时全部保守跳过；
   - 新选择器字面量通过 `_quote_selector(new_selector)` 生成：仅当含 `"` 且不含 `'`、`\`、换行时包单引号 `'[data-testid="new"]'`，其余一律走 `repr(new_selector)` 保证语法绝对合法。
5. **单模块常量引用计数（`ref_count`）**：
   - 从 `locator(CONST)` / `locator(self.CONST)` / `locator(Cls.CONST)` 反查同模块/同类静态字面量定义（排除重赋值、多目标赋值与 `ref_count == 0`）；
   - 模块级常量走 LibCST `ScopeProvider` 精确计数；类级常量统计同类（及同模块子类）内 `self.CONST`/`cls.CONST` 与全模块 `Cls.CONST` 读引用；
   - `ref_count == 1` → 就地更新常量字面量（`action="constant_update"`）；
   - `ref_count >= 2` → 默认保守跳过（`reason="multi_ref_constant"`）并返回单模块全部引用行号；`patch_multi_ref=True` 时保持常量不动、仅改写失效调用点实参（`action="multi_ref_callsite_update"`）并仍附全量引用行号。
6. **逆序多补丁与 `ast.parse` 语法门禁**：
   - 同文件按 `target_line` 降序应用无冲突改写，落盘前强制 `ast.parse` 校验，原子写入 UTF-8 无 BOM 源码并输出 unified diff 预览。

#### B.4 `scripts/propose_pr.py` 集成（精简 4 参数）

- 新增 4 个参数：`--apply-patches`、`--patch-multi-ref`、`--min-confidence`（默认 `0.80`）、`--repo-root`（默认项目根）；默认不传 `--apply-patches` 时 100% 保持零 `selfheal` 依赖与原有输出逐字一致。
- 传 `--apply-patches` 时惰性导入 `code_patcher`，缺 `libcst` 打 `::warning::` 退回纯 Markdown PR；PR 正文展示「已自动应用补丁 + diff 折叠」「保守跳过原因表」「多引用常量人工核对清单（明确标注：引用计数为单模块作用域，跨模块 import 需人工核对）」。
- `load_proposals()` 剥离任何 `trace_path`，严禁输出或关联 `.zip` trace 文件；PR 始终 `--draft`。

---

## 四、已确认的 3 项拍板结论

1. **`libcst` 安装策略（选项 A）**：`pyproject.toml` 新增 `patch = ["libcst>=1.1"]`，本机与 CI `unit` job 安装并跑真 LibCST 单测，配合 `sys.meta_path` 屏蔽 `libcst` / `PIL` 降级单测。
2. **Before 图采集策略（选项 A）**：复用已脱敏的 `Scene.screenshot`，按 `max_width=1280` 等比缩放后对超出 `1600px` 高度裁剪顶部并压 WebP，零额外截图 IPC 且保住阶段 2 录放键。
3. **CI 改造范围（选项 A）**：`e2e` job 上传 `selfheal-dashboard` 时同步纳入 `reports/evidence` 防裂图；`propose-pr` job 维持默认纯 Markdown 快路径。

---

## 五、验收门禁清单

1. 多 `mask` 部分失效保留有效遮罩（`count()==0` 跳过不误报）、全失效记 warning 退回干净截图；
2. 真实 Chromium E2E：`MutationObserver` 断言 After 采集与完整自愈闭环 DOM mutation == `0`，点击后路由跳转场景仍产出准确 After 高亮图，重试失败零孤儿文件；
3. 20 条带图记录：`dashboard.html` 默认外链 `< 100KB`，`--embed-images` 单文件 `<= 2MB`；主表 `<th>` 列数（9）与详情行 `colspan` 严格对齐；Windows 跨盘符 `relpath` 回退 `as_uri()`；
4. `code_patcher` 全矩阵单测（同类型、跨类型 `locator_spec` 匹配与白名单零 `TypeError`、全链修饰跳过、单引用常量、多引用默认跳过 + 行号清单、`--patch-multi-ref`、规范前缀拦截、多补丁零漂移、路径穿越拦截、`ast.parse` 门禁）+ `sys.meta_path` 无 `PIL` / 无 `libcst` 全量 `pytest -m unit` 绿灯；
5. `ruff check .`、`ruff format --check .`、`pytest -m unit`、`pytest -m "e2e and not booking and not live and not ab"`、阶段 2/3 离线快照回归零劣化、规则 5 双轨文档同步。
