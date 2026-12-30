# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""第二波插件与 conftest 集成修复回归单测（P0-3 / P0-5 / P0-7 / P1-9）。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import selfheal.plugin.pytest_plugin as plugin_mod
import tests.conftest as root_conftest
from selfheal.config import Settings
from selfheal.engine.healing_locator import HealingLocator
from selfheal.knowledge.store import KnowledgeStore
from selfheal.plugin.healing_page import HealingPage
from selfheal.plugin.pytest_plugin import (
    EVIDENCE_FILENAME_RE,
    _build_trace_filename,
    _load_plugin_settings,
    _PassthroughFrameLocator,
    _PassthroughLocator,
    _PassthroughPage,
    _resolve_settings_paths,
    cleanup_evidence_files,
    read_shards,
    write_shard,
)
from selfheal.reporting.hooks import HealingRecord, HealingReporter

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 轻量 Playwright 替身（无浏览器依赖）
# ---------------------------------------------------------------------------


class _FakeRawLocator:
    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.calls: list[tuple[str, tuple, dict]] = []
        self.wait_for_calls: list[dict] = []
        self.box = {"x": 10.0, "y": 20.0, "width": 100.0, "height": 30.0}

    def locator(self, target, **kwargs):
        self.calls.append(("locator", (target,), kwargs))
        return _FakeRawLocator(f"{self.tag}>>locator({target!r})")

    def and_(self, other):
        self.calls.append(("and_", (other,), {}))
        return _FakeRawLocator(f"{self.tag}&&{other!r}")

    def or_(self, other):
        self.calls.append(("or_", (other,), {}))
        return _FakeRawLocator(f"{self.tag}||{other!r}")

    def get_by_role(self, role, **kwargs):
        self.calls.append(("get_by_role", (role,), kwargs))
        return _FakeRawLocator(f"{self.tag}>>role({role})")

    def get_by_alt_text(self, text, **kwargs):
        self.calls.append(("get_by_alt_text", (text,), kwargs))
        return _FakeRawLocator(f"{self.tag}>>alt({text})")

    def get_by_title(self, text, **kwargs):
        self.calls.append(("get_by_title", (text,), kwargs))
        return _FakeRawLocator(f"{self.tag}>>title({text})")

    def filter(self, **kwargs):
        self.calls.append(("filter", (), kwargs))
        return _FakeRawLocator(f"{self.tag}>>filter")

    @property
    def first(self):
        return _FakeRawLocator(f"{self.tag}>>first")

    @property
    def last(self):
        return _FakeRawLocator(f"{self.tag}>>last")

    def nth(self, idx: int):
        return _FakeRawLocator(f"{self.tag}>>nth({idx})")

    def click(self, **kwargs):
        self.calls.append(("click", (), kwargs))
        return "clicked"

    def wait_for(self, **kwargs):
        self.wait_for_calls.append(kwargs)

    def bounding_box(self, timeout=None):
        return self.box

    def __repr__(self) -> str:
        return f"RawLoc({self.tag})"


class _FakeRawFrameLocator:
    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.calls: list[tuple[str, tuple, dict]] = []

    @property
    def first(self):
        return _FakeRawFrameLocator(f"{self.tag}>>first")

    @property
    def last(self):
        return _FakeRawFrameLocator(f"{self.tag}>>last")

    def nth(self, index: int):
        return _FakeRawFrameLocator(f"{self.tag}>>nth({index})")

    def frame_locator(self, selector: str):
        return _FakeRawFrameLocator(f"{self.tag}>>frame({selector})")

    def locator(self, target, **kwargs):
        assert "description" not in kwargs and "fallback" not in kwargs
        self.calls.append(("locator", (target,), kwargs))
        return _FakeRawLocator(f"frame:{self.tag}>>{target!r}")

    def get_by_role(self, role, **kwargs):
        self.calls.append(("get_by_role", (role,), kwargs))
        return _FakeRawLocator(f"frame:{self.tag}>>role({role})")

    def get_by_alt_text(self, text, **kwargs):
        assert "description" not in kwargs and "fallback" not in kwargs
        self.calls.append(("get_by_alt_text", (text,), kwargs))
        return _FakeRawLocator(f"frame:{self.tag}>>alt({text})")

    def get_by_title(self, text, **kwargs):
        assert "description" not in kwargs and "fallback" not in kwargs
        self.calls.append(("get_by_title", (text,), kwargs))
        return _FakeRawLocator(f"frame:{self.tag}>>title({text})")


