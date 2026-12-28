<!-- 本项目统一使用 UTF-8（无 BOM）编码。 -->
<div align="center">
  <h1>AutoAiSelfHeal</h1>

  <p>
    <a href="https://github.com/Testamentt/Auto_UITest_SelfHeal/actions/workflows/ci.yml"><img src="https://github.com/Testamentt/Auto_UITest_SelfHeal/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
    <a href="https://testamentt.github.io/Auto_UITest_SelfHeal/"><img src="https://img.shields.io/badge/Allure-Report-FF6D00?style=flat-square" alt="Allure Report"></a>
    <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square" alt="Python 3.10+">
    <img src="https://img.shields.io/badge/Playwright-UI%20Automation-2EAD33?style=flat-square" alt="Playwright">
    <img src="https://img.shields.io/badge/pytest-8-0A9EDC?style=flat-square" alt="pytest">
    <img src="https://img.shields.io/badge/LLM%20%2F%20VLM-OpenAI%20Compatible-4D6BFE?style=flat-square" alt="OpenAI Compatible LLM and VLM">
    <img src="https://img.shields.io/badge/SQLite-Knowledge%20Base-003B57?style=flat-square" alt="SQLite">
    <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue?style=flat-square" alt="MIT License"></a>
  </p>

  <p>面向 Playwright UI 自动化的 AI 自愈测试框架：在定位超时时采集现场、诊断根因、按多策略重定位并回试验证，将通过验证的修复沉淀到本地知识库并输出审计报告。</p>
</div>

> 定位：项目对外入口，覆盖核心能力、快速上手、常用命令、目录结构与文档导航。
> 关联：[docs/architecture.md](docs/architecture.md) 架构与度量口径 · [docs/decisions.md](docs/decisions.md) 架构决策记录（D1–D35） · [docs/evidence/](docs/evidence/) 实测证据

## 项目预览

正式被测对象是**票多星票务平台**（React + Vite 单页前端，同时承载管理端 `/login` 与客户端商城 `/shop`；Spring Boot 后端 `booking-api` 提供 `http://localhost:8088/api`）。框架接入真实业务系统时六层源码保持零改动，仅在测试层新增页面对象与 API 客户端。

<div align="center">
  <img src="docs/evidence/booking-admin-dashboard.png" alt="票多星管理端数据概览" width="49%">
  <img src="docs/evidence/booking-shop.png" alt="票多星客户端商城" width="49%">
  <p><sub>左：票多星管理端数据概览（登录后） · 右：客户端商城 /shop</sub></p>
</div>

可查看的在线与本地产物：

- 在线 Allure 审计报告（每次 `main` 推送后由 CI 自动发布）：<https://testamentt.github.io/Auto_UITest_SelfHeal/>
- 自研 HTML 自愈取证看板：执行常规 e2e 后打开本地 `reports/dashboard.html`（默认外链 `reports/evidence/*.webp` 脱敏 Before/After 对比图与只读 `playwright show-trace` 命令；支持 `python -m selfheal.reporting.dashboard --embed-images` 导出单文件版）
- 已归档的实测证据与基准报告：[docs/evidence/](docs/evidence/)（所有可复现数字以 [docs/architecture.md](docs/architecture.md) 度量表为唯一事实源）

## 核心能力

AutoAiSelfHeal 围绕 Playwright 执行超时后的自动恢复与风险控制设计，所有机制均为显式配置、可降级、可审计。

### 多策略自愈闭环

定位动作超时后，框架先清理干扰弹窗，再按「由低成本到高成本」执行自愈链：

1. **知识库精确命中（L1）**：按页面与结构指纹查找历史修复记录（叠加 `0.7 ** fail_count` 衰减权重），校验当前页唯一命中后直接复用。
2. **启发式匹配（L2）**：基于文本、属性、W3C AccName（`accessible_name`）与词元重叠度打分，确定性执行、零模型成本。
3. **语义定位（L3 / L2.5）**：先用本地向量检索历史修复（默认 `NgramEmbedding`，可选安装 `.[semantic]` 启用 `fastembed` 本地 ONNX `BAAI/bge-small-zh-v1.5`，缺包/断网安全降级回 `ngram`）；启用真实语义后端时在调 LLM 前额外执行 **L2.5 零样本候选语义打分**（带 `min_sim` + `min_margin` 双重防误截胡保护）；仍未命中时再调用 LLM 语义定位（描述在页面中缺乏语义依据时直接拦截，不产生无效模型调用）。
4. **视觉定位（L4）**：调用 VLM 结合页面截图从真实 DOM 候选集中选定位器，并与 L2 结构分交叉加权，拒绝模型臆造定位器。

