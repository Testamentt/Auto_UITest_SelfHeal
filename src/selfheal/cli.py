# 本项目统一使用 UTF-8（无 BOM）编码。
"""AutoAiSelfHeal 统一命令行入口（`selfheal`）。

设计约束：
- 顶层仅导入 Python 标准库，子命令内部按需惰性导入 `selfheal.*`，保证 `--help` / `--version` 毫秒级启动；
- 100% 包内自洽，严禁引用仓库根目录的 `scripts/`（打包 wheel 中不含 `scripts/`）；
- `doctor` 仅报告密钥环境变量的「已配置 / 未配置」状态与变量名，严禁打印密钥值或前缀；
- 知识库运维与代码补丁的破坏性写操作默认 dry-run，显式传入 `--apply` 才写盘。
"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import math
import os
import platform
import re
import sqlite3
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_MAX_ROUNDS = 2
_UNCOLLECTED = "未采集（数据模型未包含）"
_BACKTICK_RUN_RE = re.compile(r"`+")
_DEFAULT_RERUN_CMD = 'pytest -m "e2e and not booking and not live and not ab"'

# (import 模块名, 分发包名列表, 分组)
_DEPENDENCY_SPECS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("playwright", ("playwright",), "core"),
    ("pydantic", ("pydantic",), "core"),
    ("yaml", ("PyYAML",), "core"),
    ("numpy", ("numpy",), "core"),
    ("bs4", ("beautifulsoup4",), "core"),
    ("PIL", ("pillow", "Pillow"), "core"),
    ("openai", ("openai",), "optional"),
    ("fastembed", ("fastembed",), "optional"),
    ("libcst", ("libcst",), "optional"),
    ("pytest", ("pytest",), "optional"),
    ("allure", ("allure-pytest", "allure-python-commons"), "optional"),
)


def _configure_utf8_streams() -> None:
    """兼容 Windows 终端，尽量将 stdout/stderr 配置为 UTF-8 容错模式。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            with suppress(OSError, ValueError):
                stream.reconfigure(encoding="utf-8", errors="replace")


def _get_version() -> str:
    """读取包版本号（`selfheal/__init__.py` 保持零重导入）。"""
    from selfheal import __version__

    return __version__


