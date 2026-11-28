# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""pytest 公共 fixture（测试分层）。

- `-m unit`：单元测试，不依赖浏览器 / 网络（不请求下方浏览器 fixture）。
- `-m e2e`：集成 / 端到端测试，使用 healing_page / disabled_page（需要浏览器内核）。
- 自愈开关：CLI `--selfheal` / `--no-selfheal` 优先于 `settings.healing.enabled`。
- e2e/booking 用例带基线守卫——本机配置开了 `healing.dry_run` / 关掉自愈会直接 fail
  并提示"本机配置会污染 e2e"，而不是让 e2e 集体失败后靠猜。
- trace 开关：CLI `--trace-healing` / `--no-trace-healing` 优先于 `settings.browser.trace`；
  同一取值以 provider 形式注入 `HealingPage`，使采集器的"是否在录制"判定显式化。

注意：engine（含 playwright）在 fixture 内**惰性导入**，使 `-m unit` 无需安装 playwright 即可收集运行。
"""

from __future__ import annotations

import contextlib
import os

import pytest

from selfheal.collect.collector import TRACE_RECORDING_KWARGS
from selfheal.config import Settings, load_settings
from selfheal.knowledge.base import KnowledgeBackend
from selfheal.reporting.allure_bridge import (
    _HAS_ALLURE,
    apply_dynamic_labels,
    attach_file,
    write_environment,
)

# 会话级自愈记录聚合（写 HTML 看板的运行时生成路径）
_session_reporters: list = []


@pytest.fixture(autouse=True)
def _allure_auto_labels(request):
    """按 marker 优先级（healing > e2e > unit）自动打 Allure epic/feature 标签。

    无 allure-pytest（_HAS_ALLURE=False）时零开销直通；dynamic 标签须在测试
    上下文（fixture/setup 期）调用，故放 autouse fixture 而非收集钩子。
    """
    if _HAS_ALLURE:
        apply_dynamic_labels(request.node)
    yield


@pytest.fixture(autouse=True)
def _reset_circuit_breakers():
    """用例间复位**进程内共享**的熔断器注册表。

    熔断器按「端点 + 模型 + 语义配置」在进程内复用（见 `llm/resilience._BREAKERS`）——
    这是让"连续失败"跨用例累计的必要设计，但也意味着上一条用例打出的熔断会污染下一条
    （默认阈值 3，一旦某用例把端点打红，后续用例会直接 CircuitOpenError 短路）。
    生产路径不需要复位（熔断自愈），测试必须复位才能保证用例顺序无关。
    """
    from selfheal.llm.resilience import reset_breakers

    reset_breakers()
    yield
    reset_breakers()


def pytest_addoption(parser):
    group = parser.getgroup("selfheal", "AI 自愈开关")
    group.addoption(
        "--selfheal",
        dest="selfheal",
        action="store_true",
        default=None,
        help="强制开启自愈（优先于配置）",
    )
    group.addoption(
        "--no-selfheal",
        dest="selfheal",
        action="store_false",
        help="强制关闭自愈，回退原生 Playwright 行为",
    )
    # 注意：pytest 自带 --trace（进入 pdb），故本框架用 --trace-healing 避免冲突
    group.addoption(
        "--trace-healing",
        dest="trace_healing",
        action="store_true",
        default=None,
        help="录制 Playwright trace（优先于配置，用于视频回放）",
    )
    group.addoption(
        "--no-trace-healing",
        dest="trace_healing",
        action="store_false",
        help="不录制 trace",
    )


@pytest.fixture(scope="session")
def settings() -> Settings:
    """会话级配置（从 `config/settings.yaml` 加载，缺失时用默认值）。

    `SELFHEAL_PROBE_DISABLED=1` 时把 `healing.probe.enabled` 覆盖为 False——供
    `scripts/benchmark_probe.py` 做「探测开/关」对比基准，**无需改仓库配置文件**。
    取不到该字段（老配置对象）时静默跳过，不影响既有用例。
    """
    loaded = load_settings()
    if os.getenv("SELFHEAL_PROBE_DISABLED"):
        probe = getattr(loaded.healing, "probe", None)
        if probe is not None:
            probe.enabled = False
    return loaded


# --- e2e 基线守卫（本机 gitignored 配置不得污染 e2e 结果） ---

# 受守卫的 marker：e2e 与 booking（booking 用例同样是端到端自愈链路）
_GUARDED_MARKERS = ("e2e", "booking")


def e2e_baseline_violation(settings: Settings, cli_selfheal: bool | None = None) -> str | None:
    """检查本机 `config/settings.yaml`（gitignored）是否把 e2e 跑成了"另一种模式"。

    问题：session 级 `settings` fixture 读本机配置，若本机开了"测试基线开关"
    （`healing.dry_run` = 仅报告不执行；`healing.enabled=false` = 关掉插件），
    e2e 会集体失败且报错点远离真实原因（"定位器还是超时"而不是"本机开了 dry_run"）。

    返回 None = 基线干净；否则返回给 `pytest.fail` 的提示文案。
    显式 CLI 覆盖（`--selfheal` / `--no-selfheal`）是"有意为之的开关"，不算污染。
    """
    if cli_selfheal is not None:
        return None
    polluted: list[str] = []
    if settings.healing.dry_run:
        polluted.append("healing.dry_run=true（仅报告不执行：修复不会真正重试）")
    if not settings.healing.enabled:
        polluted.append("healing.enabled=false（自愈插件被本机配置关闭）")
    if not polluted:
        return None
    return (
        "本机配置会污染 e2e：config/settings.yaml（gitignored）里的 "
        + "；".join(polluted)
        + "。请在本机配置中关闭上述开关，或用 CLI --selfheal / --no-selfheal 显式覆盖"
        "（显式 CLI 覆盖不算污染）。"
    )


def is_guarded_e2e_item(node) -> bool:
    """该用例是否属于 e2e/booking 层（守卫只对端到端用例生效，unit 零影响）。"""
    return any(marker.name in _GUARDED_MARKERS for marker in node.iter_markers())


@pytest.fixture(autouse=True)
def _e2e_baseline_guard(request):
    """e2e 层基线断言（判定逻辑见 e2e_baseline_violation）。

    - 只对 e2e/booking 用例生效；
    - `settings` 惰性获取：unit 用例不读本机 `config/settings.yaml`（零开销、零误伤）；
    - 失败发生在**任何浏览器 fixture 之前**（autouse + 同 scope 优先），
      报错直接指向"本机配置"，而不是半小时后某个定位器超时。
    """
    if not is_guarded_e2e_item(request.node):
        return
    cli = request.config.getoption("selfheal")
    if cli is not None:
        return
    violation = e2e_baseline_violation(request.getfixturevalue("settings"), cli)
    if violation:
        pytest.fail(violation, pytrace=False)


def _trace_active_provider(config, settings):
    """trace 录制状态 provider：CLI 覆盖优先，否则 `settings.browser.trace`。

    与 `context` fixture 里 `tracing.start` 的判定**同源**（同一 CLI / 配置取值），
    保证采集器拿到的"当前是否在录制"与外层实际录制状态一致——采集器据此显式判定，
    不再依赖 `tracing.stop()` 抛错的异常探测（Playwright 版本相关的实现细节）。
    provider 在每次 capture 时求值（会话内 CLI 取值不变，故结果稳定）。
    """
    cli = config.getoption("trace_healing")
    return lambda: settings.browser.trace if cli is None else cli


@pytest.fixture(scope="session")
def knowledge(tmp_path_factory) -> KnowledgeBackend:
    """会话级共享知识库（临时 SQLite：验证持久化，且不污染仓库）。"""
    from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore  # 惰性导入

    db_path = tmp_path_factory.mktemp("knowledge") / "knowledge.db"
    store = SqliteKnowledgeStore(str(db_path))
    yield store
    store.close()  # 会话结束关闭连接（临时库，Windows 下不关会锁文件）


@pytest.fixture(scope="session")
def browser_manager(settings):
    from selfheal.engine.browser import BrowserManager  # 惰性导入，避免单测强依赖 playwright

    with BrowserManager(settings) as manager:
        yield manager


@pytest.fixture
def context(browser_manager, settings, request):
    """函数级浏览器上下文（基座标准，见 docs/architecture.md 分层与 fixtures 小节）。

    开启 trace 时录制；teardown 保存 trace 并关闭上下文（修复 context 泄漏）。
    trace 开关：CLI --trace-healing/--no-trace-healing > settings.browser.trace。
    """
    from pathlib import Path

    cli = request.config.getoption("trace_healing")
    trace_enabled = settings.browser.trace if cli is None else cli
    ctx = browser_manager.new_context()
    if trace_enabled:
        ctx.tracing.start(
            **TRACE_RECORDING_KWARGS
        )  # 与 collector 内联 trace 恢复参数同源（两处取值必须一致）
    yield ctx
    if trace_enabled:
        trace_dir = Path(settings.browser.trace_dir)
        trace_dir.mkdir(parents=True, exist_ok=True)
        safe = request.node.name.replace("/", "_").replace("\\", "_")
        trace_path = trace_dir / f"trace-{safe}.zip"
        # trace 保存失败不影响用例结果
        with contextlib.suppress(Exception):
            ctx.tracing.stop(path=str(trace_path))
            _attach_trace_to_allure(trace_path)  # trace 作为证据附件进报告
    ctx.close()


def _attach_trace_to_allure(trace_path) -> None:
    """把已落盘的 trace 附到 Allure 报告（统一经 allure_bridge：best-effort）。"""
    attach_file(trace_path, name="Playwright Trace（回放）")


@pytest.fixture
def page(context):
    """函数级原生页面（基座标准，见 docs/architecture.md 分层与 fixtures 小节）。

    有意覆盖 pytest-playwright 自带的 page fixture——本框架用自研 BrowserManager 控制生命周期。
    """
    return context.new_page()


@pytest.fixture
def pom(page):
    """POM 工厂：`demo = pom(DemoPage)`。

    POM 面向 Page 接口编写，自愈开/关由注入的 page 决定（注入原生 page 则原生、
    注入 healing_page 则带自愈）。配合 BasePage 使用。
    """

    def _factory(pom_cls):
        return pom_cls(page)

    return _factory


@pytest.fixture
def healing_page(settings, knowledge, context, request):
    """自愈页面插件。开关：CLI > settings.healing.enabled；trace 状态经 provider 注入。"""
    from selfheal.plugin.healing_page import HealingPage  # 惰性导入（装配层在 plugin/）

    cli = request.config.getoption("selfheal")
    page = HealingPage(
        context.new_page(),
        settings,
        knowledge=knowledge,
        enabled_override=cli,
        trace_active=_trace_active_provider(request.config, settings),
    )
    _session_reporters.append(page.reporter)  # 登记 reporter 供会话结束聚合写看板
    yield page
    page.close()  # 释放自愈资源（orchestrator 自建资源；注入的会话级 knowledge 由 fixture 关闭）


@pytest.fixture
def disabled_page(settings, context):
    """强制关闭自愈的页面，用于验证"关闭=原生行为"。"""
    from selfheal.plugin.healing_page import HealingPage  # 惰性导入（装配层在 plugin/）

    yield HealingPage(context.new_page(), settings, enabled_override=False)


@pytest.fixture
def offline_healing_page(settings, context, request):
    """**离线**自愈页面：自愈开启，但关闭 LLM / VLM / embedding（只跑规则式 + 启发式策略）。

    真实模型可用后，"故意不可自愈"的场景不再确定——
    LLM/VLM 仍可能为与页面无关的描述给出高置信候选（自报置信度 + 语义路径无 L2 交叉校验），
    使 D6 兜底用例变成"模型心情驱动"的抖动用例（全量跑实测：同一用例在全量中点到 ghost、
    单文件跑却走 fallback）。需要"确定性不可自愈"的场景请用本 fixture，并断言模型调用为 0。
    """
    from selfheal.plugin.healing_page import HealingPage  # 惰性导入（装配层在 plugin/）

    # 不污染 session 级 settings：深拷贝后关闭模型与持久化知识库
    offline = settings.model_copy(deep=True)
    offline.llm.enabled = False
    offline.vision.enabled = False
    offline.embedding.enabled = False
    offline.knowledge.backend = "memory"
    page = HealingPage(
        context.new_page(),
        offline,
        enabled_override=True,
        trace_active=_trace_active_provider(request.config, offline),
    )
    _session_reporters.append(page.reporter)
    try:
        yield page
    finally:
        page.close()


# --- 票多星票务平台被测系统（marker booking；需本地票多星环境，CI 不跑） ---
# 角色语义：admin = 平台管理员（管理端 UI 登录与 API 造数/清理共用其凭证）；
# 客户 = 商城买家（用户名固定 selfheal_customer，首次经 /api/user/register 注册后复用）。


@pytest.fixture(scope="session")
def booking_api(settings):
    """票多星管理端 API 客户端（造数/清理与落库校验；凭证缺失或后端未启动时 skip）。

    与既有被测系统 fixture 同款取舍：凭证缺失 → skip；凭证已配置但后端不可用同样 skip
    （外部依赖缺失不该让 `pytest -m e2e` 必然红）。
    """
    import pytest as _pytest

    from tests.e2e.api.booking_client import (
        BookingAdminCredentials,
        BookingApiClient,
        BookingApiError,
    )

    sut = settings.sut
    try:
        credentials = BookingAdminCredentials.from_env(
            sut.admin_username_env, sut.admin_password_env
        )
    except BookingApiError as exc:
        _pytest.skip(f"票多星管理员凭证未配置：{exc}")
    client = BookingApiClient(sut.api_base_url, credentials)
    try:
        client.login_admin()
    except BookingApiError as exc:
        client.close()
        _pytest.skip(f"票多星后端不可用（{sut.name} 未启动？）：{exc}")
    yield client
    client.close()


def _open_booking_page(settings, knowledge, context, request):
    """构建开启自愈的 HealingPage 并登记 reporter（票多星各 fixture 共用装配）。"""
    from selfheal.plugin.healing_page import HealingPage  # 惰性导入（装配层在 plugin/）

    page = HealingPage(
        context.new_page(),
        settings,
        knowledge=knowledge,
        trace_active=_trace_active_provider(request.config, settings),  # trace 状态显式注入
    )
    # 与 healing_page 同款：被测系统用例的自愈记录必须进会话聚合
    # （dashboard / healing-records.json / 通知摘要），否则审计看板缺这类数据。
    _session_reporters.append(page.reporter)
    page.set_default_timeout(8_000)  # 失效定位器较快进入自愈（默认 30s 过长）
    return page


@pytest.fixture
def booking_healing_page(settings, knowledge, context, request):
    """票多星匿名自愈页面（未登录）——供「登录页改版注入 → 自愈重定位」用例使用。"""
    page = _open_booking_page(settings, knowledge, context, request)
    try:
        yield page
    finally:
        page.close()


@pytest.fixture
def booking_admin_page(settings, knowledge, context, request):
    """票多星管理端页面：HealingPage（自愈开）+ 管理员 UI 登录态。"""
    import os

    import pytest as _pytest

    from tests.e2e.pages.booking.admin_home_page import BookingAdminHomePage
    from tests.e2e.pages.booking.admin_login_page import BookingAdminLoginPage

    sut = settings.sut
    username = os.getenv(sut.admin_username_env, "")
    password = os.getenv(sut.admin_password_env, "")
    if not username or not password:
        _pytest.skip(f"票多星管理员凭证未配置（{sut.admin_username_env}/{sut.admin_password_env}）")

    page = _open_booking_page(settings, knowledge, context, request)
    try:
        try:
            login = BookingAdminLoginPage(page, sut.base_url).open_login()
            login.fill_username(username)
            login.fill_password(password)
            login.submit()
        except Exception as exc:  # noqa: BLE001 - 前端未启动/不可达：外部依赖缺失 → skip
            _pytest.skip(f"票多星前端不可用（{sut.name} 未启动？）：{type(exc).__name__}: {exc}")
        home = BookingAdminHomePage(page, sut.base_url)
        assert home.is_logged_in(), f"票多星管理端 UI 登录未成功（url={page.url}）"
        yield page
    finally:
        page.close()


@pytest.fixture
def booking_shop_page(settings, knowledge, context, request, booking_api):
    """票多星客户端商城页面：确保客户账号存在（API 注册/复用）+ 商城 UI 登录态。"""
    import os

    import pytest as _pytest

    from tests.e2e.pages.booking.shop_login_page import BookingShopLoginPage
    from tests.e2e.pages.booking.shop_page import BookingShopPage

    sut = settings.sut
    password = os.getenv(sut.customer_password_env, "")
    if not password:
        _pytest.skip(f"票多星客户密码未配置（{sut.customer_password_env}）")
    try:
        booking_api.ensure_customer(sut.customer_username, password)
    except Exception as exc:  # noqa: BLE001 - 造数接口异常属外部依赖问题 → skip
        _pytest.skip(f"票多星客户账号准备失败：{type(exc).__name__}: {exc}")

    page = _open_booking_page(settings, knowledge, context, request)
    try:
        try:
            login = BookingShopLoginPage(page, sut.base_url).open_login()
            login.fill_username(sut.customer_username)
            login.fill_password(password)
            login.submit()
        except Exception as exc:  # noqa: BLE001 - 前端未启动/不可达：外部依赖缺失 → skip
            _pytest.skip(
                f"票多星商城前端不可用（{sut.name} 未启动？）：{type(exc).__name__}: {exc}"
            )
        shop = BookingShopPage(page, sut.base_url)
        assert shop.is_logged_in(sut.customer_username), (
            f"票多星商城 UI 登录未成功（url={page.url}）"
        )
        yield page
    finally:
        page.close()


def is_xdist_worker(config) -> bool:
    """xdist worker 进程判定（仅 worker 有 workerinput；controller / 单进程均无）。"""
    return getattr(config, "workerinput", None) is not None


def _write_shard(directory, worker_id: str, records: list, stats: dict) -> None:
    """xdist worker 把自愈记录写为独立分片（controller 统一聚合，避免互相覆盖丢数据）。"""
    import json
    from dataclasses import asdict

    directory.mkdir(parents=True, exist_ok=True)
    payload = {"records": [asdict(r) for r in records], "stats": stats}
    (directory / f".healing-shard-{worker_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _read_shards(directory):
    """合并全部 worker 分片 → (records, stats)；无分片返回空（单进程行为不变）。"""
    import json
    from pathlib import Path as _Path

    from selfheal.reporting.hooks import HealingRecord

    records: list = []
    stats: dict[str, int] = {}
    if not _Path(directory).exists():
        return records, stats
    for shard in sorted(_Path(directory).glob(".healing-shard-*.json")):
        try:
            data = json.loads(shard.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 单个分片损坏不阻塞聚合
            continue
        records.extend(HealingRecord(**d) for d in data.get("records", []))
        for key, value in data.get("stats", {}).items():
            stats[key] = stats.get(key, 0) + value
    return records, stats


def _cleanup_shards(directory) -> None:
    """聚合完成后清理分片临时文件（best-effort）。"""
    from pathlib import Path as _Path

    for shard in _Path(directory).glob(".healing-shard-*.json"):
        with contextlib.suppress(Exception):
            shard.unlink()


def _finalize_healing_reports(config, records: list, stats: dict) -> None:
    """看板 / 通知摘要的统一出口（xdist 感知）。

    - worker 进程：仅写分片（记录不丢，dashboard 由 controller 统一生成）；
    - controller / 单进程：合并 worker 分片 + 本进程记录 → 写 dashboard + healing-records.json
      → 清理分片。无 xdist 时无分片，行为与既有单进程路径完全一致（零回归）。
    """
    from pathlib import Path

    reports_dir = Path("reports")
    if is_xdist_worker(config):
        if records:
            _write_shard(reports_dir, config.workerinput["workerid"], records, stats)
        return
    shard_records, shard_stats = _read_shards(reports_dir)
    all_records = list(records) + shard_records
    merged_stats = dict(stats)
    for key, value in shard_stats.items():
        merged_stats[key] = merged_stats.get(key, 0) + value
    if not all_records:
        return
    try:
        from selfheal.reporting.dashboard import write_dashboard

        cost = _merged_cost(merged_stats)
        write_dashboard(all_records, "reports/dashboard.html", cost=cost)
        _write_healing_records_json(all_records, cost)  # 通知摘要数据源（CI artifact）
    except Exception:  # noqa: BLE001 - 看板生成失败不影响测试结果
        pass
    finally:
        _cleanup_shards(reports_dir)


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001 - pytest 钩子签名固定
    """会话结束：聚合全部自愈记录写入 HTML 看板（xdist 分片聚合感知）。

    此前看板只能手工导出；本钩子让 CI / 本地跑完测试即产出 reports/dashboard.html。
    """
    # Allure 环境页（--alluredir 启用时写入；会话结束后写，不被 allure-pytest 清理）
    try:
        results_dir = session.config.getoption("allure_report_dir", None)
        if results_dir:
            # 把 CLI 实际生效的 trace 开关写进环境页（此前只写配置值，--trace-healing
            # 覆盖时报告显示 False 而附件里却有 trace，审计口径相反）
            cli_trace = session.config.getoption("trace_healing", None)
            write_environment(results_dir, load_settings(), trace_enabled=cli_trace)
    except Exception:  # noqa: BLE001 - 环境页失败不影响测试结果
        pass
    records = []
    stats: dict[str, int] = {}
    for reporter in _session_reporters:
        records.extend(reporter.records)
        for key, value in reporter.stats.items():
            stats[key] = stats.get(key, 0) + value
    _finalize_healing_reports(session.config, records, stats)


def _merged_cost(stats: dict) -> dict:
    """会话级成本口径：与 `HealingReporter.cost_summary()` **同一份实现**。

    此前这里直接 `estimate_cost(llm_calls, vlm_calls)`，与 reporter 的
    "按 attempts（真实请求，含重试）计费"口径分叉：重试产生的付费调用在会话报告里被漏计，
    而 `cost_summary()` 在 `src/` 下没有任何调用点。统一走同一个出口后，
    看板 / healing-records.json / 通知摘要的成本口径与单测里锁定的契约一致。
    """
    from selfheal.reporting.hooks import HealingReporter

    reporter = HealingReporter()
    reporter.stats.update(stats)
    return reporter.cost_summary()


def _write_healing_records_json(records: list, cost: dict) -> None:
    """把会话自愈记录 + 成本摘要落盘 JSON，供 scripts/notify.py 组装通知。

    best-effort：写出失败不影响测试结果；文件随 CI artifact 上传（healing-records）。
    """
    import json
    from dataclasses import asdict
    from pathlib import Path

    try:
        reports = Path("reports")
        reports.mkdir(parents=True, exist_ok=True)
        payload = {
            "records": [asdict(r) for r in records],
            "cost": cost,
        }
        (reports / "healing-records.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001 - 摘要落盘失败不影响测试结果
        pass
