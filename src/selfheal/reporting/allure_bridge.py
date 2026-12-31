# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""Allure 报告桥 —— 环境页 / 标签组织 / 证据附件的唯一接触点。

设计（沿用 D5 的零侵入精神）：
- 核心代码与 Allure 的**唯一**依赖检测点：模块顶部一次性探测 `_HAS_ALLURE`，
  未安装 allure-pytest 时全部 API 降级为安全 no-op，调用方（conftest / hooks）
  无需各自 try-import allure。
- write_environment：`--alluredir` 启用时写 environment.properties（报告环境页）。
- feature_label_for / apply_dynamic_labels：pytest marker → allure 标签映射
  （优先级 booking > healing > e2e > unit，多 marker 只取最高一个，避免标签爆炸）。
- attach_json / attach_file：best-effort 证据附件（自愈记录 / Playwright trace）；
  attach_file 的 type_name 走 `ATTACHMENT_TYPE_NAMES` 白名单（或直接传常量），
  拼错显式 warning + False，不再静默丢附件。

Allure 标签使用 **dynamic API**（须在测试上下文中调用，见 conftest autouse fixture）：
allure.label 的 hook 机制在收集期无 item 上下文，dynamic 在 setup 期生效（实测确认）。
"""

from __future__ import annotations

import json
import logging
import os
import platform
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_args

if TYPE_CHECKING:  # 仅类型检查，避免运行期依赖
    from selfheal.config import Settings

logger = logging.getLogger(__name__)

try:  # 一次性探测：未装 allure-pytest 时全部 API 为 no-op（[dev] extra 会安装）
    import allure

    _HAS_ALLURE = True
except ImportError:  # pragma: no cover - 无 allure 环境（降级为纯 HTML 看板）
    _HAS_ALLURE = False

# 合法附件类型白名单（与各受支持 allure 版本的 AttachmentType 交集对应）。
# 单一事实源：Literal 供类型检查 / IDE 补全，ATTACHMENT_TYPE_NAMES 供运行期校验。
# 注：allure-python 2.17.0 移除了通用 OGG（拆分为 OGA/OGV），此处不收录以兼容 >=2.13 与 2.17+。
AttachmentTypeName = Literal[
    "BMP",
    "CSV",
    "GIF",
    "HTML",
    "JPG",
    "JSON",
    "MP4",
    "PCAP",
    "PDF",
    "PNG",
    "SVG",
    "TEXT",
    "TIFF",
    "TSV",
    "URI_LIST",
    "WEBM",
    "XML",
    "YAML",
    "ZIP",
]
ATTACHMENT_TYPE_NAMES: tuple[str, ...] = get_args(AttachmentTypeName)

# marker → feature 映射；优先级从高到低（多 marker 只取最高，避免标签爆炸）
_FEATURE_PRIORITY: tuple[str, ...] = ("booking", "healing", "e2e", "unit")
_FEATURE_BY_MARKER: dict[str, str] = {
    "booking": "票多星票务平台",  # 被测系统用例（被测系统维度优先于能力维度）
    "healing": "AI 自愈",
    "e2e": "端到端",
    "unit": "单元测试",
}


def feature_label_for(item: Any) -> str | None:
    """按优先级（booking > healing > e2e > unit）返回该测试的唯一 feature 名；无匹配返回 None。"""
    markers = {marker.name for marker in item.iter_markers()}
    for name in _FEATURE_PRIORITY:
        if name in markers:
            return _FEATURE_BY_MARKER[name]
    return None


def apply_dynamic_labels(node: Any) -> bool:
    """给当前测试动态打 Allure 标签（epic + feature）。

    须在测试上下文中调用（conftest autouse fixture 内）；无 allure / 无匹配
    marker → False（零影响）。
    """
    if not _HAS_ALLURE:
        return False
    feature = feature_label_for(node)
    if feature is None:
        return False
    allure.dynamic.epic("AutoAiSelfHeal")
    allure.dynamic.feature(feature)
    return True


def _escape_properties_value(value: Any) -> str:
    """转义 Java .properties 值中的反斜杠与换行符，防破坏属性文件结构。"""
    return str(value).replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")


def write_environment(
    results_dir: str | os.PathLike | None,
    settings: Settings,
    trace_enabled: bool | None = None,
) -> bool:
    """写 environment.properties（Allure 报告环境页数据源）。

    `--alluredir` 未启用（results_dir 为空）或无 allure → False；写失败不抛
    （best-effort，仅记 warning）。须在测试会话**结束后**写：allure-pytest 不会清理
    既有 results 目录，晚写不丢。

    trace_enabled：`Browser.Trace` 应记录**实际生效值**，而实际生效值由
    `tests/conftest.py` 的 `context` fixture 决定（CLI `--selfheal-trace/--selfheal-no-trace`
    优先于 `settings.browser.trace`）。**调用方应传实际生效值**（如 pytest_sessionfinish
    里的 trace 决策），不传（None）则回落到配置值 `settings.browser.trace`（兼容既有调用点）。
    """
    if not results_dir or not _HAS_ALLURE:
        return False
    effective_trace = settings.browser.trace if trace_enabled is None else trace_enabled
    try:
        directory = Path(results_dir)
        directory.mkdir(parents=True, exist_ok=True)
        entries = [
            ("Python", sys.version.split()[0]),
            ("Platform", platform.platform()),
            ("Browser.Channel", settings.browser.channel),
            ("Browser.Trace", effective_trace),
            ("Healing.Enabled", settings.healing.enabled),
            ("Healing.ConfidenceThreshold", settings.healing.confidence_threshold),
            ("Healing.EarlyAcceptThreshold", settings.healing.early_accept_threshold),
            ("CI", "true" if os.getenv("CI") else "false"),
            ("Git.Commit", os.getenv("GITHUB_SHA", "local")),
        ]
        lines = [f"{key}={_escape_properties_value(val)}" for key, val in entries]
        (directory / "environment.properties").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return True
    except Exception:  # noqa: BLE001 - 环境页失败不影响测试
        # 不静默——环境页缺失在 CI 日志中要可见，但绝不打断测试
        logger.warning("Allure 环境页写入失败（报告缺环境信息，测试不受影响）", exc_info=True)
        return False


def attach_json(payload: dict, name: str = "附件") -> bool:
    """JSON 证据附件（best-effort：无 allure / 附着失败 → False，不抛）。"""
    if not _HAS_ALLURE:
        return False
    try:
        allure.attach(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            name=name,
            attachment_type=allure.attachment_type.JSON,
        )
        return True
    except Exception:  # noqa: BLE001 - 附件失败不影响测试
        logger.warning("自愈记录 JSON 附件失败（证据缺失，测试不受影响）", exc_info=True)
        return False


def attach_file(path: str | os.PathLike, name: str, type_name: AttachmentTypeName = "ZIP") -> bool:
    """文件证据附件（trace zip 等；best-effort：无 allure / 文件缺失 / 失败 → False）。

    type_name：只接受 `ATTACHMENT_TYPE_NAMES` 白名单里的类型名，或直接传
    `allure.attachment_type.<NAME>` 常量。此前是 `str` + `getattr`——拼错（如 "ZIPP"）
    会被 `getattr` 的 AttributeError 吞进 except，静默返回 False（附件静默丢失）。

    非法类型的处理选择 **warning + False**（而不是抛错），理由：
    - 本函数是报告层 best-effort 证据附件，调用点在 fixture teardown / 采集流程里；
      抛错会把"附件没贴上"升级成"用例失败"，违反零侵入与"附件失败不影响测试"
      的既有契约；
    - "不静默"由两条兜住：静态层 `Literal` 让 IDE / 类型检查直接标红拼写错误，
      运行期再显式 warning 一次（含可选值清单），日志里能直接看到是哪个附件丢了。
    """
    if isinstance(type_name, str) and type_name not in ATTACHMENT_TYPE_NAMES:
        # 白名单校验放在最前：即使当前环境没装 allure，拼写错误也要显式告警而非静默 False
        logger.warning(
            "未知附件类型 %r（可选：%s）→ 跳过附件 %s",
            type_name,
            "/".join(ATTACHMENT_TYPE_NAMES),
            path,
        )
        return False
    if not _HAS_ALLURE or not os.path.isfile(path):
        return False
    attachment_type = (
        getattr(allure.attachment_type, type_name, None)
        if isinstance(type_name, str)
        else type_name  # 常量形式（allure.attachment_type.ZIP）原样使用
    )
    if attachment_type is None:
        # 白名单里有、但当前 allure 版本没有该成员（版本漂移）——同样不静默
        logger.warning("当前 allure 无附件类型 %r（版本漂移？）→ 跳过附件 %s", type_name, path)
        return False
    try:
        allure.attach.file(
            str(path),
            name=name,
            attachment_type=attachment_type,
        )
        return True
    except Exception:  # noqa: BLE001 - 附件失败不影响测试
        logger.warning("文件证据附件失败：%s（测试不受影响）", path, exc_info=True)
        return False