def _atomic_write_text(path: Path, content: str) -> None:
    """自动建父目录并经同目录临时文件 + os.replace 原子写入 UTF-8（无 BOM）文本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise


def _connect_readonly(db_path: str | Path, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection:
    """纯只读打开 SQLite 数据库（绝不建库、绝不写盘）。"""
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=max(5.0, busy_timeout_ms / 1000.0))
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    return conn


def _connect_write(db_path: str | Path, *, busy_timeout_ms: int = 30000) -> sqlite3.Connection:
    """显式事务模式打开 SQLite 数据库（WAL + busy_timeout）。"""
    conn = sqlite3.connect(
        str(db_path),
        timeout=max(5.0, busy_timeout_ms / 1000.0),
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def _write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    """显式 BEGIN IMMEDIATE 写事务守卫；异常严格 ROLLBACK。"""
    started = False
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        started = True
    try:
        yield
    except BaseException:
        if started and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if started and conn.in_transaction:
            conn.execute("COMMIT")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _resolve_default_db_path() -> tuple[str | None, str | None]:
    """按配置推导默认知识库路径；配置校验异常时返回友好错误。"""
    try:
        from selfheal.config import load_settings

        return load_settings().knowledge.path, None
    except Exception as exc:  # noqa: BLE001 - CLI 入口统一友好展示配置异常
        return None, f"加载默认配置失败，无法确定知识库路径：{exc}"


# ---------------------------------------------------------------------------
# doctor：环境与配置体检
# ---------------------------------------------------------------------------


def _probe_dependency(module_name: str, dist_names: tuple[str, ...], group: str) -> dict[str, Any]:
    """无副作用探测依赖是否可导入及其分发版本（不真正 import 重型库）。"""
    try:
        spec = importlib.util.find_spec(module_name)
        installed = spec is not None
    except (ImportError, ValueError):
        installed = False

    version: str | None = None
    if installed:
        for dist in dist_names:
            try:
                version = importlib.metadata.version(dist)
                break
            except importlib.metadata.PackageNotFoundError:
                continue

    return {
        "module": module_name,
        "package": dist_names[0],
        "group": group,
        "installed": installed,
        "version": version,
    }


def _format_config_error(exc: Exception) -> str:
    """将 pydantic / YAML / IO 校验异常压成易读单段描述，不向终端吐栈。"""
    errors_fn = getattr(exc, "errors", None)
    if callable(errors_fn):
        try:
            items = errors_fn()
            if isinstance(items, list) and items:
                parts: list[str] = []
                for item in items[:5]:
                    loc = ".".join(str(x) for x in item.get("loc", ())) or "<root>"
                    msg = str(item.get("msg", ""))
                    parts.append(f"{loc}: {msg}")
                suffix = f"（共 {len(items)} 处错误）" if len(items) > 5 else ""
                return "; ".join(parts) + suffix
        except Exception:  # noqa: BLE001
            pass
    return f"{type(exc).__name__}: {exc}"


def _probe_config(config_path: str | None) -> tuple[Any | None, dict[str, Any]]:
    """探测并校验配置文件；绝不吐栈。"""
    try:
        from selfheal.config import DEFAULT_CONFIG_PATH, load_settings
    except Exception as exc:  # noqa: BLE001 - 如缺 pydantic / pyyaml
        return None, {
            "path": config_path,
            "exists": False,
            "valid": False,
            "using_defaults": False,
            "error": f"配置模块不可用（请检查 pydantic / pyyaml 依赖）：{exc}",
        }

    if config_path is not None:
        target = Path(config_path)
        if not target.is_file():
            return None, {
                "path": str(target),
                "exists": False,
                "valid": False,
                "using_defaults": False,
                "error": f"指定的配置文件不存在：{target}",
            }
        try:
            settings = load_settings(target)
        except Exception as exc:  # noqa: BLE001
            return None, {
                "path": str(target),
                "exists": True,
                "valid": False,
                "using_defaults": False,
                "error": _format_config_error(exc),
            }
        return settings, {
            "path": str(target),
            "exists": True,
            "valid": True,
            "using_defaults": False,
            "error": None,
        }

    cwd_candidate = Path.cwd() / "config" / "settings.yaml"
    candidate: Path | None = None
    if cwd_candidate.is_file():
        candidate = cwd_candidate
    elif DEFAULT_CONFIG_PATH.is_file():
        candidate = DEFAULT_CONFIG_PATH

    if candidate is not None:
        try:
            settings = load_settings(candidate)
        except Exception as exc:  # noqa: BLE001
            return None, {
                "path": str(candidate),
                "exists": True,
                "valid": False,
                "using_defaults": False,
                "error": _format_config_error(exc),
            }
        return settings, {
            "path": str(candidate),
            "exists": True,
            "valid": True,
            "using_defaults": False,
            "error": None,
        }

    try:
        settings = load_settings(DEFAULT_CONFIG_PATH)
    except Exception as exc:  # noqa: BLE001
        return None, {
            "path": str(DEFAULT_CONFIG_PATH),
            "exists": False,
            "valid": False,
            "using_defaults": True,
            "error": _format_config_error(exc),
        }
    return settings, {
        "path": str(DEFAULT_CONFIG_PATH),
        "exists": False,
        "valid": True,
        "using_defaults": True,
        "error": None,
    }


def _probe_knowledge_readonly(db_path: str | None) -> dict[str, Any]:
    """纯只读探测知识库文件存在性与记录条数，绝不主动建库或写盘。"""
    if not db_path:
        return {
            "path": None,
            "exists": False,
            "ok": True,
            "repairs_count": 0,
            "verified_count": 0,
            "popups_count": 0,
            "error": None,
        }
    path = Path(db_path)
    if not path.is_file():
        return {
            "path": str(path),
            "exists": False,
            "ok": True,
            "repairs_count": 0,
            "verified_count": 0,
            "popups_count": 0,
            "error": None,
        }
    try:
        conn = _connect_readonly(path)
    except sqlite3.Error as exc:
        return {
            "path": str(path),
            "exists": True,
            "ok": False,
            "repairs_count": 0,
            "verified_count": 0,
            "popups_count": 0,
            "error": f"只读打开知识库失败：{exc}",
        }
    try:
        repairs_count = 0
        verified_count = 0
        popups_count = 0
        if _table_exists(conn, "repairs"):
            repairs_count = int(conn.execute("SELECT COUNT(*) FROM repairs").fetchone()[0])
            if "is_verified" in _table_columns(conn, "repairs"):
                verified_count = int(
                    conn.execute("SELECT COUNT(*) FROM repairs WHERE is_verified = 1").fetchone()[0]
                )
        if _table_exists(conn, "popups"):
            popups_count = int(conn.execute("SELECT COUNT(*) FROM popups").fetchone()[0])
        return {
            "path": str(path),
            "exists": True,
            "ok": True,
            "repairs_count": repairs_count,
            "verified_count": verified_count,
            "popups_count": popups_count,
            "error": None,
        }
    except sqlite3.Error as exc:
        return {
            "path": str(path),
            "exists": True,
            "ok": False,
            "repairs_count": 0,
            "verified_count": 0,
            "popups_count": 0,
            "error": f"读取知识库统计失败：{exc}",
        }
    finally:
        conn.close()


def _probe_api_key_status(settings: Any | None) -> dict[str, dict[str, Any] | None]:
    """仅检测环境变量是否非空（绝不读取/存储/回显任何密钥值或前缀）。"""
    if settings is None:
        return {"llm": None, "vision": None}

    def _check(section: Any) -> dict[str, Any]:
        env_var = str(section.api_key_env)
        configured = bool(os.environ.get(env_var, "").strip())
        return {
            "env_var": env_var,
            "configured": configured,
            "status": "已配置" if configured else "未配置",
            "enabled": bool(section.enabled),
            "model": str(section.model),
        }

    return {
        "llm": _check(settings.llm),
        "vision": _check(settings.vision),
    }


def collect_doctor_report(config_path: str | None = None) -> dict[str, Any]:
    """执行环境体检并返回结构化字典（不写盘、不泄露任何密钥）。"""
    deps = [_probe_dependency(mod, dists, grp) for mod, dists, grp in _DEPENDENCY_SPECS]
    settings, config_info = _probe_config(config_path)
    db_path = settings.knowledge.path if settings is not None else None
    kb_info = _probe_knowledge_readonly(db_path)
    api_keys = _probe_api_key_status(settings)
    ok = bool(config_info["valid"] and kb_info["ok"])
    return {
        "ok": ok,
        "version": _get_version(),
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "platform": platform.platform(),
        },
        "dependencies": deps,
        "config": config_info,
        "knowledge": kb_info,
        "api_keys": api_keys,
    }


def render_doctor_report(report: dict[str, Any]) -> str:
    """将体检结果格式化为人类可读的终端摘要（严格不打印任何密钥内容）。"""
    py = report["python"]
    lines = [
        f"AutoAiSelfHeal 环境体检（v{report['version']}）",
        "=" * 56,
        f"Python 版本 ：{py['version']}（{py['implementation']}）",
        f"运行平台    ：{py['platform']}",
        "",
        "[依赖探测]",
    ]
    for group_key, title in (("core", "核心依赖"), ("optional", "可选依赖")):
        lines.append(f"  {title}：")
        for dep in report["dependencies"]:
            if dep["group"] != group_key:
                continue
            mark = "OK" if dep["installed"] else "MISS"
            ver = f" ({dep['version']})" if dep["version"] else ""
            lines.append(f"    [{mark:<4}] {dep['module']:<12} {dep['package']}{ver}")

    cfg = report["config"]
    lines.append("")
    lines.append("[配置文件]")
    if cfg["valid"]:
        if cfg["exists"]:
            lines.append(f"  状态：通过校验（{cfg['path']}）")
        else:
            lines.append(f"  状态：未找到配置文件，已使用默认配置（默认路径：{cfg['path']}）")
    else:
        lines.append(f"  状态：校验失败（{cfg['path']}）")
        lines.append(f"  原因：{cfg['error']}")

    kb = report["knowledge"]
    lines.append("")
    lines.append("[知识库（只读探测）]")
    if kb["path"] is None:
        lines.append("  状态：跳过（配置未通过校验）")
    elif not kb["exists"]:
        lines.append(f"  状态：尚未创建（{kb['path']}）")
    elif kb["ok"]:
        lines.append(
            f"  状态：就绪（{kb['path']}）"
            f" · 修复案例 {kb['repairs_count']} 条（已人审 {kb['verified_count']} 条）"
            f" · 弹窗特征 {kb['popups_count']} 条"
        )
    else:
        lines.append(f"  状态：异常（{kb['path']}）")
        lines.append(f"  原因：{kb['error']}")

    keys = report["api_keys"]
    lines.append("")
    lines.append("[模型密钥环境变量]")
    for kind, label in (("llm", "LLM"), ("vision", "VLM")):
        entry = keys.get(kind)
        if entry is None:
            lines.append(f"  {label:<4}：跳过（配置未通过校验）")
            continue
        switch = "启用" if entry["enabled"] else "关闭"
        lines.append(
            f"  {label:<4}：{entry['env_var']} = {entry['status']}（开关：{switch}，模型：{entry['model']}）"
        )

    lines.append("")
    lines.append(f"体检结论：{'通过' if report['ok'] else '发现异常，请按上述提示排查'}")
    return "\n".join(lines)


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = collect_doctor_report(args.config)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_doctor_report(report))
    return 0 if report["ok"] else 1


# ---------------------------------------------------------------------------
# brief：纯包内人审 Markdown 简报生成器
# ---------------------------------------------------------------------------


def _safe_int(value: Any, default: int = 0) -> int:
    """安全解析整数（bool / NaN / Inf / 非法类型均回落 default）。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return int(parsed) if math.isfinite(parsed) else default


