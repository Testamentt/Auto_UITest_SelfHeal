# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""AutoAiSelfHeal 默认休眠式 pytest11 插件（阶段 5 P2-2）。

**顶层零重导入红线**：
- 顶层仅允许 Python 标准库与 `pytest`，严禁导入 `playwright`、`PIL`、`libcst`、`fastembed`、
  `openai`、`numpy`、`bs4`、`pydantic`、`yaml` 及任何 `selfheal.{config,engine,collect,agent,knowledge,llm,reporting}`；
- 激活判定只认显式 `--selfheal`（`is_plugin_active` 零文件 I/O、零 YAML 导入）；
- 默认休眠态下所有会话钩子 O(1) 返回，零目录/DB/报告副作用；外部工程即使误请求 `healing_page`
  也仅返回零重依赖轻量透传代理 `_PassthroughPage`（兼容 `.native` / `description` / `close()` / `reporter`
  等全部自愈 POM 写法，而非原样裸 `Page`）；
- 公开夹具收敛为 `selfheal_settings`（session）与 `healing_page`（function），不覆写
  `pytest-playwright` 的 `page` 夹具。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import warnings
from pathlib import Path
from typing import Any

import pytest

# 严格受控取证图文件名模式：仅清理本框架落盘的 12 位 hex 前缀取证图，绝不误删用户自定义文件
EVIDENCE_FILENAME_RE = re.compile(r"^ev-[0-9a-f]{12}-(before|after)\.(webp|png|jpg|gif)$")

# 兼容别名 → (旧参数名, 新推荐参数名)
_LEGACY_ALIAS_WARNINGS: tuple[tuple[str, str, str], ...] = (
    ("legacy_no_selfheal", "--no-selfheal", "--selfheal-disable"),
    ("legacy_trace_healing", "--trace-healing", "--selfheal-trace"),
    ("legacy_no_trace_healing", "--no-trace-healing", "--selfheal-no-trace"),
)


def _safe_getoption(config: Any, name: str, default: Any = None) -> Any:
    """兼容真实 pytest.Config 与单测最小 SimpleNamespace 替身的选项读取。"""
    getoption = getattr(config, "getoption", None)
    if not callable(getoption):
        return default
    try:
        return getoption(name, default)
    except TypeError:
        try:
            val = getoption(name)
            return default if val is None else val
        except Exception:  # noqa: BLE001
            return default
    except (ValueError, AttributeError):
        return default


def _option_already_registered(parser: Any, opt_name: str) -> bool:
    """探测 parser 是否已注册指定 CLI 选项（防 pytest11 与 conftest.py 重复注册冲突）。"""
    groups = list(getattr(parser, "_groups", ()))
    anon = getattr(parser, "_anonymous", None)
    if anon is not None:
        groups.append(anon)
    for grp in groups:
        for opt in getattr(grp, "options", ()):
            names_fn = getattr(opt, "names", None)
            if callable(names_fn) and opt_name in names_fn():
                return True
    return False


def register_cli_options(parser: Any) -> None:
    """幂等注册 `--selfheal*` 正式参数与旧版兼容别名（防 pytest11 / conftest 重复注册）。"""
    if getattr(parser, "_selfheal_cli_registered", False) or _option_already_registered(
        parser, "--selfheal"
    ):
        return
    group = parser.getgroup("selfheal", "AutoAiSelfHeal AI 自愈插件选项")
    group.addoption(
        "--selfheal",
        dest="selfheal_enable",
        action="store_true",
        default=False,
        help="显式启用 AutoAiSelfHeal 自愈插件（默认休眠零侵入）",
    )
    group.addoption(
        "--selfheal-disable",
        dest="selfheal_disable",
        action="store_true",
        default=False,
        help="强制关闭自愈并回退原生 Playwright 行为（最高优先级）",
    )
    group.addoption(
        "--selfheal-trace",
        dest="selfheal_trace",
        action="store_true",
        default=False,
        help="启用 Playwright trace 录制（优先于配置，供本地回放）",
    )
    group.addoption(
        "--selfheal-no-trace",
        dest="selfheal_no_trace",
        action="store_true",
        default=False,
        help="显式关闭 Playwright trace 录制",
    )
    group.addoption(
        "--selfheal-config",
        dest="selfheal_config",
        action="store",
        default=None,
        help="指定自愈配置文件路径（仅激活态生效，路径缺失或非法时直接报错）",
    )
    # 兼容别名（使用独立 dest 精确识别调用方是否显式传参，仅显式传参时输出 DeprecationWarning）
    group.addoption(
        "--no-selfheal",
        dest="legacy_no_selfheal",
        action="store_true",
        default=False,
        help="[已弃用，请改用 --selfheal-disable] 强制关闭自愈",
    )
    group.addoption(
        "--trace-healing",
        dest="legacy_trace_healing",
        action="store_true",
        default=False,
        help="[已弃用，请改用 --selfheal-trace] 录制 Playwright trace",
    )
    group.addoption(
        "--no-trace-healing",
        dest="legacy_no_trace_healing",
        action="store_true",
        default=False,
        help="[已弃用，请改用 --selfheal-no-trace] 关闭 Playwright trace",
    )
    with contextlib.suppress(Exception):
        parser._selfheal_cli_registered = True


