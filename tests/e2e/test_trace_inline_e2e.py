# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""端到端测试：现场内联 trace（需浏览器内核，-m e2e）。

验证 SceneCollector.capture() 对 `Scene.trace_path` 的真实落盘语义：
1. context.tracing 录制中（模拟 --selfheal-trace / browser.trace）→ capture 导出现场
   trace（inline-trace-*.zip，可 `playwright show-trace` 回放），
   并恢复录制（后续 capture 再次产出新现场文件）；
2. 未录制（模拟 --selfheal-no-trace）→ 不擅自启动录制，trace_path 保持占位 None（零副作用）。
"""

import contextlib
from pathlib import Path

import pytest

from selfheal.collect.collector import SceneCollector
from tests.e2e.pages.demo_page import DemoPage

pytestmark = pytest.mark.e2e


def _reset_tracing(context) -> None:
    """清除可能的外层录制（全量运行带 --selfheal-trace 时 conftest 已 start，本用例
    需在受控录制状态下验证语义）；未录制时 stop 抛错被吞（幂等，二次 start 不炸）。"""
    with contextlib.suppress(Exception):
        context.tracing.stop()


def test_inline_trace_saved_when_recording(page, context, tmp_path):
    """录制中：capture() 产出真实落盘的现场 trace 文件（输出到 tmp_path，不污染仓库）。"""
    _reset_tracing(context)
    context.tracing.start(screenshots=True, snapshots=True)  # 模拟外层 --selfheal-trace
    demo = DemoPage(page)
    demo.open()
    collector = SceneCollector(page, trace_dir=str(tmp_path))
    try:
        scene = collector.capture()
    finally:
        collector.close()
    assert scene.trace_path is not None
    path = Path(scene.trace_path)
    assert path.exists()  # stop 同步完成，zip 已落盘
    assert path.parent == tmp_path
    assert path.name.startswith("inline-trace-")
    assert path.name.endswith(".zip")


def test_inline_trace_repeats_after_restore(page, context, tmp_path):
    """恢复录制后再次采集 → 产出新的现场 trace 文件（两段各自独立、互不覆盖）。"""
    _reset_tracing(context)
    context.tracing.start(screenshots=True, snapshots=True)
    demo = DemoPage(page)
    demo.open()
    collector = SceneCollector(page, trace_dir=str(tmp_path))
    try:
        first = collector.capture().trace_path
        second = collector.capture().trace_path  # stop→start 后再次导出
    finally:
        collector.close()
    assert first and second
    assert Path(first).exists() and Path(second).exists()
    assert Path(first).parent == tmp_path and Path(second).parent == tmp_path
    assert first != second  # uuid 命名：不覆盖前一段


def test_inline_trace_absent_when_not_recording(page, context, tmp_path):
    """未录制：capture() 不擅自启动录制，trace_path 保持占位 None。"""
    _reset_tracing(context)  # 全量运行带 --selfheal-trace 时先停掉外层录制
    demo = DemoPage(page)
    demo.open()
    collector = SceneCollector(page, trace_dir=str(tmp_path))
    try:
        scene = collector.capture()
    finally:
        collector.close()
    assert scene.trace_path is None
