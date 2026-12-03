# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""单元测试：耗时基准脚本（benchmark_probe）。

覆盖：
- `--skip-run` 真的能用缓存重渲染（早期 docstring 承诺但实现永远 exit 1）；
- 缓存**不跨口径复用**（单条 vs `--full` 的固定开销占比不同，混用会得出假对比）；
- 命令组装带 `--basetemp`（Windows 上 pytest 清理默认临时目录可能 PermissionError，
  会让全绿的基准被误判成"用例失败"）；
- `--full` 口径排除 ab（否则多收 20 条 A/B 用例，"唯一变量"前提破坏）。
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import benchmark_probe  # noqa: E402

pytestmark = pytest.mark.unit


def test_skip_run_uses_cache(monkeypatch, tmp_path):
    """`--skip-run` 读缓存重渲染，不再"永远 exit 1"。"""
    cache = tmp_path / "cache.json"
    out = tmp_path / "report.md"
    monkeypatch.setattr(benchmark_probe, "CACHE", cache)
    cache.write_text(
        json.dumps({"full": False, "results": {"probe_off": 30.0, "probe_on": 6.0}}),
        encoding="utf-8",
    )
    assert benchmark_probe.main(["--skip-run", "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "30.00s" in text and "6.00s" in text
    assert "-80%" in text  # 降幅由缓存值算出（(1 - 6/30) * 100）


def test_skip_run_without_cache_fails_loudly(monkeypatch, tmp_path, capsys):
    """没有缓存时必须明确报错退出（不伪造结果）。"""
    monkeypatch.setattr(benchmark_probe, "CACHE", tmp_path / "missing.json")
    assert benchmark_probe.main(["--skip-run"]) == 1
    assert "缓存缺失" in capsys.readouterr().err


def test_cache_is_not_reused_across_scopes(monkeypatch, tmp_path):
    """单条口径的缓存不得被 `--full` 复用（两种口径不可换算）。"""
    cache = tmp_path / "cache.json"
    monkeypatch.setattr(benchmark_probe, "CACHE", cache)
    cache.write_text(json.dumps({"full": False, "results": {"probe_off": 30.0}}), encoding="utf-8")
    assert benchmark_probe.load_cache(full=False) == {"probe_off": 30.0}
    assert benchmark_probe.load_cache(full=True) is None


def test_cache_roundtrip(monkeypatch, tmp_path):
    cache = tmp_path / "cache.json"
    monkeypatch.setattr(benchmark_probe, "CACHE", cache)
    benchmark_probe.save_cache({"probe_off": 1.5, "probe_on": 0.5}, full=True)
    assert benchmark_probe.load_cache(full=True) == {"probe_off": 1.5, "probe_on": 0.5}


def test_corrupt_cache_is_ignored(monkeypatch, tmp_path):
    cache = tmp_path / "cache.json"
    monkeypatch.setattr(benchmark_probe, "CACHE", cache)
    cache.write_text("{not json", encoding="utf-8")
    assert benchmark_probe.load_cache(full=False) is None


def test_build_cmd_pins_basetemp():
    """命令带 `--basetemp`：Windows 上默认临时目录清理失败会让全绿 exit 1。"""
    joined = " ".join(benchmark_probe.build_cmd())
    assert "--basetemp=" in joined
    assert "selfheal-probe-benchmark" in joined


def test_build_cmd_full_scope_excludes_ab_and_live():
    """`--full` 口径必须排除 booking / live / ab。

    早期证据文件写的 `-m "e2e and not booking and not live"` 会多收 20 条 A/B 用例
    （实测 42 条 vs 22 条），"唯一变量 = probe 开关"的前提被破坏。
    """
    joined = " ".join(benchmark_probe.build_cmd(None))
    assert "not booking" in joined and "not live" in joined and "not ab" in joined