任一策略产出合格候选且达到早接受阈值即短路返回，不再调用后续昂贵策略；各候选按自身策略阈值过滤后再择优，避免高分未达标候选遮蔽达标候选。闭环与诊断、置信度、快速探测细节见 [docs/architecture.md](docs/architecture.md)。

### 知识库沉淀与失效防护

自愈回试验证通过后，修复记录写入本地 SQLite（WAL 模式，支持多进程并发安全 `user_version 2 → 3` 迁移与 4 列唯一索引含 `frame_chain`）供后续复用，并设有四道防护避免错点与坏经验滞留：

- 复用前强制校验候选定位器在当前页**唯一命中**（多命中会被 Playwright strict mode 拒绝）。
- L3 语义向量只编码元素自身字段（文本、去重后的 `accessible_name`、`aria-label`、`placeholder`、`name`、`title`、`data-testid`、`id`），不混入兄弟文本与标签路径，防止同父节点下不同按钮互相高分误匹配。
- 采纳前执行身份护栏，结构键或语义文本双方有值但不一致时直接拒绝并转入 `reports/review-queue.md` 待人审。
- **L1/L3 统一保守负反馈与衰减淘汰**：复用重试失败经 4 重门控（`knowledge.write_negative_feedback` 开关、重试现场完整、独立错误流无 5xx/断连、针对复用定位器的明确定位故障）递增 `fail_count`；检索打分乘 `0.7 ** fail_count`，`fail_count >= 2` 自动撤销 `is_verified` 并退出 L1 短路；单次复用成功 `-1` 衰减恢复，重新完整验证写回清零；配套 `scripts/knowledge_admin.py`（支持 `--stats` / `--prune --min-fail-count` / `--dedupe` / `--export` / WAL 分批 `--reindex`）与 `scripts/verify_case.py` 负责日常运维。

### 零侵入接入（休眠式 `pytest11` 插件 + 接口代理）

框架通过默认休眠的 `pytest11` 插件（`auto_ai_selfheal = "selfheal.plugin.pytest_plugin"`）与 `HealingPage` / `HealingFrameLocator` 代理对象接入，不修改 Playwright 全局行为（D5 / D34）：

- **默认休眠、顶层零重导入**：外部工程安装后不传 `--selfheal` 时插件完全休眠（`pytest --collect-only` 零重模块导入、零 DB/报告产物；即使请求 `healing_page` 也仅返回零重依赖轻量透传代理，原样透传原生 Playwright 行为同时兼容 `description` / `fallback` / `.native` 写法，守住 D5 开关自愈 POM 零改动）；显式传 `--selfheal` 即开箱启用 `selfheal_settings` / `healing_page` 两个公开夹具（不覆写 `pytest-playwright` 的 `page` 夹具）。
- **跨 `iframe` 与 open Shadow DOM 自愈**：开启自愈时代理 `locator(sel, description=..., fallback=...)`、7 个语义入口（`get_by_role` / `get_by_label` / `get_by_placeholder` / `get_by_text` / `get_by_test_id` / `get_by_alt_text` / `get_by_title`）、任意嵌套 `frame_locator(...)`（含 `first`/`last`/`nth`、跨帧 L1 隔离与跨帧密码框遮罩、跨域/不可达快速降级）及链式派生（含 `and_`/`or_` 与代理参数解包）上的 10 个核心交互动作，并原生穿透嵌套 open Shadow DOM（自动禁用不可穿透的 XPath）；`HealingPage.native` 与休眠态透传代理对齐，且休眠态 `close()` 绝不误关底层浏览器页面。
- **断言刻意不自愈**：断言须使用 `expect(healing_page.native)`、`expect(locator(...).native)`、`expect(get_by_*(...).native)`、`expect(page.frame_locator(...).locator(...).native)`（勿把 `HealingFrameLocator.native` 传给 `expect()`）或 `BasePage.expect_text()`，防止掩盖真实业务缺陷。

