# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 5 P2-2 单元测试：休眠式 pytest11 插件、零重导入子进程门禁、受控取证清理与兼容别名告警。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import selfheal.plugin as plugin_pkg
from selfheal.plugin.pytest_plugin import (
    cleanup_evidence_files,
    is_plugin_active,
    resolve_selfheal_cli,
)

pytestmark = pytest.mark.unit
pytest_plugins = ["pytester"]

# 休眠态下绝不允许被 selfheal.plugin.pytest_plugin 引入的重模块清单（排除标准库 sqlite3 防第三方插件误扰）
_FORBIDDEN_HEAVY_MODULES = (
    "playwright",
    "PIL",
    "libcst",
    "fastembed",
    "openai",
    "numpy",
    "bs4",
    "pydantic",
    "yaml",
    "selfheal.config",
    "selfheal.engine",
    "selfheal.collect",
    "selfheal.agent",
    "selfheal.knowledge",
    "selfheal.llm",
    "selfheal.reporting",
)


def _fake_config(**opts):
    return SimpleNamespace(getoption=lambda name, default=None: opts.get(name, default))


def test_resolve_cli_and_is_plugin_active_zero_io():
    """激活仅认 --selfheal 且 --selfheal-disable/--no-selfheal 最高优先；--selfheal-config 单独传入不激活。"""
    assert resolve_selfheal_cli(_fake_config()) == (None, None)
    assert is_plugin_active(_fake_config()) is False

    # 仅传 --selfheal-config 不激活（零文件 I/O，绝不触碰磁盘）
    assert is_plugin_active(_fake_config(selfheal_config="/nonexistent/never-read.yaml")) is False

    assert is_plugin_active(_fake_config(selfheal_enable=True)) is True
    assert is_plugin_active(_fake_config(selfheal_enable=True, selfheal_disable=True)) is False
    assert is_plugin_active(_fake_config(selfheal_enable=True, legacy_no_selfheal=True)) is False

    assert resolve_selfheal_cli(_fake_config(selfheal_trace=True)) == (None, True)
    assert resolve_selfheal_cli(_fake_config(selfheal_trace=True, selfheal_no_trace=True)) == (
        None,
        False,
    )
    assert resolve_selfheal_cli(_fake_config(legacy_trace_healing=True)) == (None, True)
    assert resolve_selfheal_cli(_fake_config(legacy_no_trace_healing=True)) == (None, False)


def test_cleanup_evidence_files_strict_regex_only(tmp_path):
    """清理严格匹配 ^ev-[0-9a-f]{12}-(before|after)\\.(webp|png|jpg)$，绝不误删用户文件。"""
    ev_dir = tmp_path / "evidence"
    ev_dir.mkdir()
    should_delete = [
        ev_dir / "ev-0123456789ab-before.webp",
        ev_dir / "ev-abcdef012345-after.png",
        ev_dir / "ev-deadbeef1234-before.jpg",
    ]
    should_keep = [
        ev_dir / "ev-custom.webp",
        ev_dir / "ev-0123456789ab-other.webp",
        ev_dir / "ev-short-before.webp",
        ev_dir / "ev-0123456789ab-before.txt",
        ev_dir / "notes.md",
    ]
    for f in [*should_delete, *should_keep]:
        f.write_bytes(b"data")
    sub = ev_dir / "ev-0123456789ab-before.webp.dir"
    sub.mkdir()

    removed = cleanup_evidence_files(ev_dir)
    assert removed == 3
    for f in should_delete:
        assert not f.exists()
    for f in should_keep:
        assert f.exists()
    assert sub.is_dir()


def test_plugin_package_pep562_lazy_exports():
    """selfheal.plugin 经 PEP 562 按需导出 HealingPage / HealingFrameLocator，未知属性抛 AttributeError。"""
    assert hasattr(plugin_pkg, "HealingPage")
    assert hasattr(plugin_pkg, "HealingFrameLocator")
    with pytest.raises(AttributeError):
        _ = plugin_pkg.NonExistentSymbol