def _safe_float(value: Any, default: float = 0.0) -> float:
    """安全解析浮点数（bool / NaN / Inf / 非法类型均回落 default）。"""
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _escape_md_cell(text: Any) -> str:
    """转义 Markdown 表格单元格中的换行与竖线，防破坏表格结构。"""
    raw = "" if text is None else str(text)
    return raw.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def _md_code(text: Any) -> str:
    """将单元格代码片段安全包装为 Markdown 行内代码（兼容含反引号与竖线/换行）。"""
    escaped = _escape_md_cell(text)
    runs = _BACKTICK_RUN_RE.findall(escaped)
    if not runs:
        return f"`{escaped}`"
    delim = "`" * (max(len(r) for r in runs) + 1)
    if escaped.startswith("`") or escaped.endswith("`"):
        return f"{delim} {escaped} {delim}"
    return f"{delim}{escaped}{delim}"


def load_brief_records(path: str | Path) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """安全读取 healing-records.json → (records, cost)。"""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"找不到自愈记录文件：{p}")
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"自愈记录解析失败：{p}（{exc}）") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"自愈记录顶层应为 JSON 对象：{p}（实得 {type(payload).__name__}）")
    raw_records = payload.get("records")
    if not isinstance(raw_records, list):
        raise ValueError(f"自愈记录缺少 records 数组：{p}")
    records = [r for r in raw_records if isinstance(r, dict)]
    cost = payload.get("cost")
    return records, cost if isinstance(cost, dict) else None


def _is_escalated(rec: dict[str, Any]) -> bool:
    return bool(not rec.get("success") and rec.get("escalate"))


def _classify_record(rec: dict[str, Any]) -> str:
    if _is_escalated(rec):
        return "定位类（两轮闭环均未修回，已升级人工）"
    root = str(rec.get("root_cause") or "unknown")
    if root.startswith("heal_internal"):
        return f"自愈内部异常（{_escape_md_cell(root)}）"
    return f"定位类（根因：{_escape_md_cell(root)}）"


def _residual_risk(rec: dict[str, Any]) -> str:
    if _is_escalated(rec):
        return "未修回：需人工改定位后再跑（不要改断言）"
    if rec.get("success") and not rec.get("verified", True):
        return "flaky：修复后原定位器已恢复可用，可能是偶发；勿按真自愈计入指标"
    if rec.get("success"):
        return "低：修复后原定位器仍不可用（真自愈），已沉淀知识库"
    return "中：本次未成功，未沉淀"


def _site_info(raw: Any) -> tuple[str, int, str | None] | None:
    if not isinstance(raw, dict):
        return None
    file_path = str(raw.get("file") or "").strip()
    line = _safe_int(raw.get("line"), 0)
    cls_name = raw.get("class_name")
    if not file_path and not line:
        return None
    return file_path, line, str(cls_name) if cls_name else None


def _module_cell(rec: dict[str, Any]) -> str:
    site = _site_info(rec.get("defined_at")) or _site_info(rec.get("invoked_at"))
    if site is None:
        return f"{_UNCOLLECTED}（POM / keyword 由测试层决定，记录未带）"
    locator_kind = str(rec.get("locator_kind") or "css")
    return _escape_md_cell(f"{site[0]} · {locator_kind}")


def _page_layer_cell(rec: dict[str, Any]) -> str:
    def_site = _site_info(rec.get("defined_at"))
    inv_site = _site_info(rec.get("invoked_at"))
    if def_site is None and inv_site is None:
        return f"{_UNCOLLECTED}（记录未带 page 对象名）"
    cls_name = (def_site[2] if def_site else None) or (inv_site[2] if inv_site else None)
    loc_parts: list[str] = []
    if def_site is not None:
        loc_parts.append(f"定义 {def_site[0]}:{def_site[1]}")
    if inv_site is not None:
        loc_parts.append(f"触发 {inv_site[0]}:{inv_site[1]}")
    trace_str = " → ".join(loc_parts)
    return _escape_md_cell(f"{cls_name} · {trace_str}" if cls_name else trace_str)


def _stage_cell(rec: dict[str, Any]) -> str:
    nodeid = rec.get("test_nodeid")
    if nodeid:
        return _escape_md_cell(nodeid)
    return "smoke / formal 由用例数据决定，记录未带"


def _frame_chain_text(raw: Any) -> str:
    if isinstance(raw, (list, tuple)):
        parts = [str(p).strip() for p in raw if str(p).strip()]
        return " > ".join(parts)
    if isinstance(raw, str):
        return raw.strip()
    return ""