### 风险控制与模型韧性

自愈默认定位为辅助恢复与建议生成，不自动改写测试源码：

- **风控闸门**：支持高风险页 URL glob 豁免（`exclude_url_patterns`，豁免页强制拦截 `fallback` 与前置清弹窗且不落盘取证截图）、`dry_run` 只出建议不换定位器（同样阻断 `fallback` 与前置清弹窗）、基于修复建议的草稿 PR（`scripts/propose_pr.py` 默认纯 Markdown 建议，可选装 `.[patch]` 启用 `--apply-patches` LibCST 白名单补丁与单模块多引用常量行号清单，严禁附带 Trace `.zip`、绝不自动合并）、两轮上限与耗尽升级人工，以及真自愈与 flaky 分开统计。
- **调用韧性（D25）**：`llm/resilience.py` 统一封装指数退避与进程内共享的三态熔断器，显式关闭底层 SDK 重试防止叠加放大；配置错（401/403）不重试不熔断，熔断短路走既有降级且不计入真实请求成本。
- **快速探测（D22）**：动作前默认以 2.5s 短探测替代等满 30s 默认超时，仅加快进入闭环的速度，不改变最终定位结论，可按需关闭恢复原行为。

## 快速开始

### 环境准备

要求 Python 3.10+。Windows 可直接运行一键初始化脚本（创建 `.venv`、安装依赖与 Chromium 并复制配置示例）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts/bootstrap.ps1
```

手动安装（macOS / Linux / Windows 通用）：

```bash
pip install -e ".[dev,llm]"
# 如需一次装齐全部可选扩展（LLM/VLM + fastembed 语义向量 + LibCST 代码补丁）：
# pip install -e ".[dev,all]"
# 或按需单独安装：
# pip install -e ".[dev,llm,semantic]"   # 本地 ONNX 语义向量（fastembed / BAAI/bge-small-zh-v1.5）与 L2.5 零样本打分
# pip install -e ".[dev,llm,patch]"      # LibCST 白名单自动代码补丁（propose_pr --apply-patches / selfheal patch）
playwright install chromium
cp config/settings.example.yaml config/settings.yaml
cp .env.example .env
```

模型配置说明：

- 代码默认基线为 `deepseek-v4-flash`（`OPENAI_API_KEY`）与 `qwen3-vl-plus`（`DASHSCOPE_API_KEY`），详见 `config/settings.example.yaml`。
- 任意 OpenAI 兼容网关或模型均可在 `config/settings.yaml` 中通过 `base_url`、`model` 与 `api_key_env` 覆盖，三者必须指向同一服务平台，否则会返回 401。
- 未配置模型密钥时框架仍可完整运行：单元测试、常规 e2e、知识库精确/语义检索与 L2 启发式定位均不依赖外呼模型，LLM/VLM 策略会自动安全降级。

### 常用命令

```bash
# 单元测试（不依赖浏览器与网络，CI 门禁口径）
pytest -m unit

# 常规端到端测试（自建演示页与弹窗页，CI 默认 e2e 口径）
pytest -m "e2e and not booking and not live and not ab"

# 票多星真实系统用例（需先启动前端 3001 与后端 8088，未启动或缺少凭据自动 skip）
pytest -m booking

# 真实模型冒烟（产生外部 API 调用费用，需有效密钥）
pytest -m live

# 命令行开关（正式参数推荐 --selfheal-*；旧别名 --no-selfheal / --trace-healing / --no-trace-healing 保留兼容并输出 DeprecationWarning）
pytest --selfheal                                             # 外部工程显式激活 pytest11 插件
pytest --selfheal --selfheal-config config/settings.yaml      # 显式指定配置（缺失或非法直接报 UsageError）
pytest -m "e2e and not booking and not live and not ab" --selfheal-disable
pytest -m "e2e and not booking and not live and not ab" --selfheal-trace