class _FakeRawPage:
    def __init__(self) -> None:
        self.url = "https://example.test/app"
        self.closed = False
        self.calls: list[tuple[str, tuple, dict]] = []

    def close(self) -> None:
        self.closed = True

    def locator(self, target, **kwargs):
        assert "description" not in kwargs and "fallback" not in kwargs
        self.calls.append(("locator", (target,), kwargs))
        return _FakeRawLocator(f"page>>{target!r}")

    def get_by_role(self, role, **kwargs):
        self.calls.append(("get_by_role", (role,), kwargs))
        return _FakeRawLocator(f"page>>role({role})")

    def get_by_alt_text(self, text, **kwargs):
        assert "description" not in kwargs and "fallback" not in kwargs
        self.calls.append(("get_by_alt_text", (text,), kwargs))
        return _FakeRawLocator(f"page>>alt({text})")

    def get_by_title(self, text, **kwargs):
        assert "description" not in kwargs and "fallback" not in kwargs
        self.calls.append(("get_by_title", (text,), kwargs))
        return _FakeRawLocator(f"page>>title({text})")

    def frame_locator(self, selector: str):
        return _FakeRawFrameLocator(selector)

    def on(self, event: str, handler) -> None:
        pass

    def remove_listener(self, event: str, handler) -> None:
        pass


def _make_record(selector: str = "#old") -> HealingRecord:
    return HealingRecord(
        original_selector=selector,
        new_selector="#new",
        strategy="heuristic",
        confidence=0.92,
        root_cause="not_found",
        success=True,
        verified=True,
    )


# ---------------------------------------------------------------------------
# 1. HealingPage：.native / get_by_alt_text / get_by_title / locator(proxy) / get_by_role / embedding
# ---------------------------------------------------------------------------


def test_healing_page_native_alt_title_locator_unwrap_role_and_embedding():
    raw_page = _FakeRawPage()
    settings = Settings()
    settings.llm.enabled = False
    settings.vision.enabled = False
    custom_embedding = SimpleNamespace(embed=lambda text: [1.0], version="custom-emb-v1")

    hp = HealingPage(
        raw_page,
        settings,
        knowledge=KnowledgeStore(),
        enabled_override=True,
        embedding=custom_embedding,
    )
    try:
        # P0-3: .native 对齐 _PassthroughPage.native
        assert hp.native is raw_page
        assert hp._orchestrator is not None
        assert hp._orchestrator._embedding is custom_embedding

        # 顶层 get_by_alt_text / get_by_title
        alt_loc = hp.get_by_alt_text("品牌 Logo", description="头部Logo", fallback="img.logo")
        assert isinstance(alt_loc, HealingLocator)
        assert alt_loc._spec is not None and alt_loc._spec.kind == "alt_text"
        assert alt_loc._description == "头部Logo"

        title_loc = hp.get_by_title("关闭弹窗", description="关闭按钮", fallback=".close")
        assert isinstance(title_loc, HealingLocator)
        assert title_loc._spec is not None and title_loc._spec.kind == "title"

        # locator() 解包 HealingLocator 与任意带 .native 代理对象，不把代理直接交给 Playwright
        wrapped_from_hl = hp.locator(alt_loc, description="二次包装")
        assert isinstance(wrapped_from_hl, HealingLocator)
        last_method, last_args, _ = raw_page.calls[-1]
        assert last_method == "locator"
        assert last_args[0] is alt_loc.native

        raw_inner = _FakeRawLocator("custom-proxy")
        arbitrary_proxy = SimpleNamespace(native=raw_inner)
        hp.locator(arbitrary_proxy)
        assert raw_page.calls[-1][1][0] is raw_inner

        # get_by_role：aria_description 透传原生 description，re.Pattern 区分处理
        role_with_aria = hp.get_by_role(
            "button",
            name="保存",
            description="保存按钮意图",
            aria_description="保存当前表单",
        )
        assert role_with_aria._description == "保存按钮意图"
        assert raw_page.calls[-1][0] == "get_by_role"
        assert raw_page.calls[-1][2]["description"] == "保存当前表单"

        pattern = re.compile(r"submit.*")
        role_with_pattern = hp.get_by_role("button", description=pattern)
        assert role_with_pattern._description is None
        assert raw_page.calls[-1][2]["description"] is pattern
    finally:
        hp.close()
        assert raw_page.closed is False