def render_brief(
    records: Sequence[dict[str, Any]],
    cost: dict[str, Any] | None = None,
    *,
    rerun_cmd: str = _DEFAULT_RERUN_CMD,
) -> str:
    """将自愈记录渲染为人审 Markdown 简报（对齐 11+ 字段、`frame_chain` 与 `calibration_key`）。"""
    valid_records = [r for r in records if isinstance(r, dict)]
    total = len(valid_records)
    success = sum(1 for r in valid_records if r.get("success"))
    escalated = sum(1 for r in valid_records if _is_escalated(r))
    flaky = sum(1 for r in valid_records if r.get("success") and not r.get("verified", True))

    lines = [
        "# 自愈修复简报",
        "",
        "> 数据源：`reports/healing-records.json`（一次会话的自愈记录）· 只读渲染，不改任何业务数据",
        "> 字段缺失处如实写「未采集」，不替记录补编造值。",
        "",
        "## 汇总",
        "",
        "| 指标 | 值 |",
        "| --- | --- |",
        f"| 自愈记录数 | {total} |",
        f"| 成功 | {success} |",
        f"| 真自愈 / flaky | {success - flaky} / {flaky} |",
        f"| 达轮次上限转人工 | {escalated} |",
    ]
    if isinstance(cost, dict) and cost:
        lines.append(
            f"| 模型调用 / 估算费用 | LLM {_safe_int(cost.get('llm_calls'))} 次 / "
            f"VLM {_safe_int(cost.get('vlm_calls'))} 次 / "
            f"¥{_safe_float(cost.get('total_cost')):.4f} |"
        )
    lines += ["", "## 明细", ""]
    if not valid_records:
        lines.append("（本次会话没有自愈记录）")
        return "\n".join(lines) + "\n"

    for i, rec in enumerate(valid_records, 1):
        round_no = max(1, _safe_int(rec.get("round"), 1))
        conf_val = _safe_float(rec.get("confidence"), 0.0)
        orig_sel = rec.get("original_selector")
        new_sel = rec.get("new_selector")
        heading_orig = _escape_md_cell(orig_sel if orig_sel is not None else "?")
        heading_new = _escape_md_cell(new_sel or "（无）")
        strat_text = _md_code(rec.get("strategy") or "—")
        cal_key = str(rec.get("calibration_key") or "").strip()
        basis_cell = (
            f"策略 {strat_text}（校准桶 {_md_code(cal_key)}），置信度 {conf_val:.2f}"
            if cal_key
            else f"策略 {strat_text}，置信度 {conf_val:.2f}"
        )
        frame_chain = _frame_chain_text(rec.get("frame_chain"))
        item_lines = [
            f"### {i}. {heading_orig} → {heading_new}",
            "",
            "| 字段 | 值 |",
            "| --- | --- |",
            f"| 模块 / 写法 | {_module_cell(rec)} |",
            f"| Page 或层 | {_page_layer_cell(rec)} |",
            f"| 失败阶段 | {_stage_cell(rec)} |",
            f"| 失败分类 | {_classify_record(rec)} |",
            f"| 轮次 | 第 {round_no} / {_MAX_ROUNDS} 轮 |",
            f"| 旧定位 | {_md_code(orig_sel if orig_sel is not None else '')} |",
            f"| 新定位 | {_md_code(new_sel or '（无）')} |",
            f"| 依据 | {basis_cell} |",
        ]
        if frame_chain:
            item_lines.append(f"| 帧链（iframe） | {_md_code(frame_chain)} |")
        item_lines += [
            f"| 缓存是否已写入 | {'已沉淀知识库' if rec.get('success') and not _is_escalated(rec) else '未写入（失败/升级不沉淀）'} |",
            f"| 复跑命令 | {_md_code(rerun_cmd)} |",
            f"| 残余风险 | {_residual_risk(rec)} |",
            "",
        ]
        lines += item_lines
    return "\n".join(lines) + "\n"