# 代码静态检查与格式检查
ruff check .
ruff format --check .
```

基准评测、A/B 对比与运维脚本：

```bash
# A/B 对比：默认跑 10 个构造失效场景；加 --rounds 2 测多轮稳定性
python scripts/ab_compare.py
python scripts/ab_compare.py --rounds 2

# 真实票多星 A/B 对比（4 个真实页面改版场景）
python scripts/ab_compare.py --scenario-file tests/e2e/test_ab_booking_scenarios.py --rounds 2

# 快速探测耗时基准（默认单条用例，加 --full 跑全量常规 e2e）
python scripts/benchmark_probe.py

# 模型韧性退避 vs 熔断模拟演示
python scripts/resilience_demo.py

# 统一打包 CLI（安装后开箱即用，不依赖仓库 scripts/ 目录）
selfheal doctor                                               # 一键体检依赖、配置、只读知识库与密钥就绪态（支持 --json）
selfheal dashboard --embed-images --out reports/dashboard-standalone.html
selfheal brief                                                # 渲染修复记录人审简报
selfheal kb stats                                             # 知识库只读统计（另支持 verify / prune / vacuum / check）
selfheal patch --min-confidence 0.80                          # 默认预览 LibCST 补丁 Diff，加 --apply 写入

# 修复记录人审简报与单文件视觉取证看板导出（仓库脚本入口）
python scripts/heal_brief.py
python -m selfheal.reporting.dashboard --embed-images --out reports/dashboard-standalone.html

# 基于修复建议开草稿 PR（默认纯 Markdown；装 .[patch] 后支持 --apply-patches / --patch-multi-ref，绝不自动合并）
python scripts/propose_pr.py --apply-patches --min-confidence 0.80

# 离线结构化快照基准评测（默认 v1 ngram；安装 .[semantic] 后支持 --embedding fastembed）、人工标注与三档分桶校准（纯 numpy）
python scripts/offline_eval.py
python scripts/offline_eval.py --embedding fastembed --out-dir reports/baseline-v2-fastembed
python scripts/label_eval_cases.py --file reports/labels.jsonl --import-from reports/offline-eval/predictions.jsonl
python scripts/label_eval_cases.py --file reports/labels.jsonl --stats
python scripts/calibrate_confidence.py --labels reports/labels.jsonl --out-report reports/calibration-report.md --out-yaml reports/calibration-buckets.yaml

# 知识库统计、清理、去重与 WAL 分批重编码（写操作默认 dry-run，加 --apply 生效）
python scripts/knowledge_admin.py --stats
python scripts/knowledge_admin.py --prune --older-than 30 --min-fail-count 2
python scripts/knowledge_admin.py --dedupe
python scripts/knowledge_admin.py --reindex --embedding fastembed
python scripts/verify_case.py --list
```

### 联调票多星被测系统

本地运行 `-m booking` 或真实页面 A/B 对比前，确认票多星前端运行在 `http://localhost:3001`、后端运行在 `http://localhost:8088/api`，并在 `.env` 中配置三个凭据变量：

```bash
BOOKING_ADMIN_USERNAME=admin
BOOKING_ADMIN_PASSWORD=<管理员密码>
BOOKING_CUSTOMER_PASSWORD=<客户测试账号密码>
```

客户端账号 `selfheal_customer` 首次由 fixture 自动注册，之后复用；若本机服务未启动或凭据缺失，相关用例会自动 skip。

## 项目结构

框架采用六层单向依赖结构，目录与层级一一对应，并由 `tests/unit/test_layering.py` 的 AST 检查强制守护：