# ---------------------------------------------------------------------------
# 2. P0-5 休眠态透传代理完备化
# ---------------------------------------------------------------------------


def test_passthrough_page_close_reporter_and_semantic_entries():
    raw_page = _FakeRawPage()
    pp = _PassthroughPage(raw_page)

    assert pp.native is raw_page
    assert pp.healing_enabled is False

    # close() 必须为 no-op，绝不透传去关闭底层 Playwright Page
    pp.close()
    assert raw_page.closed is False

    # reporter 为只读空对象
    assert pp.reporter.records == []
    assert pp.reporter.stats == {}
    with pytest.raises(AttributeError):
        pp.reporter = SimpleNamespace()  # type: ignore[misc]

    # get_by_alt_text / get_by_title / locator(proxy)
    alt = pp.get_by_alt_text("头像", description="用户头像", fallback="img")
    title = pp.get_by_title("帮助", description="帮助图标", fallback=".help")
    assert isinstance(alt, _PassthroughLocator)
    assert isinstance(title, _PassthroughLocator)
    assert "alt(头像)" in alt.native.tag
    assert "title(帮助)" in title.native.tag

    re_wrapped = pp.locator(alt, description="透传代理")
    assert isinstance(re_wrapped, _PassthroughLocator)
    assert raw_page.calls[-1][1][0] is alt.native


def test_passthrough_locator_wait_until_stable_and_or_locator_unwrap():
    raw_a = _FakeRawLocator("#a")
    raw_b = _FakeRawLocator("#b")
    loc_a = _PassthroughLocator(raw_a)
    loc_b = _PassthroughLocator(raw_b)

    # wait_until_stable 惰性导入并执行，不破坏顶层零重导入红线
    loc_a.wait_until_stable(timeout_ms=500, stable_ms=0, poll_ms=20)
    assert len(raw_a.wait_for_calls) == 1

    # and_ / or_ / locator(proxy) 自动解包 .native 并继续返回 _PassthroughLocator
    both = loc_a.and_(loc_b, description="交集")
    either = loc_a.or_(loc_b, fallback="#fallback")
    nested = loc_a.locator(loc_b, description="嵌套")
    assert isinstance(both, _PassthroughLocator)
    assert isinstance(either, _PassthroughLocator)
    assert isinstance(nested, _PassthroughLocator)
    assert raw_a.calls[0] == ("and_", (raw_b,), {})
    assert raw_a.calls[1] == ("or_", (raw_b,), {})
    assert raw_a.calls[2] == ("locator", (raw_b,), {})


def test_passthrough_frame_locator_first_last_nth_alt_title_and_locator_unwrap():
    raw_fl = _FakeRawFrameLocator("#frame")
    pfl = _PassthroughFrameLocator(raw_fl)

    assert isinstance(pfl.first, _PassthroughFrameLocator)
    assert isinstance(pfl.last, _PassthroughFrameLocator)
    assert isinstance(pfl.nth(2), _PassthroughFrameLocator)
    assert pfl.first.native.tag == "#frame>>first"
    assert pfl.last.native.tag == "#frame>>last"
    assert pfl.nth(2).native.tag == "#frame>>nth(2)"

    alt = pfl.get_by_alt_text("帧内图", description="忽略")
    title = pfl.get_by_title("帧内提示", fallback=".x")
    assert isinstance(alt, _PassthroughLocator)
    assert isinstance(title, _PassthroughLocator)

    inner_proxy = _PassthroughLocator(_FakeRawLocator("#inner"))
    res = pfl.locator(inner_proxy, description="帧内代理")
    assert isinstance(res, _PassthroughLocator)
    assert raw_fl.calls[-1][1][0] is inner_proxy.native