def _cmd_brief(args: argparse.Namespace) -> int:
    try:
        records, cost = load_brief_records(args.records)
    except (FileNotFoundError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

    report = render_brief(records, cost, rerun_cmd=args.rerun_cmd)
    if args.out:
        out = Path(args.out)
        try:
            _atomic_write_text(out, report)
        except OSError as exc:
            print(f"写入简报失败（{out}）：{exc}", file=sys.stderr)
            return 1
        print(f"简报已写入 {out}")
    else:
        print(report, end="")
    return 0


# ---------------------------------------------------------------------------
# kb：统一知识库运维（stats / verify / prune / vacuum / check）
# ---------------------------------------------------------------------------


def collect_kb_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """纯只读统计知识库全貌：总条数、已人审数、高失效数、弹窗特征数、向量版本与定位写法分布。"""
    if conn.row_factory is not sqlite3.Row:
        conn.row_factory = sqlite3.Row
    popups = (
        int(conn.execute("SELECT COUNT(*) FROM popups").fetchone()[0])
        if _table_exists(conn, "popups")
        else 0
    )
    if not _table_exists(conn, "repairs"):
        return {"total": 0, "popups": popups, "empty": True}

    total = int(conn.execute("SELECT COUNT(*) FROM repairs").fetchone()[0])
    if total == 0:
        return {"total": 0, "popups": popups, "empty": True}

    cols = _table_columns(conn, "repairs")
    by_strategy = {
        str(row["strategy"] or "(none)"): int(row["n"])
        for row in conn.execute(
            "SELECT strategy, COUNT(*) AS n FROM repairs GROUP BY strategy ORDER BY n DESC"
        )
    }
    verified = (
        int(conn.execute("SELECT COUNT(*) FROM repairs WHERE is_verified = 1").fetchone()[0])
        if "is_verified" in cols
        else 0
    )
    never_hit = (
        int(
            conn.execute(
                "SELECT COUNT(*) FROM repairs WHERE COALESCE(hit_count, 0) = 0"
            ).fetchone()[0]
        )
        if "hit_count" in cols
        else total
    )
    no_repair_key = (
        int(conn.execute("SELECT COUNT(*) FROM repairs WHERE repair_key IS NULL").fetchone()[0])
        if "repair_key" in cols
        else total
    )
    failed_cases = (
        int(
            conn.execute(
                "SELECT COUNT(*) FROM repairs WHERE COALESCE(fail_count, 0) > 0"
            ).fetchone()[0]
        )
        if "fail_count" in cols
        else 0
    )
    high_fail_cases = (
        int(
            conn.execute(
                "SELECT COUNT(*) FROM repairs WHERE COALESCE(fail_count, 0) >= 2"
            ).fetchone()[0]
        )
        if "fail_count" in cols
        else 0
    )
    latest_fail_at = (
        conn.execute("SELECT MAX(last_fail_at) FROM repairs").fetchone()[0]
        if "last_fail_at" in cols
        else None
    )
    span = (
        conn.execute(
            "SELECT MIN(created_at) AS oldest, MAX(created_at) AS newest FROM repairs"
        ).fetchone()
        if "created_at" in cols
        else None
    )
    by_embedding_version = (
        {
            str(row["ver"] or "(none)"): int(row["n"])
            for row in conn.execute(
                "SELECT embedding_version AS ver, COUNT(*) AS n FROM repairs"
                " GROUP BY embedding_version ORDER BY n DESC"
            )
        }
        if "embedding_version" in cols
        else {}
    )
    by_locator_kind = (
        {
            str(row["kind"] or "css"): int(row["n"])
            for row in conn.execute(
                "SELECT COALESCE(locator_kind, 'css') AS kind, COUNT(*) AS n FROM repairs"
                " GROUP BY COALESCE(locator_kind, 'css') ORDER BY n DESC"
            )
        }
        if "locator_kind" in cols
        else {}
    )
    return {
        "total": total,
        "empty": False,
        "verified": verified,
        "unverified": total - verified,
        "never_hit": never_hit,
        "no_repair_key": no_repair_key,
        "failed_cases": failed_cases,
        "high_fail_cases": high_fail_cases,
        "latest_fail_at": latest_fail_at,
        "popups": popups,
        "by_strategy": by_strategy,
        "by_embedding_version": by_embedding_version,
        "by_locator_kind": by_locator_kind,
        "oldest": span["oldest"] if span is not None else None,
        "newest": span["newest"] if span is not None else None,
    }


def render_kb_stats(stats: dict[str, Any]) -> str:
    """将知识库统计渲染为可读文本。"""
    if stats.get("empty"):
        return f"知识库暂无修复案例（弹窗特征：{stats.get('popups', 0)} 条）。"
    lines = [
        f"修复案例总数   ：{stats['total']}",
        f"已人审 / 未人审：{stats['verified']} / {stats['unverified']}",
        f"从未被命中     ：{stats['never_hit']}",
        f"缺少 L1 键     ：{stats['no_repair_key']}",
        f"复用失败 / 高危：{stats.get('failed_cases', 0)} / {stats.get('high_fail_cases', 0)}（fail_count>=2）",
        f"最近复用失败   ：{stats.get('latest_fail_at') or '无'}",
        f"弹窗特征总数   ：{stats.get('popups', 0)}",
        f"时间范围       ：{stats.get('oldest') or '无'} → {stats.get('newest') or '无'}",
        "按策略分布     ：" + "、".join(f"{k}={v}" for k, v in stats["by_strategy"].items()),
    ]
    if stats.get("by_embedding_version"):
        lines.append(
            "按向量版本分布 ："
            + "、".join(f"{k}={v}" for k, v in stats["by_embedding_version"].items())
        )
    if stats.get("by_locator_kind"):
        lines.append(
            "按定位写法分布 ：" + "、".join(f"{k}={v}" for k, v in stats["by_locator_kind"].items())
        )
    return "\n".join(lines)


def _resolve_kb_db_path(raw_db: str | None) -> tuple[str | None, int]:
    """解析知识库路径并校验文件存在（缺失时友好报错并返回非 0）。"""
    if raw_db:
        db_path = raw_db
    else:
        db_path, err = _resolve_default_db_path()
        if err or not db_path:
            print(err or "无法确定知识库路径", file=sys.stderr)
            return None, 1
    if not Path(db_path).is_file():
        print(
            f"知识库不存在：{db_path}（请先运行带自愈的用例或使用 --db 指定路径）", file=sys.stderr
        )
        return None, 1
    return db_path, 0


def _cmd_kb_stats(args: argparse.Namespace) -> int:
    db_path, code = _resolve_kb_db_path(args.db)
    if code != 0 or db_path is None:
        return code
    try:
        conn = _connect_readonly(db_path)
    except sqlite3.Error as exc:
        print(f"只读打开知识库失败（{db_path}）：{exc}", file=sys.stderr)
        return 1
    try:
        stats = collect_kb_stats(conn)
    except sqlite3.Error as exc:
        print(f"统计知识库失败（{db_path}）：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print(render_kb_stats(stats))
    return 0


def _cmd_kb_verify(args: argparse.Namespace) -> int:
    if args.list and args.limit <= 0:
        print("--limit 必须 >= 1", file=sys.stderr)
        return 1
    db_path, code = _resolve_kb_db_path(args.db)
    if code != 0 or db_path is None:
        return code

    if args.list:
        try:
            conn = _connect_readonly(db_path)
        except sqlite3.Error as exc:
            print(f"只读打开知识库失败（{db_path}）：{exc}", file=sys.stderr)
            return 1
        try:
            if not _table_exists(conn, "repairs"):
                print("知识库暂无修复案例。")
                return 0
            rows = conn.execute(
                "SELECT repair_key, original_selector, new_selector, strategy, confidence,"
                " is_verified, created_at FROM repairs ORDER BY rowid DESC LIMIT ?",
                (args.limit,),
            ).fetchall()
        except sqlite3.Error as exc:
            print(f"读取知识库失败（{db_path}）：{exc}", file=sys.stderr)
            return 1
        finally:
            conn.close()

        if not rows:
            print("知识库暂无修复案例。")
            return 0
        print(f"{'repair_key':<34} {'verified':<9} {'conf':<6} selector → new_selector")
        for row in rows:
            key = row["repair_key"] or "(无 L1 键)"
            conf_str = f"{_safe_float(row['confidence'], 0.0):.2f}"
            print(
                f"{key:<34} {str(bool(row['is_verified'])):<9} "
                f"{conf_str:<6} {row['original_selector']} → {row['new_selector']}"
            )
        return 0

    # 先只读确认 repairs 表存在，避免在空数据库文件上意外建表
    try:
        ro_conn = _connect_readonly(db_path)
        try:
            has_repairs = _table_exists(ro_conn, "repairs")
        finally:
            ro_conn.close()
    except sqlite3.Error as exc:
        print(f"读取知识库失败（{db_path}）：{exc}", file=sys.stderr)
        return 1
    if not has_repairs:
        print("没有命中任何案例：知识库尚无 repairs 表", file=sys.stderr)
        return 1

    from selfheal.knowledge.sqlite_store import SqliteKnowledgeStore

    store = SqliteKnowledgeStore(db_path)
    try:
        keys: list[str] = []
        if args.repair_key:
            keys.append(args.repair_key)
        if args.selector:
            sel_rows = store._conn.execute(  # noqa: SLF001 - 按选择器收集 repair_key
                "SELECT repair_key FROM repairs WHERE original_selector = ? AND repair_key IS NOT NULL",
                (args.selector,),
            ).fetchall()
            keys.extend(str(r["repair_key"]) for r in sel_rows)
        deduped_keys = [k for k in dict.fromkeys(keys) if k]
        if not deduped_keys:
            print("没有命中任何案例：请用 --list 查看可用 repair_key", file=sys.stderr)
            return 1
        placeholders = ",".join("?" for _ in deduped_keys)
        existing_rows = store._conn.execute(  # noqa: SLF001 - 校验 repair_key 真实存在
            f"SELECT DISTINCT repair_key FROM repairs WHERE repair_key IN ({placeholders})",
            deduped_keys,
        ).fetchall()
        existing_set = {str(r["repair_key"]) for r in existing_rows}
        matched = [k for k in deduped_keys if k in existing_set]
        if not matched:
            print("没有命中任何案例：请用 --list 查看可用 repair_key", file=sys.stderr)
            return 1
        verified = not args.revoke
        for key in matched:
            store.set_verified(key, verified)
        print(f"已把 {len(matched)} 条案例标记为 is_verified={verified}")
        return 0
    finally:
        store.close()


def _select_age_prune_rowids(conn: sqlite3.Connection, cutoff: datetime) -> list[int]:
    """挑出「未人审 + 从未命中 + created_at 早于 cutoff」的 rowid（Python 侧 UTC 解析防格式陷阱）。"""
    from selfheal.knowledge.base import parse_utc_iso

    rows = conn.execute(
        "SELECT rowid, created_at FROM repairs WHERE is_verified = 0 AND COALESCE(hit_count, 0) = 0"
    ).fetchall()
    out: list[int] = []
    for row in rows:
        created = parse_utc_iso(row[1])
        if created is not None and created < cutoff:
            out.append(int(row[0]))
    return out


def _select_fail_prune_rowids(conn: sqlite3.Connection, min_fail_count: int) -> list[int]:
    """挑出「未人审 + fail_count >= min_fail_count」的 rowid（绝不包含 is_verified=1）。"""
    if "fail_count" not in _table_columns(conn, "repairs"):
        return []
    rows = conn.execute(
        "SELECT rowid FROM repairs WHERE is_verified = 0 AND COALESCE(fail_count, 0) >= ?",
        (int(min_fail_count),),
    ).fetchall()
    return [int(row[0]) for row in rows]


def _cmd_kb_prune(args: argparse.Namespace) -> int:
    if args.older_than < 0:
        print("--older-than 必须 >= 0", file=sys.stderr)
        return 1
    if args.min_fail_count is not None and args.min_fail_count < 1:
        print("--min-fail-count 必须 >= 1", file=sys.stderr)
        return 1

    db_path, code = _resolve_kb_db_path(args.db)
    if code != 0 or db_path is None:
        return code

    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=args.older_than)
    cutoff_iso = cutoff_dt.isoformat(timespec="seconds")

    if not args.apply:
        try:
            conn = _connect_readonly(db_path)
        except sqlite3.Error as exc:
            print(f"只读打开知识库失败（{db_path}）：{exc}", file=sys.stderr)
            return 1
        try:
            if not _table_exists(conn, "repairs"):
                print("知识库尚无 repairs 表，无需清理。")
                return 0
            age_ids = _select_age_prune_rowids(conn, cutoff_dt)
            fail_ids = (
                _select_fail_prune_rowids(conn, args.min_fail_count)
                if args.min_fail_count is not None
                else []
            )
            total_candidates = len(set(age_ids) | set(fail_ids))
        finally:
            conn.close()
        extra = (
            f"，或 fail_count >= {args.min_fail_count}" if args.min_fail_count is not None else ""
        )
        print(
            f"[DRY-RUN 预览] 将清理 {total_candidates} 条未人审案例"
            f"（创建时间早于 {cutoff_iso} 且命中 0 次{extra}；is_verified=1 永不删除）。"
            "如需真正执行请加 --apply。"
        )
        return 0

    try:
        conn = _connect_write(db_path)
    except sqlite3.Error as exc:
        print(f"打开知识库失败（{db_path}）：{exc}", file=sys.stderr)
        return 1
    try:
        if not _table_exists(conn, "repairs"):
            print("知识库尚无 repairs 表，无需清理。")
            return 0
        deleted = 0
        with _write_tx(conn):
            age_ids = sorted(_select_age_prune_rowids(conn, cutoff_dt))
            fail_ids = (
                sorted(_select_fail_prune_rowids(conn, args.min_fail_count))
                if args.min_fail_count is not None
                else []
            )
            if age_ids:
                cur = conn.executemany(
                    "DELETE FROM repairs WHERE rowid = ?"
                    " AND is_verified = 0 AND COALESCE(hit_count, 0) = 0",
                    [(rid,) for rid in age_ids],
                )
                if cur.rowcount is not None and cur.rowcount > 0:
                    deleted += cur.rowcount
            if fail_ids and args.min_fail_count is not None:
                cur = conn.executemany(
                    "DELETE FROM repairs WHERE rowid = ?"
                    " AND is_verified = 0 AND COALESCE(fail_count, 0) >= ?",
                    [(rid, int(args.min_fail_count)) for rid in fail_ids],
                )
                if cur.rowcount is not None and cur.rowcount > 0:
                    deleted += cur.rowcount
        print(f"已清理 {deleted} 条案例（截止时间 {cutoff_iso}；is_verified=1 已受保护）。")
        return 0
    except sqlite3.Error as exc:
        print(f"清理知识库失败（{db_path}）：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


def _cmd_kb_check(args: argparse.Namespace) -> int:
    db_path, code = _resolve_kb_db_path(args.db)
    if code != 0 or db_path is None:
        return code
    try:
        conn = _connect_readonly(db_path)
    except sqlite3.Error as exc:
        print(f"只读打开知识库失败（{db_path}）：{exc}", file=sys.stderr)
        return 1
    try:
        messages = [str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()]
    except sqlite3.Error as exc:
        print(f"执行 PRAGMA integrity_check 失败（{db_path}）：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    if messages == ["ok"]:
        print(f"完整性校验通过：{db_path}（PRAGMA integrity_check = ok）")
        return 0
    print(f"完整性校验失败（{db_path}）：{'; '.join(messages)}", file=sys.stderr)
    return 1


def _cmd_kb_vacuum(args: argparse.Namespace) -> int:
    db_path, code = _resolve_kb_db_path(args.db)
    if code != 0 or db_path is None:
        return code

    if not args.apply:
        try:
            conn = _connect_readonly(db_path)
        except sqlite3.Error as exc:
            print(f"只读打开知识库失败（{db_path}）：{exc}", file=sys.stderr)
            return 1
        try:
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
            freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0] or 0)
        finally:
            conn.close()
        size_before = page_count * page_size
        reclaimable = freelist * page_size
        print(
            f"[DRY-RUN 预览] 知识库当前体积 {size_before} 字节，"
            f"空闲页 {freelist} 页（预计可回收约 {reclaimable} 字节）。"
            "如需真正执行 VACUUM 请加 --apply。"
        )
        return 0

    try:
        conn = _connect_write(db_path)
    except sqlite3.Error as exc:
        print(f"打开知识库失败（{db_path}）：{exc}", file=sys.stderr)
        return 1
    try:
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
        page_count_before = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
        size_before = page_count_before * page_size
        if conn.in_transaction:
            conn.execute("COMMIT")
        conn.execute("VACUUM")
        page_count_after = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
        size_after = page_count_after * page_size
        reclaimed = max(0, size_before - size_after)
        print(
            f"VACUUM 完成：{db_path}（{size_before} → {size_after} 字节，回收 {reclaimed} 字节）。"
        )
        return 0
    except sqlite3.Error as exc:
        print(f"执行 VACUUM 失败（{db_path}）：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# patch：LibCST 白名单代码补丁
# ---------------------------------------------------------------------------


def _load_proposals_dir(proposals_dir: str | Path) -> list[dict[str, Any]]:
    """读取目录下全部有效修复建议 JSON（强制剥离 trace_path 隐私字段）。"""
    directory = Path(proposals_dir)
    if not directory.is_dir():
        return []
    proposals: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f"跳过损坏的建议文件 {path}：{exc}", file=sys.stderr)
            continue
        if isinstance(data, dict) and data.get("original_selector"):
            data.pop("trace_path", None)
            proposals.append(data)
    return proposals


def _cmd_patch(args: argparse.Namespace) -> int:
    if not math.isfinite(args.min_confidence) or not (0.0 <= args.min_confidence <= 1.0):
        print(f"--min-confidence 必须在 [0.0, 1.0] 范围内：{args.min_confidence}", file=sys.stderr)
        return 1

    proposals = _load_proposals_dir(args.proposals_dir)
    if not proposals:
        print(f"未找到可处理的修复建议：{args.proposals_dir}")
        return 0

    from selfheal.reporting.code_patcher import apply_proposals

    dry_run = not args.apply
    report = apply_proposals(
        proposals,
        repo_root=args.repo_root,
        min_confidence=args.min_confidence,
        patch_multi_ref=args.patch_multi_ref,
        dry_run=dry_run,
    )

    if not report.libcst_available:
        print(
            '当前环境未安装 libcst，无法执行代码补丁。请先安装可选依赖：pip install "auto-ai-self-heal[patch]"'
            '（或源码目录执行 pip install -e ".[patch]"）。',
            file=sys.stderr,
        )
        return 1

    mode_label = "[DRY-RUN 预览]" if dry_run else "[已写入磁盘]"
    applied = report.applied
    skipped = report.skipped
    print(
        f"{mode_label} 共读取 {len(proposals)} 条建议："
        f"匹配补丁 {len(applied)} 条，跳过 {len(skipped)} 条，涉及文件 {len(report.applied_files)} 个。"
    )

    for item in applied:
        print(
            f"\n- {item.target_file}:{item.target_line} [{item.action}] "
            f"{item.original_selector} → {item.new_selector}"
        )
        if item.diff_preview.strip():
            print(item.diff_preview.rstrip())

    if skipped:
        print("\n跳过明细：")
        for item in skipped:
            loc = f"{item.target_file}:{item.target_line}" if item.target_file else "—"
            print(f"  - {item.proposal_id} ({loc}) {item.original_selector}：{item.reason}")

    if report.multi_ref_items:
        print("\n多引用常量提醒（仅统计单模块内引用）：")
        for item in report.multi_ref_items:
            refs = ", ".join(f"{r.file}:{r.line}" for r in item.constant_refs)
            print(f"  - {item.constant_name}（{len(item.constant_refs)} 处引用）：{refs}")

    if dry_run and applied:
        print("\n当前为 dry-run 预览，未修改磁盘文件；确认 Diff 无误后加 --apply 执行写入。")
    return 0


# ---------------------------------------------------------------------------
# CLI 路由装配
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """构建顶层与全部分支解析器。"""
    parser = argparse.ArgumentParser(
        prog="selfheal",
        description="AutoAiSelfHeal 统一命令行工具（环境体检 / 看板 / 简报 / 知识库运维 / 代码补丁）",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        default=False,
        help="显示 selfheal 版本号并退出",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    # doctor
    p_doctor = subparsers.add_parser(
        "doctor", help="环境与配置体检（依赖 / 配置 / 知识库 / 密钥状态）"
    )
    p_doctor.add_argument(
        "--config", default=None, help="指定配置文件路径（默认自动探测 config/settings.yaml）"
    )
    p_doctor.add_argument(
        "--json", action="store_true", default=False, help="以 JSON 格式输出体检结果"
    )
    p_doctor.set_defaults(handler=_cmd_doctor)

    # dashboard（注册说明供 --help 展示；实际参数在 main() 中原样透传给 dashboard.main）
    subparsers.add_parser(
        "dashboard",
        help="生成 HTML 视觉取证看板（参数原样转发至 selfheal.reporting.dashboard）",
        add_help=False,
    )

    # brief
    p_brief = subparsers.add_parser("brief", help="生成人审 Markdown 修复简报")
    p_brief.add_argument(
        "--records",
        default="reports/healing-records.json",
        help="healing-records.json 路径（默认 reports/healing-records.json）",
    )
    p_brief.add_argument(
        "--out",
        default=None,
        help="输出 Markdown 文件路径（缺省时打印到 stdout）",
    )
    p_brief.add_argument(
        "--rerun-cmd",
        default=_DEFAULT_RERUN_CMD,
        help="简报里展示的复跑命令",
    )
    p_brief.set_defaults(handler=_cmd_brief)

    # kb
    p_kb = subparsers.add_parser("kb", help="知识库运维（stats / verify / prune / vacuum / check）")
    kb_sub = p_kb.add_subparsers(dest="kb_command", metavar="ACTION")

    p_kb_stats = kb_sub.add_parser("stats", help="只读统计知识库总量、人审数、高失效数与分布")
    p_kb_stats.add_argument(
        "--db", default=None, help="知识库路径（默认取 settings.knowledge.path）"
    )
    p_kb_stats.add_argument(
        "--json", action="store_true", default=False, help="以 JSON 格式输出统计"
    )
    p_kb_stats.set_defaults(handler=_cmd_kb_stats)

    p_kb_verify = kb_sub.add_parser("verify", help="人工审核列表查看或标记/撤销 is_verified")
    p_kb_verify.add_argument(
        "--db", default=None, help="知识库路径（默认取 settings.knowledge.path）"
    )
    target_group = p_kb_verify.add_mutually_exclusive_group(required=True)
    target_group.add_argument("--list", action="store_true", help="只读列出最近修复案例")
    target_group.add_argument("--repair-key", default=None, help="按 L1 repair_key 标记案例")
    target_group.add_argument("--selector", default=None, help="按原定位器标记该选择器下全部案例")
    p_kb_verify.add_argument(
        "--revoke",
        "--unverify",
        dest="revoke",
        action="store_true",
        default=False,
        help="撤销人审标记（将 is_verified 置回 False）",
    )
    p_kb_verify.add_argument("--limit", type=int, default=20, help="--list 显示条数（默认 20）")
    p_kb_verify.set_defaults(handler=_cmd_kb_verify)

    p_kb_prune = kb_sub.add_parser(
        "prune",
        help="清理未人审且长期未命中或高失效案例（默认 dry-run，永不删 is_verified=1）",
    )
    p_kb_prune.add_argument(
        "--db", default=None, help="知识库路径（默认取 settings.knowledge.path）"
    )
    p_kb_prune.add_argument("--older-than", type=int, default=30, help="超龄门槛（天，默认 30）")
    p_kb_prune.add_argument(
        "--min-fail-count",
        type=int,
        default=None,
        help="可选高失效门槛：额外清理未人审且 fail_count >= N 的案例",
    )
    p_kb_prune.add_argument(
        "--apply", action="store_true", default=False, help="真正执行删除（默认仅预览）"
    )
    p_kb_prune.set_defaults(handler=_cmd_kb_prune)

    p_kb_vacuum = kb_sub.add_parser("vacuum", help="查看空闲页或执行 SQLite VACUUM（默认 dry-run）")
    p_kb_vacuum.add_argument(
        "--db", default=None, help="知识库路径（默认取 settings.knowledge.path）"
    )
    p_kb_vacuum.add_argument(
        "--apply", action="store_true", default=False, help="真正执行 VACUUM（默认仅预览）"
    )
    p_kb_vacuum.set_defaults(handler=_cmd_kb_vacuum)

    p_kb_check = kb_sub.add_parser(
        "check", help="只读执行 SQLite PRAGMA integrity_check 完整性校验"
    )
    p_kb_check.add_argument(
        "--db", default=None, help="知识库路径（默认取 settings.knowledge.path）"
    )
    p_kb_check.set_defaults(handler=_cmd_kb_check)

    p_kb.set_defaults(kb_parser=p_kb)

    # patch
    p_patch = subparsers.add_parser(
        "patch",
        help="基于 LibCST 白名单预览或应用定位器代码补丁（默认 dry-run）",
    )
    p_patch.add_argument(
        "--proposals-dir",
        default="reports/fix-proposals",
        help="修复建议 JSON 目录（默认 reports/fix-proposals）",
    )
    p_patch.add_argument("--repo-root", default=".", help="代码仓库根目录（默认当前目录）")
    p_patch.add_argument(
        "--min-confidence",
        type=float,
        default=0.80,
        help="补丁最低置信度门槛（默认 0.80）",
    )
    p_patch.add_argument(
        "--patch-multi-ref",
        action="store_true",
        default=False,
        help="多引用常量场景仅改写失效调用点，原常量保持不动",
    )
    p_patch.add_argument(
        "--apply", action="store_true", default=False, help="真正写盘应用补丁（默认仅预览 Diff）"
    )
    p_patch.set_defaults(handler=_cmd_patch)

    return parser


def main(argv: list[str] | None = None) -> int:
    """`selfheal` 命令行主入口。"""
    _configure_utf8_streams()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # dashboard 子命令原样转发全部后续参数（含 --help / --records / --out / --embed-images 等）
    if raw_argv and raw_argv[0] == "dashboard":
        from selfheal.reporting.dashboard import main as dashboard_main

        return int(dashboard_main(raw_argv[1:]))

    parser = build_parser()
    args = parser.parse_args(raw_argv)

    if args.version:
        print(f"selfheal {_get_version()}")
        return 0

    handler = getattr(args, "handler", None)
    if handler is None:
        if args.command == "kb" and hasattr(args, "kb_parser"):
            args.kb_parser.print_help()
        else:
            parser.print_help()
        return 1

    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
