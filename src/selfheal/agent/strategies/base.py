# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""修复策略抽象基类。"""

from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import Any

from selfheal.collect.collector import Scene


@dataclass
class RepairCandidate:
    selector: str
    confidence: float
    strategy: str
    # 阶段 3：知识库复用来源追踪（L3 命中时携 CaseRef 与 "l3"）
    reused_case: Any = None
    reused_source: str | None = None
    # 阶段 3：细粒度标尺/校准子键（如 semantic_l25 / semantic_l3 / semantic_llm）
    calibration_key: str | None = None
    # 阶段 5：保留原始分（防 uncalibrated_prob_cap 封顶后在持久化侧错杀）与已校准通道标记
    raw_confidence: float | None = None
    is_calibrated: bool = False


class RepairStrategy(abc.ABC):
    name: str = "base"

    @abc.abstractmethod
    def repair(
        self, scene: Scene, original_selector: str, description: str | None = None
    ) -> RepairCandidate | None:
        """基于现场产出一个修复候选；无法修复时返回 None。"""