def test_subprocess_pytest11_autodiscovery_and_dormant_zero_heavy_imports(pytester):
    """干净子进程验证：真实 pytest11 自动发现 + 休眠 --collect-only 零重模块进 sys.modules 与零产物。"""
    pytester.makeconftest(
        f"""
import sys

FORBIDDEN = {_FORBIDDEN_HEAVY_MODULES!r}

def pytest_sessionfinish(session, exitstatus):
    loaded = sorted(m for m in FORBIDDEN if m in sys.modules)
    has_plugin = session.config.pluginmanager.has_plugin("auto_ai_selfheal")
    print(f"SELFHEAL_HAS_PLUGIN={{has_plugin}}")
    print(f"SELFHEAL_HEAVY_LOADED={{loaded}}")
"""
    )
    pytester.makepyfile(
        test_plain="""
def test_ok():
    assert 1 + 1 == 2
"""
    )
    # -p no:playwright 仅排除第三方 pytest-playwright 自身在启动期导入 playwright，
    # auto_ai_selfheal 仍完全由真实 pytest11 entry_points 自动发现加载。
    result = pytester.runpytest_subprocess("--collect-only", "-s", "-p", "no:playwright")
    result.assert_outcomes()
    stdout = result.stdout.str()
    assert "SELFHEAL_HAS_PLUGIN=True" in stdout
    assert "SELFHEAL_HEAVY_LOADED=[]" in stdout
    assert not (pytester.path / ".cache").exists()
    assert not (pytester.path / "reports").exists()


def test_subprocess_dormant_run_zero_side_effects(pytester):
    """未传 --selfheal 运行普通测试：零重副作用，既有取证图与报告目录丝毫不动。"""
    ev_dir = pytester.path / "reports" / "evidence"
    ev_dir.mkdir(parents=True)
    existing_ev = ev_dir / "ev-0123456789ab-before.webp"
    existing_ev.write_bytes(b"keep-in-dormant")

    pytester.makepyfile(
        test_dormant="""
def test_pass():
    assert True
"""
    )
    result = pytester.runpytest_subprocess("-p", "no:playwright")
    result.assert_outcomes(passed=1)
    assert existing_ev.exists(), "休眠态下绝不允许清理任何取证图"
    assert not (pytester.path / ".cache").exists()
    assert not (pytester.path / "reports" / "dashboard.html").exists()


def test_subprocess_selfheal_active_cleanup_and_missing_config_usage_error(pytester):
    """传 --selfheal 激活：严格清理匹配正则的旧取证图并保留用户文件；--selfheal-config 缺失直接报 UsageError。"""
    ev_dir = pytester.path / "reports" / "evidence"
    ev_dir.mkdir(parents=True)
    stale = ev_dir / "ev-0123456789ab-before.webp"
    user_file = ev_dir / "ev-user-custom.webp"
    stale.write_bytes(b"stale")
    user_file.write_bytes(b"keep")

    pytester.makepyfile(
        test_active="""
def test_settings_active(selfheal_settings):
    assert selfheal_settings.healing.enabled is True
"""
    )
    res_ok = pytester.runpytest_subprocess("--selfheal", "-p", "no:playwright")
    res_ok.assert_outcomes(passed=1)
    assert not stale.exists(), "显式 --selfheal 会话应清理匹配的 ev-<12hex>-before.webp"
    assert user_file.exists(), "不得误删非规范命名的用户文件"

    # 激活态传入不存在的 --selfheal-config 必须抛 UsageError（退出码 4），绝不静默降级
    res_err = pytester.runpytest_subprocess(
        "--selfheal", "--selfheal-config", "does-not-exist.yaml", "-p", "no:playwright"
    )
    assert res_err.ret == pytest.ExitCode.USAGE_ERROR
    combined = res_err.stdout.str() + res_err.stderr.str()
    assert "--selfheal-config" in combined


def test_subprocess_legacy_cli_aliases_emit_deprecation_warning(pytester):
    """兼容别名 --no-selfheal / --trace-healing 保持可用并输出清晰 DeprecationWarning。"""
    pytester.makepyfile(
        test_legacy="""
def test_flags(request):
    assert request.config.getoption("selfheal") is False
    assert request.config.getoption("trace_healing") is True
"""
    )
    res = pytester.runpytest_subprocess(
        "--no-selfheal", "--trace-healing", "-W", "default", "-p", "no:playwright"
    )
    res.assert_outcomes(passed=1)
    combined = res.stdout.str() + res.stderr.str()
    assert "DeprecationWarning" in combined
    assert "--selfheal-disable" in combined
    assert "--selfheal-trace" in combined