```text
AutoAiSelfHeal/
├── config/
│   └── settings.example.yaml     # 运行时配置模板（复制为 settings.yaml 使用）
├── src/selfheal/
│   ├── cli.py                    # 统一打包 CLI 入口（selfheal doctor / dashboard / brief / kb / patch）
│   ├── config.py                 # Pydantic 严格配置加载与校验
│   ├── contracts.py              # 中立层 DTO（LocatorSpec / CallSite / FailureContext / HealOutcome）、resolve_playwright_locator 与 @skip_selfheal_frame
│   ├── dom/                      # 中立层 DOM 解析、指纹、候选提取与紧凑摘要
│   ├── engine/                   # 能力层：Playwright 封装、HealingLocator / HealingFrameLocator、弹窗守卫、智能等待
│   ├── collect/                  # 采集层：跨帧安全遮罩截图、DOM 快照、网络日志、现场内联 trace
│   ├── agent/                    # Agent 层：编排器、诊断器、分桶置信度校准、持久化与 strategies/
│   ├── llm/                      # 模型抽象层：LLM/VLM 接口、工厂、注册表、韧性、录放缓存与本地向量
│   ├── knowledge/                # 知识库层：KnowledgeBackend、SQLite（user_version 3）/ Memory 实现
│   ├── plugin/                   # 装配层：PEP 562 懒导出、HealingPage 组合根与默认休眠 pytest11 插件（pytest_plugin.py）
│   └── reporting/                # 展示层：Allure 桥、指标、离屏视觉取证（evidence.py）、HTML 看板、LibCST 补丁（code_patcher.py）与修复建议
├── tests/
│   ├── conftest.py               # 仓内基座与 SUT fixtures、基线守卫、xdist 聚合
│   ├── unit/                     # 单元测试（-m unit，含分层/编码/配置/pytester 插件守卫）
│   ├── fixtures/eval/            # 阶段 2 浏览器归档结构化快照与 30 条离线评测样本集
│   └── e2e/                      # 演示页、弹窗页、风控边界、语义定位器、跨 iframe/Shadow DOM、双口径挑战与票多星 pages/api
├── scripts/                      # 初始化、A/B 对比、离线评测、标注与三档校准、基准、简报、知识库运维、PR 与通知
├── docs/
│   ├── architecture.md           # 架构、核心链路、风险边界与唯一度量口径
│   ├── decisions.md              # 公开架构决策记录（D1–D34）
│   └── evidence/                 # 已归档的实测报告与截图证据
└── .github/workflows/ci.yml      # CI：unit 门禁 → e2e → Allure 发布 / 草稿 PR / 告警
```

## 常见问题

| 现象 | 原因与处理 |
| :--- | :--- |
| 调用模型返回 401 | `config/settings.yaml` 中 `base_url`、`model` 与 `api_key_env` 指向了不同平台；三者须保持同源 |
| `expect(page.locator(...))` 报 `Unsupported type` | Playwright 原生 `expect()` 不接受代理对象，改用 `expect(page.locator(...).native)`、`expect(page.get_by_*(...).native)`、`expect(page.frame_locator(...).locator(...).native)`（勿传 `HealingFrameLocator.native`）或 `BasePage.expect_text()` |
| 无外呼密钥时用例能否运行 | 可以。`unit`、常规 `e2e`、L1/L3 本地检索与 L2 启发式均不依赖外部模型，缺失密钥时 LLM/VLM 自动降级 |
| 本机设了 `dry_run: true` 导致 e2e 直接失败 | `conftest.py` 的基线守卫会拦截配置漂移，防止 e2e 静默跑成非预期模式；恢复 `healing.enabled: true` 与 `dry_run: false` 即可 |
| 慢页面在 2.5s 内尚未渲染完就触发自愈 | 快速探测默认 `2500ms`；可调大 `healing.probe.timeout_ms`，或设 `healing.probe.enabled: false` 恢复 Playwright 默认超时 |
| `-m booking` 用例全部被 skip | 票多星本地服务未在 `3001`/`8088` 启动，或 `.env` 缺少 `BOOKING_ADMIN_USERNAME` / `BOOKING_ADMIN_PASSWORD` / `BOOKING_CUSTOMER_PASSWORD` |
| 非中文环境或 Windows 出现乱码 / 编码测试失败 | 全仓文本文件统一 UTF-8（无 BOM），由 `tests/unit/test_file_encoding.py` 强制校验 |

## 文档与许可

- 系统架构、链路边界与唯一度量口径：[docs/architecture.md](docs/architecture.md)
- 架构决策记录（D1–D35）：[docs/decisions.md](docs/decisions.md)
- 实测报告与证据归档：[docs/evidence/README.md](docs/evidence/README.md)
- 开源许可：MIT，见 [LICENSE](LICENSE)