def resolve_selfheal_cli(config: Any) -> tuple[bool | None, bool | None]:
    """合并正式参数与兼容别名，返回 `(selfheal_override, trace_override)`。

    优先级：disable > enable；no-trace > trace；均未传时返回 None（交配置决定）。
    """
    disable = bool(_safe_getoption(config, "selfheal_disable", False)) or bool(
        _safe_getoption(config, "legacy_no_selfheal", False)
    )
    enable = bool(_safe_getoption(config, "selfheal_enable", False))
    if disable:
        selfheal_override: bool | None = False
    elif enable:
        selfheal_override = True
    else:
        selfheal_override = None

    no_trace = bool(_safe_getoption(config, "selfheal_no_trace", False)) or bool(
        _safe_getoption(config, "legacy_no_trace_healing", False)
    )
    trace = bool(_safe_getoption(config, "selfheal_trace", False)) or bool(
        _safe_getoption(config, "legacy_trace_healing", False)
    )
    if no_trace:
        trace_override: bool | None = False
    elif trace:
        trace_override = True
    else:
        trace_override = None

    return selfheal_override, trace_override


def is_plugin_active(config: Any) -> bool:
    """判定 pytest11 插件是否处于显式激活态（仅认 `--selfheal` 且未禁用；零 I/O、零 YAML 导入）。"""
    selfheal_override, _ = resolve_selfheal_cli(config)
    return selfheal_override is True


def is_xdist_worker(config: Any) -> bool:
    """xdist worker 进程判定（仅 worker 持有 workerinput；controller 与单进程均无）。"""
    return getattr(config, "workerinput", None) is not None


def cleanup_evidence_files(evidence_dir: Path | str) -> int:
    """按严格正则 `^ev-[0-9a-f]{12}-(before|after)\\.(webp|png|jpg|gif)$` 清理历史取证图。

    绝不触碰非本框架生成的任意文件（含用户自定义 `ev-custom.webp` 或目录）。
    """
    directory = Path(evidence_dir)
    if not directory.exists() or not directory.is_dir():
        return 0
    removed = 0
    for entry in directory.iterdir():
        if entry.is_file() and EVIDENCE_FILENAME_RE.match(entry.name):
            with contextlib.suppress(Exception):
                entry.unlink()
                removed += 1
    return removed