# ---------------------------------------------------------------------------
# 3. P0-7 / P1-9 _load_plugin_settings：外部 .env、路径护栏、PROBE 布尔解析、宿主冲突
# ---------------------------------------------------------------------------


def _fake_plugin_config(rootpath: Path, **opts):
    return SimpleNamespace(
        rootpath=rootpath,
        getoption=lambda name, default=None: opts.get(name, default),
    )


def test_load_plugin_settings_external_dotenv_and_probe_bool(tmp_path, monkeypatch):
    # 外部工程 .env：未设置的环境变量应被加载；已设置的宿主机环境变量不得被覆盖
    (tmp_path / ".env").write_text(
        "SELFHEAL_AUDIT_EXT_ONLY=from_external_dotenv\n"
        "SELFHEAL_AUDIT_HOST_WINS=from_external_dotenv\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("SELFHEAL_AUDIT_EXT_ONLY", raising=False)
    monkeypatch.setenv("SELFHEAL_AUDIT_HOST_WINS", "from_host_env")

    # SELFHEAL_PROBE_DISABLED=false / 0 不得反向关闭探测
    for falsy in ("false", "0", "off", "no"):
        monkeypatch.setenv("SELFHEAL_PROBE_DISABLED", falsy)
        cfg = _fake_plugin_config(tmp_path, selfheal_enable=True)
        loaded = _load_plugin_settings(cfg)
        assert loaded.healing.probe.enabled is True, f"{falsy!r} 不应关闭快速探测"

    assert os.environ.get("SELFHEAL_AUDIT_EXT_ONLY") == "from_external_dotenv"
    assert os.environ.get("SELFHEAL_AUDIT_HOST_WINS") == "from_host_env"

    # SELFHEAL_PROBE_DISABLED=true / 1 正常关闭探测
    monkeypatch.setenv("SELFHEAL_PROBE_DISABLED", "true")
    loaded_disabled = _load_plugin_settings(_fake_plugin_config(tmp_path, selfheal_enable=True))
    assert loaded_disabled.healing.probe.enabled is False


def test_load_plugin_settings_rejects_windows_root_or_drive_relative_paths(tmp_path):
    bad_path = "C:relative/knowledge.db" if os.name == "nt" else "/should-skip"
    if os.name == "nt":
        settings = Settings()
        settings.knowledge.path = bad_path
        with pytest.raises(ValueError, match="缺盘符根相对路径或盘符相对路径"):
            _resolve_settings_paths(settings, tmp_path)

        cfg_dir = tmp_path / "config"
        cfg_dir.mkdir()
        (cfg_dir / "settings.yaml").write_text(
            'knowledge:\n  path: "/root-relative/k.db"\n',
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="缺盘符根相对路径或盘符相对路径"):
            _load_plugin_settings(_fake_plugin_config(tmp_path, selfheal_enable=True))
    else:
        # 非 Windows 平台至少验证委托给 resolve_settings_paths 正常工作
        settings = Settings()
        settings.knowledge.path = ".cache/k.db"
        _resolve_settings_paths(settings, tmp_path)
        assert settings.knowledge.path == str((tmp_path / ".cache/k.db").resolve())


def test_load_plugin_settings_host_conflicting_settings_yaml_raises_usage_error(tmp_path):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    (cfg_dir / "settings.yaml").write_text(
        "host_business_app:\n  db_dsn: postgres://localhost/app\n",
        encoding="utf-8",
    )
    with pytest.raises(pytest.UsageError, match="--selfheal-config"):
        _load_plugin_settings(_fake_plugin_config(tmp_path, selfheal_enable=True))


# ---------------------------------------------------------------------------
# 4. 分片健壮性、原子写、GIF 取证清理、Trace 哈希与目录容错、双 sessionfinish 互斥
# ---------------------------------------------------------------------------


def test_read_shards_skips_bad_defined_at_record_and_keeps_valid(tmp_path, monkeypatch):
    shard_file = tmp_path / ".healing-shard-gw0.json"
    payload = {
        "records": [
            {
                # 缺少必填字段 → TypeError，应跳过
                "original_selector": "#missing-required",
            },
            {
                "original_selector": "#bad-attr",
                "new_selector": "#y",
                "strategy": "heuristic",
                "confidence": 0.9,
                "root_cause": "not_found",
                "success": True,
                "defined_at": {"file": "__trigger_attr_error__", "line": 10},
            },
            {
                "original_selector": "#bad-value",
                "new_selector": "#z",
                "strategy": "heuristic",
                "confidence": 0.9,
                "root_cause": "not_found",
                "success": True,
                "defined_at": {"file": "__trigger_value_error__", "line": 10},
            },
            {
                "original_selector": "#good",
                "new_selector": "#ok",
                "strategy": "heuristic",
                "confidence": 0.95,
                "root_cause": "not_found",
                "success": True,
                "defined_at": "non-mapping-corrupt-string",
            },
        ],
        "stats": {"llm_calls": 1},
    }
    shard_file.write_text(json.dumps(payload), encoding="utf-8")

    # 覆盖 read_shards 对 (TypeError, ValueError, AttributeError) 三类单条坏记录异常的跳过容错
    from selfheal.contracts import CallSite

    orig_from_mapping = CallSite.from_mapping

    def _flaky_from_mapping(data):
        if isinstance(data, dict) and data.get("file") == "__trigger_attr_error__":
            raise AttributeError("simulated corrupt defined_at mapping")
        if isinstance(data, dict) and data.get("file") == "__trigger_value_error__":
            raise ValueError("simulated invalid defined_at line")
        return orig_from_mapping(data)

    monkeypatch.setattr(CallSite, "from_mapping", staticmethod(_flaky_from_mapping))
    records, stats = read_shards(tmp_path)

    assert len(records) == 1
    assert records[0].original_selector == "#good"
    assert records[0].defined_at is None
    assert stats == {"llm_calls": 1}


def test_write_shard_atomic_replace_and_no_leftover_tmp(tmp_path, monkeypatch):
    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def _spy_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy_replace)
    write_shard(tmp_path, "gw1", [_make_record("#atomic")], {"llm_calls": 3})

    assert len(replace_calls) == 1
    src, dst = replace_calls[0]
    assert src.parent == tmp_path
    assert dst == tmp_path / ".healing-shard-gw1.json"
    assert dst.exists()
    assert list(tmp_path.glob("*.tmp")) == []

    records, stats = read_shards(tmp_path)
    assert len(records) == 1 and records[0].original_selector == "#atomic"
    assert stats == {"llm_calls": 3}