def write_shard(directory: Path | str, worker_id: str, records: list, stats: dict) -> None:
    """xdist worker 将自愈记录原子写为独立分片（由 controller 统一汇总，避免并发覆写与半写文件）。"""
    from dataclasses import asdict

    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    payload = {"records": [asdict(r) for r in records], "stats": stats}
    content = json.dumps(payload, ensure_ascii=False)
    final_path = target_dir / f".healing-shard-{worker_id}.json"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".healing-shard-{worker_id}-",
        suffix=".tmp",
        dir=str(target_dir),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        os.replace(tmp_path, final_path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def read_shards(directory: Path | str) -> tuple[list, dict[str, int]]:
    """合并全部 worker 分片 → `(records, stats)`；损坏分片/非法记录单条跳过，不阻塞聚合。"""
    target_dir = Path(directory)
    records: list = []
    stats: dict[str, int] = {}
    if not target_dir.exists():
        return records, stats
    shard_files = sorted(target_dir.glob(".healing-shard-*.json"))
    if not shard_files:
        return records, stats
    from dataclasses import fields

    from selfheal.reporting.hooks import HealingRecord

    allowed_fields = {f.name for f in fields(HealingRecord)}
    for shard in shard_files:
        try:
            data = json.loads(shard.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 单个分片损坏不阻塞聚合
            continue
        if not isinstance(data, dict):
            continue
        raw_records = data.get("records", [])
        if isinstance(raw_records, list):
            for item in raw_records:
                if not isinstance(item, dict):
                    continue
                try:
                    filtered = {k: v for k, v in item.items() if k in allowed_fields}
                    records.append(HealingRecord(**filtered))
                except (TypeError, ValueError, AttributeError):
                    continue
        raw_stats = data.get("stats", {})
        if isinstance(raw_stats, dict):
            for key, value in raw_stats.items():
                try:
                    stats[key] = stats.get(key, 0) + int(value)
                except (TypeError, ValueError):
                    continue
    return records, stats


def cleanup_shards(directory: Path | str) -> None:
    """聚合完成后清理分片临时文件（best-effort）。"""
    target_dir = Path(directory)
    if not target_dir.exists():
        return
    for shard in target_dir.glob(".healing-shard-*.json"):
        with contextlib.suppress(Exception):
            shard.unlink()


def merged_cost(stats: dict) -> dict:
    """会话级成本口径：与 `HealingReporter.cost_summary()` 保持单一实现。"""
    from selfheal.reporting.hooks import HealingReporter

    reporter = HealingReporter()
    reporter.stats.update(stats)
    return reporter.cost_summary()


def write_healing_records_json(
    records: list, cost: dict, *, reports_dir: Path | str | None = None
) -> None:
    """把会话自愈记录与成本摘要落盘为 `healing-records.json`（best-effort）。"""
    from dataclasses import asdict

    try:
        reports = Path(reports_dir) if reports_dir is not None else Path("reports")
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


def finalize_healing_reports(
    config: Any,
    records: list,
    stats: dict,
    reports_dir: Path | str | None = None,
    *,
    base_dir: Path | str | None = None,
) -> None:
    """看板与记录 JSON 的统一写出出口（xdist 分片感知）。"""
    target_dir = Path(reports_dir) if reports_dir is not None else Path("reports")
    if is_xdist_worker(config):
        if records or any(v for v in (stats or {}).values()):
            write_shard(target_dir, config.workerinput["workerid"], records, stats)
        return
    try:
        shard_records, shard_stats = read_shards(target_dir)
        all_records = list(records) + shard_records
        merged_stats = dict(stats)
        for key, value in shard_stats.items():
            merged_stats[key] = merged_stats.get(key, 0) + value
        if not all_records:
            return
        from selfheal.reporting.dashboard import write_dashboard

        cost = merged_cost(merged_stats)
        resolved_base = (
            Path(base_dir).resolve()
            if base_dir is not None
            else Path(getattr(config, "rootpath", target_dir.resolve().parent)).resolve()
        )
        write_dashboard(
            all_records, target_dir / "dashboard.html", cost=cost, base_dir=resolved_base
        )
        write_healing_records_json(all_records, cost, reports_dir=target_dir)
    except Exception:  # noqa: BLE001 - 看板生成失败不影响测试结果
        pass
    finally:
        cleanup_shards(target_dir)


def _resolve_config_path(raw_path: str, rootpath: Path) -> Path:
    candidate = Path(raw_path).expanduser()
    return candidate if candidate.is_absolute() else (rootpath / candidate).resolve()


def _resolve_settings_paths(settings: Any, base_root: Path) -> Any:
    """将相对路径配置项按调用方工程根 `base_root` 归一为绝对路径（复用 config 统一护栏）。"""
    from selfheal.config import resolve_settings_paths

    resolve_settings_paths(settings, base_root=base_root)
    return settings


def _load_plugin_settings(config: Any) -> Any:
    """惰性加载插件配置（仅在显式激活或显式请求 `selfheal_settings` 夹具时调用）。"""
    rootpath = Path(getattr(config, "rootpath", Path.cwd())).resolve()
    # 须早于首次 `import selfheal.config` 加载外部工程根 .env（override=False 不覆盖宿主机环境变量），
    # 防止框架仓自身 .env 抢占外部工程环境变量；缺 python-dotenv 时优雅跳过。
    env_file = rootpath / ".env"
    if env_file.is_file():
        with contextlib.suppress(ImportError):
            from dotenv import load_dotenv

            load_dotenv(env_file, override=False)

    import yaml

    from selfheal.config import Settings, parse_env_bool

    selfheal_override, trace_override = resolve_selfheal_cli(config)
    explicit_cfg = _safe_getoption(config, "selfheal_config", None)

    if explicit_cfg:
        cfg_path = _resolve_config_path(str(explicit_cfg), rootpath)
        if not cfg_path.exists():
            raise pytest.UsageError(f"--selfheal-config 指定的配置文件不存在: {cfg_path}")
        try:
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            settings = Settings.model_validate(raw)
        except Exception as exc:  # noqa: BLE001 - 显式配置加载失败绝不静默回退
            raise pytest.UsageError(
                f"--selfheal-config 配置文件加载或校验失败 ({cfg_path}): {exc}"
            ) from exc
    else:
        local_cfg = rootpath / "config" / "settings.yaml"
        if local_cfg.exists():
            try:
                raw = yaml.safe_load(local_cfg.read_text(encoding="utf-8")) or {}
                settings = Settings.model_validate(raw)
            except Exception as exc:  # noqa: BLE001 - 宿主工程同名配置冲突转为明确 UsageError
                raise pytest.UsageError(
                    f"自动探测到的默认配置文件 {local_cfg} 无法按 AutoAiSelfHeal Schema 解析"
                    f"（若这是宿主工程自有业务配置，请通过 --selfheal-config 显式指定自愈配置文件）: {exc}"
                ) from exc
        else:
            settings = Settings()

    _resolve_settings_paths(settings, rootpath)
    if selfheal_override is not None:
        settings.healing.enabled = selfheal_override
    elif not is_plugin_active(config):
        settings.healing.enabled = False
    if trace_override is not None:
        settings.browser.trace = trace_override
    if parse_env_bool("SELFHEAL_PROBE_DISABLED", default=False):
        probe = getattr(settings.healing, "probe", None)
        if probe is not None:
            probe.enabled = False
    return settings


# ---------------------------------------------------------------------------
# pytest11 生命周期钩子（默认休眠 O(1) 返回、零重导入、零副作用）
# ---------------------------------------------------------------------------


def pytest_addoption(parser: Any) -> None:
    register_cli_options(parser)


def configure_selfheal_plugin(config: Any) -> None:
    """幂等初始化插件 CLI 状态与旧别名告警（防 pytest11 与 conftest 重复触发）。"""
    if getattr(config, "_selfheal_configured", False):
        return
    config._selfheal_configured = True
    issue_warning = getattr(config, "issue_config_time_warning", None)
    for dest, old_flag, new_flag in _LEGACY_ALIAS_WARNINGS:
        if _safe_getoption(config, dest, False):
            msg = f"{old_flag} 已弃用，请改用 {new_flag}（旧参数仅作兼容别名保留）"
            if callable(issue_warning):
                issue_warning(DeprecationWarning(msg), stacklevel=2)
            else:
                warnings.warn(msg, DeprecationWarning, stacklevel=2)
    selfheal_override, trace_override = resolve_selfheal_cli(config)
    option_ns = getattr(config, "option", None)
    if option_ns is not None:
        # 与既有 tests/conftest.py 及单测 getoption("selfheal") / getoption("trace_healing") 对齐
        option_ns.selfheal = selfheal_override
        option_ns.trace_healing = trace_override
    config._selfheal_reporters = []
    config._selfheal_reports_finalized = False

    # 激活态下显式传了 --selfheal-config：立即校验文件存在性，拒绝静默降级
    if is_plugin_active(config):
        explicit_cfg = _safe_getoption(config, "selfheal_config", None)
        if explicit_cfg:
            rootpath = Path(getattr(config, "rootpath", Path.cwd())).resolve()
            cfg_path = _resolve_config_path(str(explicit_cfg), rootpath)
            if not cfg_path.exists():
                raise pytest.UsageError(f"--selfheal-config 指定的配置文件不存在: {cfg_path}")


def pytest_configure(config: Any) -> None:
    configure_selfheal_plugin(config)


def pytest_sessionstart(session: Any) -> None:
    config = session.config
    if not is_plugin_active(config):
        return
    if is_xdist_worker(config) or _safe_getoption(config, "collectonly", False):
        return
    rootpath = Path(getattr(config, "rootpath", Path.cwd())).resolve()
    cleanup_shards(rootpath / "reports")
    settings = _load_plugin_settings(config)
    cleanup_evidence_files(settings.browser.evidence_dir)


def pytest_sessionfinish(session: Any, exitstatus: int) -> None:  # noqa: ARG001
    config = session.config
    if not is_plugin_active(config):
        return
    if getattr(config, "_selfheal_reports_finalized", False):
        return
    reports_dir = Path(getattr(config, "rootpath", Path.cwd())).resolve() / "reports"
    reporters = list(getattr(config, "_selfheal_reporters", ()))
    records: list = []
    stats: dict[str, int] = {}
    for reporter in reporters:
        records.extend(reporter.records)
        for key, value in reporter.stats.items():
            stats[key] = stats.get(key, 0) + value
    has_shards = reports_dir.exists() and any(reports_dir.glob(".healing-shard-*.json"))
    if not records and not any(stats.values()) and not is_xdist_worker(config) and not has_shards:
        return
    rootpath = Path(getattr(config, "rootpath", Path.cwd())).resolve()
    finalize_healing_reports(config, records, stats, reports_dir=reports_dir, base_dir=rootpath)
    config._selfheal_reports_finalized = True


# ---------------------------------------------------------------------------
# pytest11 夹具（公开 API 仅收敛为 selfheal_settings 与 healing_page）
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def selfheal_settings(request: pytest.FixtureRequest) -> Any:
    """公开会话级配置夹具（惰性加载；休眠态返回 `healing.enabled=False`）。"""
    return _load_plugin_settings(request.config)


@pytest.fixture(scope="session")
def _selfheal_knowledge(request: pytest.FixtureRequest, selfheal_settings: Any) -> Any:
    """内部会话级知识库夹具（休眠态返回 None，绝不建 DB 文件）。"""
    if not is_plugin_active(request.config):
        yield None
        return
    from selfheal.knowledge.factory import build_knowledge_store

    store = build_knowledge_store(selfheal_settings)
    try:
        yield store
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()


@pytest.fixture(scope="session")
def _selfheal_browser_manager(selfheal_settings: Any) -> Any:
    """内部自包含浏览器管理器（绝不覆写 pytest-playwright 的 page 夹具）。"""
    from selfheal.engine.browser import BrowserManager

    with BrowserManager(selfheal_settings) as manager:
        yield manager


def _build_trace_filename(node_name: str, nodeid: str) -> str:
    """基于用例名与完整 nodeid 的 8 位 SHA-1 哈希生成 trace 文件名，防同名用例与 xdist 碰撞。"""
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", node_name)
    digest = hashlib.sha1(nodeid.encode("utf-8")).hexdigest()[:8]
    return f"trace-{safe}-{digest}.zip"


@pytest.fixture
def _selfheal_context(
    _selfheal_browser_manager: Any,
    selfheal_settings: Any,
    request: pytest.FixtureRequest,
) -> Any:
    """内部函数级上下文夹具（激活态且开启 trace 时自动录制并落盘）。"""
    active = is_plugin_active(request.config)
    trace_enabled = bool(active and selfheal_settings.browser.trace)
    ctx = _selfheal_browser_manager.new_context()
    trace_started = False
    try:
        if trace_enabled:
            from selfheal.collect.collector import TRACE_RECORDING_KWARGS

            ctx.tracing.start(**TRACE_RECORDING_KWARGS)
            trace_started = True
        yield ctx
    finally:
        if trace_started:
            with contextlib.suppress(Exception):
                trace_dir = Path(selfheal_settings.browser.trace_dir)
                trace_dir.mkdir(parents=True, exist_ok=True)
                trace_path = trace_dir / _build_trace_filename(
                    request.node.name, request.node.nodeid
                )
                ctx.tracing.stop(path=str(trace_path))
        ctx.close()


# ---------------------------------------------------------------------------
# 休眠态零重依赖透传代理（纯 Python，不导入 playwright 或任何 selfheal 重模块）
# 守住 Stage 5 B7（顶层零重导入）与 D5（POM 在休眠 / 激活 / 禁用下写法完全一致）。
# ---------------------------------------------------------------------------

_PASSTHROUGH_CHAIN_PROPS = frozenset({"first", "last"})
_PASSTHROUGH_CHAIN_METHODS = frozenset(
    {
        "nth",
        "locator",
        "filter",
        "and_",
        "or_",
        "get_by_role",
        "get_by_text",
        "get_by_label",
        "get_by_placeholder",
        "get_by_alt_text",
        "get_by_title",
        "get_by_test_id",
    }
)


def _unwrap_has_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    if "has" not in kwargs and "has_not" not in kwargs:
        return kwargs
    cleaned = dict(kwargs)
    for key in ("has", "has_not"):
        if key in cleaned and cleaned[key] is not None:
            cleaned[key] = getattr(cleaned[key], "native", cleaned[key])
    return cleaned


def _prepare_role_kwargs(
    description: Any, aria_description: Any, kwargs: dict[str, Any]
) -> dict[str, Any]:
    """透传 get_by_role 参数：aria_description 或 re.Pattern 按 Playwright 原生 description 透传。"""
    pw_kwargs = dict(kwargs)
    if aria_description is not None:
        pw_kwargs["description"] = aria_description
    elif isinstance(description, re.Pattern):
        pw_kwargs["description"] = description
    return pw_kwargs


class _NoOpReporter:
    """休眠态只读空 reporter（纯标准库，零 reporting 层依赖）。"""

    __slots__ = ("_records", "_stats")

    def __init__(self) -> None:
        self._records: list[Any] = []
        self._stats: dict[str, int] = {}

    @property
    def records(self) -> list[Any]:
        return self._records

    @property
    def stats(self) -> dict[str, int]:
        return self._stats


class _PassthroughLocator:
    """休眠态轻量 Locator 代理：吞掉 description/fallback、提供 .native、透传全部原生动作。"""

    __slots__ = ("_raw",)

    def __init__(self, raw: Any) -> None:
        object.__setattr__(self, "_raw", raw)

    @property
    def native(self) -> Any:
        return object.__getattribute__(self, "_raw")

    def _wrap_call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        kwargs.pop("description", None)
        kwargs.pop("fallback", None)
        cleaned = _unwrap_has_kwargs(kwargs)
        res = getattr(object.__getattribute__(self, "_raw"), method)(*args, **cleaned)
        return _PassthroughLocator(res) if res is not None else res

    def locator(
        self,
        selector_or_locator: Any,
        *,
        description: Any = None,
        fallback: Any = None,
        **kwargs: Any,
    ) -> _PassthroughLocator:
        raw_target = getattr(selector_or_locator, "native", selector_or_locator)
        return self._wrap_call("locator", raw_target, **kwargs)

    def filter(
        self, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("filter", **kwargs)

    def and_(
        self, other: Any, *, description: Any = None, fallback: Any = None
    ) -> _PassthroughLocator:
        raw_other = getattr(other, "native", other)
        return self._wrap_call("and_", raw_other)

    def or_(
        self, other: Any, *, description: Any = None, fallback: Any = None
    ) -> _PassthroughLocator:
        raw_other = getattr(other, "native", other)
        return self._wrap_call("or_", raw_other)

    def get_by_role(
        self,
        role: Any,
        *,
        description: Any = None,
        aria_description: Any = None,
        fallback: Any = None,
        **kwargs: Any,
    ) -> _PassthroughLocator:
        pw_kwargs = _prepare_role_kwargs(description, aria_description, kwargs)
        cleaned = _unwrap_has_kwargs(pw_kwargs)
        res = object.__getattribute__(self, "_raw").get_by_role(role, **cleaned)
        return _PassthroughLocator(res) if res is not None else res

    def get_by_label(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_label", text, **kwargs)

    def get_by_placeholder(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_placeholder", text, **kwargs)

    def get_by_text(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_text", text, **kwargs)

    def get_by_alt_text(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_alt_text", text, **kwargs)

    def get_by_title(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_title", text, **kwargs)

    def get_by_test_id(
        self, test_id: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_test_id", test_id, **kwargs)

    def wait_until_stable(
        self, timeout_ms: int = 10000, stable_ms: int = 300, poll_ms: int = 100
    ) -> None:
        """休眠态智能等待（方法体内惰性导入，守住顶层零重导入红线）。"""
        from selfheal.engine.smart_wait import wait_until_stable

        wait_until_stable(object.__getattribute__(self, "_raw"), timeout_ms, stable_ms, poll_ms)

    def __getattr__(self, name: str) -> Any:
        try:
            raw = object.__getattribute__(self, "_raw")
        except AttributeError:
            raise AttributeError(name) from None
        if name in _PASSTHROUGH_CHAIN_PROPS:
            return _PassthroughLocator(getattr(raw, name))
        if name in _PASSTHROUGH_CHAIN_METHODS:
            return lambda *a, **kw: self._wrap_call(name, *a, **kw)
        return getattr(raw, name)


class _PassthroughFrameLocator:
    """休眠态轻量 FrameLocator 代理：支持嵌套 frame_locator、first/last/nth 与帧内 .native / description 透传。"""

    __slots__ = ("_raw",)

    def __init__(self, raw: Any) -> None:
        object.__setattr__(self, "_raw", raw)

    @property
    def native(self) -> Any:
        return object.__getattribute__(self, "_raw")

    @property
    def first(self) -> _PassthroughFrameLocator:
        return _PassthroughFrameLocator(object.__getattribute__(self, "_raw").first)

    @property
    def last(self) -> _PassthroughFrameLocator:
        return _PassthroughFrameLocator(object.__getattribute__(self, "_raw").last)

    def nth(self, index: int) -> _PassthroughFrameLocator:
        return _PassthroughFrameLocator(object.__getattribute__(self, "_raw").nth(int(index)))

    def frame_locator(self, selector: str) -> _PassthroughFrameLocator:
        return _PassthroughFrameLocator(
            object.__getattribute__(self, "_raw").frame_locator(selector)
        )

    def _wrap_call(self, method: str, *args: Any, **kwargs: Any) -> _PassthroughLocator:
        kwargs.pop("description", None)
        kwargs.pop("fallback", None)
        cleaned = _unwrap_has_kwargs(kwargs)
        return _PassthroughLocator(
            getattr(object.__getattribute__(self, "_raw"), method)(*args, **cleaned)
        )

    def locator(
        self,
        selector_or_locator: Any,
        *,
        description: Any = None,
        fallback: Any = None,
        **kwargs: Any,
    ) -> _PassthroughLocator:
        raw_target = getattr(selector_or_locator, "native", selector_or_locator)
        return self._wrap_call("locator", raw_target, **kwargs)

    def get_by_role(
        self,
        role: Any,
        *,
        description: Any = None,
        aria_description: Any = None,
        fallback: Any = None,
        **kwargs: Any,
    ) -> _PassthroughLocator:
        pw_kwargs = _prepare_role_kwargs(description, aria_description, kwargs)
        cleaned = _unwrap_has_kwargs(pw_kwargs)
        return _PassthroughLocator(
            object.__getattribute__(self, "_raw").get_by_role(role, **cleaned)
        )

    def get_by_label(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_label", text, **kwargs)

    def get_by_placeholder(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_placeholder", text, **kwargs)

    def get_by_text(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_text", text, **kwargs)

    def get_by_alt_text(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_alt_text", text, **kwargs)

    def get_by_title(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_title", text, **kwargs)

    def get_by_test_id(
        self, test_id: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_test_id", test_id, **kwargs)

    def __getattr__(self, name: str) -> Any:
        try:
            raw = object.__getattribute__(self, "_raw")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(raw, name)


class _PassthroughPage:
    """休眠态轻量 Page 代理：零重模块导入、零 DB/报告副作用，兼容全部自愈 POM 写法。"""

    supports_healing_kwargs = True
    healing_enabled = False

    def __init__(self, raw: Any) -> None:
        object.__setattr__(self, "_raw", raw)
        object.__setattr__(self, "_reporter", _NoOpReporter())

    @property
    def native(self) -> Any:
        return object.__getattribute__(self, "_raw")

    @property
    def reporter(self) -> _NoOpReporter:
        return object.__getattribute__(self, "_reporter")

    def close(self) -> None:
        """休眠态释放自愈代理资源（no-op；绝不通过 __getattr__ 透传去关闭底层 Playwright Page）。"""
        return None

    def frame_locator(self, selector: str) -> _PassthroughFrameLocator:
        return _PassthroughFrameLocator(
            object.__getattribute__(self, "_raw").frame_locator(selector)
        )

    def _wrap_call(self, method: str, *args: Any, **kwargs: Any) -> _PassthroughLocator:
        kwargs.pop("description", None)
        kwargs.pop("fallback", None)
        cleaned = _unwrap_has_kwargs(kwargs)
        return _PassthroughLocator(
            getattr(object.__getattribute__(self, "_raw"), method)(*args, **cleaned)
        )

    def locator(
        self,
        selector_or_locator: Any,
        *,
        description: Any = None,
        fallback: Any = None,
        **kwargs: Any,
    ) -> _PassthroughLocator:
        raw_target = getattr(selector_or_locator, "native", selector_or_locator)
        return self._wrap_call("locator", raw_target, **kwargs)

    def get_by_role(
        self,
        role: Any,
        *,
        description: Any = None,
        aria_description: Any = None,
        fallback: Any = None,
        **kwargs: Any,
    ) -> _PassthroughLocator:
        pw_kwargs = _prepare_role_kwargs(description, aria_description, kwargs)
        cleaned = _unwrap_has_kwargs(pw_kwargs)
        return _PassthroughLocator(
            object.__getattribute__(self, "_raw").get_by_role(role, **cleaned)
        )

    def get_by_label(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_label", text, **kwargs)

    def get_by_placeholder(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_placeholder", text, **kwargs)

    def get_by_text(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_text", text, **kwargs)

    def get_by_alt_text(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_alt_text", text, **kwargs)

    def get_by_title(
        self, text: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_title", text, **kwargs)

    def get_by_test_id(
        self, test_id: Any, *, description: Any = None, fallback: Any = None, **kwargs: Any
    ) -> _PassthroughLocator:
        return self._wrap_call("get_by_test_id", test_id, **kwargs)

    def __getattr__(self, name: str) -> Any:
        try:
            raw = object.__getattribute__(self, "_raw")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(raw, name)


@pytest.fixture
def healing_page(
    selfheal_settings: Any,
    _selfheal_knowledge: Any,
    _selfheal_context: Any,
    request: pytest.FixtureRequest,
) -> Any:
    """公开函数级自愈页面夹具（默认休眠态返回零重依赖透传代理，零 DB/报告副作用且兼容 .native / description）。"""
    raw_page = _selfheal_context.new_page()
    if not is_plugin_active(request.config):
        yield _PassthroughPage(raw_page)
        return
    from selfheal.plugin.healing_page import HealingPage

    trace_flag = bool(selfheal_settings.browser.trace)
    hp = HealingPage(
        raw_page,
        selfheal_settings,
        knowledge=_selfheal_knowledge,
        enabled_override=True,
        trace_active=lambda: trace_flag,
        test_nodeid=request.node.nodeid,
    )
    reporters = getattr(request.config, "_selfheal_reporters", None)
    if isinstance(reporters, list):
        reporters.append(hp.reporter)
    try:
        yield hp
    finally:
        hp.close()