def test_evidence_filename_regex_matches_gif_and_cleanup_removes_it(tmp_path):
    assert EVIDENCE_FILENAME_RE.match("ev-0123456789ab-before.gif") is not None
    assert EVIDENCE_FILENAME_RE.match("ev-abcdef012345-after.gif") is not None
    assert EVIDENCE_FILENAME_RE.match("ev-custom.gif") is None

    ev_dir = tmp_path / "evidence"
    ev_dir.mkdir()
    gif_file = ev_dir / "ev-0123456789ab-after.gif"
    keep_file = ev_dir / "user-demo.gif"
    gif_file.write_bytes(b"GIF89a")
    keep_file.write_bytes(b"GIF89a")

    assert cleanup_evidence_files(ev_dir) == 1
    assert not gif_file.exists()
    assert keep_file.exists()


def test_trace_filename_uses_nodeid_sha1_and_context_closes_on_mkdir_error(tmp_path, monkeypatch):
    name_a = _build_trace_filename("test_login", "tests/mod_a/test_login.py::test_login")
    name_b = _build_trace_filename("test_login", "tests/mod_b/test_login.py::test_login")
    assert name_a != name_b
    assert re.match(r"^trace-test_login-[0-9a-f]{8}\.zip$", name_a)
    assert re.match(r"^trace-test_login-[0-9a-f]{8}\.zip$", name_b)

    # 验证 trace_dir.mkdir 抛 PermissionError 时 _selfheal_context 仍必执行 ctx.close()
    closed = {"flag": False}

    class _FakeTracing:
        def start(self, **kwargs):
            pass

        def stop(self, path=None):
            raise AssertionError("mkdir 失败后不应再调用 stop")

    class _FakeCtx:
        tracing = _FakeTracing()

        def close(self):
            closed["flag"] = True

    fake_mgr = SimpleNamespace(new_context=_FakeCtx)
    settings = Settings()
    settings.browser.trace = True
    settings.browser.trace_dir = str(tmp_path / "readonly_traces")
    fake_req = SimpleNamespace(
        config=_fake_plugin_config(tmp_path, selfheal_enable=True),
        node=SimpleNamespace(name="test_login", nodeid="tests/a.py::test_login"),
    )

    real_mkdir = Path.mkdir

    def _boom_mkdir(self, *args, **kwargs):
        if self.name == "readonly_traces":
            raise PermissionError("read-only dir")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", _boom_mkdir)
    gen = plugin_mod._selfheal_context.__wrapped__(fake_mgr, settings, fake_req)
    ctx = next(gen)
    assert ctx is not None
    with pytest.raises(StopIteration):
        next(gen)
    assert closed["flag"] is True


def test_dual_sessionfinish_mutex_and_dedup_no_double_write(tmp_path, monkeypatch):
    calls: list[tuple[list[str], dict[str, int]]] = []

    def _fake_finalize(config, records, stats, reports_dir=None, *, base_dir=None):
        calls.append(([r.original_selector for r in records], dict(stats)))

    monkeypatch.setattr(root_conftest, "_finalize_healing_reports", _fake_finalize)
    monkeypatch.setattr(plugin_mod, "finalize_healing_reports", _fake_finalize)

    shared_reporter = HealingReporter()
    shared_reporter.records.append(_make_record("#shared"))
    shared_reporter.stats["llm_calls"] = 1

    plugin_only_reporter = HealingReporter()
    plugin_only_reporter.records.append(_make_record("#plugin-only"))
    plugin_only_reporter.stats["llm_calls"] = 2

    # 场景 A：conftest 先执行 → 按 id() 去重合并两处 reporter，随后 plugin 钩子因互斥标记跳过
    root_conftest._session_reporters.clear()
    root_conftest._session_reporters.append(shared_reporter)
    cfg_a = SimpleNamespace(
        rootpath=tmp_path,
        _selfheal_reporters=[shared_reporter, plugin_only_reporter],
        _selfheal_reports_finalized=False,
        getoption=lambda name, default=None: True if name == "selfheal_enable" else default,
    )
    session_a = SimpleNamespace(config=cfg_a)
    root_conftest.pytest_sessionfinish(session_a, 0)
    plugin_mod.pytest_sessionfinish(session_a, 0)

    assert cfg_a._selfheal_reports_finalized is True
    assert len(calls) == 1
    assert calls[0][0] == ["#shared", "#plugin-only"]
    assert calls[0][1] == {"llm_calls": 3}

    # 场景 B：plugin 先执行（置 _selfheal_reports_finalized=True）→ conftest 开头直接 return，不二次写盘
    calls.clear()
    root_conftest._session_reporters.clear()
    root_conftest._session_reporters.append(shared_reporter)
    cfg_b = SimpleNamespace(
        rootpath=tmp_path,
        _selfheal_reporters=[plugin_only_reporter],
        _selfheal_reports_finalized=False,
        getoption=lambda name, default=None: True if name == "selfheal_enable" else default,
    )
    session_b = SimpleNamespace(config=cfg_b)
    plugin_mod.pytest_sessionfinish(session_b, 0)
    root_conftest.pytest_sessionfinish(session_b, 0)

    assert cfg_b._selfheal_reports_finalized is True
    assert len(calls) == 1
    assert calls[0][0] == ["#plugin-only"]
    assert root_conftest._session_reporters == []
