# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""置信度归一化层：跨策略置信度标定统一 / 按策略阈值。

背景：各策略产出的 confidence 语义不同，却曾共用全局阈值裁决（不可比的数被同一把尺子量）：

| 策略键        | 原始置信度来源                                        | 标尺语义                          |
| ------------- | ----------------------------------------------------- | --------------------------------- |
| heuristic     | 规则打分（强子串 0.85 起 / 词元封顶 0.8）              | 设计上即可信的"采纳概率"标尺      |
| semantic_l3   | 知识库向量余弦相似度（另有内置采纳规则 verified/fresh）| 相似度，非概率（有自身门槛）      |
| semantic_llm  | LLM 自报值                                            | 系统性偏高、跨模型不可比          |
| visual        | VLM 自报 × (0.4 + 0.6 × L2 融合分)（视觉段已交叉降权） | 已融合、接近采纳概率              |

设计方案：
- **可插拔校准注册表**：`CALIBRATORS[strategy_key] = fn(raw, shrink_self_reported)`，把原始输出
  映射到统一的"采纳概率"标尺；新增/替换校准只需登记，不改各路由点。
- **默认恒等（identity）**：未开启收缩时所有策略原样通过 → 缺省行为保持各策略原有置信度、
  零回归；收缩一律需显式开关（`healing.shrink_self_reported`），待真实模型校准数据沉淀后再启用调参。
- **收缩语义**：对自报型（semantic_llm）做保守收缩（raw²，经验性、单调、保 0/1 端点），
  缓解"LLM 自报虚高 → 虚高置信被直接采纳"；属经验映射，随真实数据标定后可替换。

所有策略必须在**产出 RepairCandidate 前**调用 calibrate()，使报告 / 知识库 / 裁决共用同一标尺。
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from selfheal.config import CalibrationConfig

# 各策略的置信度标尺键（策略产出点、HealingRecord.calibration_key 与 offline_eval.py 共用，
# 与 _STRATEGY_REGISTRY 的粗粒度策略名职责分离：同一策略名可含多个段，如 semantic 拆为
# semantic_l25 / semantic_l3 / semantic_llm，knowledge 拆为 knowledge_l1 / knowledge_legacy）。
KEY_KNOWLEDGE_L1 = "knowledge_l1"
KEY_KNOWLEDGE_LEGACY = "knowledge_legacy"
KEY_HEURISTIC = "heuristic"
KEY_SEMANTIC_L25 = "semantic_l25"
KEY_SEMANTIC_L3 = "semantic_l3"
KEY_SEMANTIC_LLM = "semantic_llm"
KEY_VISUAL = "visual"

CALIBRATION_KEYS: frozenset[str] = frozenset(
    {
        KEY_KNOWLEDGE_L1,
        KEY_KNOWLEDGE_LEGACY,
        KEY_HEURISTIC,
        KEY_SEMANTIC_L25,
        KEY_SEMANTIC_L3,
        KEY_SEMANTIC_LLM,
        KEY_VISUAL,
    }
)

# 自报型策略键集合：LLM/VLM 自报置信度系统性偏高，收缩仅作用于这些键（L3 相似度非自报，不收缩）
_SELF_REPORTED = frozenset({KEY_SEMANTIC_LLM})

# 阶段 5：强依赖向量分布的策略键，校准分桶必须绑定非空 embedding_version
VECTOR_CALIBRATION_KEYS: frozenset[str] = frozenset({KEY_SEMANTIC_L25, KEY_SEMANTIC_L3})

# 粗粒度策略名 → 细粒度校准子键映射（用于判定下游策略链是否持有已校准桶）
STRATEGY_TO_CAL_KEYS: dict[str, tuple[str, ...]] = {
    "heuristic": (KEY_HEURISTIC,),
    "semantic": (KEY_SEMANTIC_L25, KEY_SEMANTIC_L3, KEY_SEMANTIC_LLM),
    "visual": (KEY_VISUAL,),
    "knowledge": (KEY_KNOWLEDGE_L1, KEY_KNOWLEDGE_LEGACY),
}

# 阶段 5 防过拟合门槛：<50 样本的桶一律按未校准处理
MIN_CALIBRATED_SAMPLES = 50


def _identity(raw: float, shrink_self_reported: bool = False) -> float:
    """恒等映射（默认）：原样返回，保证缺省行为不变。"""
    return round(raw, 3)


def _shrink(raw: float, shrink_self_reported: bool = False) -> float:
    """自报置信度保守收缩：raw²（幂收缩，单调、保 0/1 端点）。

    例：0.9→0.81、0.8→0.64、0.75→0.5625——高自报被实质压缩，低置信更快跌破接受阈值。
    经验性映射：待真实模型校准数据沉淀后应替换为数据标定函数。
    """
    if not shrink_self_reported:
        return round(raw, 3)
    return round(raw * raw, 3)


# 校准注册表：strategy_key → (raw, shrink_self_reported) -> effective confidence。
# 可插拔扩展点：新策略 / 数据标定后在此登记或替换，路由点无需改动。
CALIBRATORS: dict[str, Callable[[float, bool], float]] = {
    KEY_HEURISTIC: _identity,  # 规则打分，设计上即可信（标尺契约见模块 docstring）
    KEY_SEMANTIC_L25: _identity,  # 零样本语义向量余弦相似度（L2.5，待阶段 5 分桶校准）
    KEY_SEMANTIC_L3: _identity,  # 余弦相似度，相似度标尺；采纳另有 semantic._accept 内置门槛
    KEY_SEMANTIC_LLM: _shrink,  # LLM 自报：可选保守收缩（shrink_self_reported 开启时生效）
    KEY_VISUAL: _identity,  # 已含视觉段的 L2 融合降权，视为采纳概率标尺（不二次收缩防双重惩罚）
}


def calibrate(strategy_key: str, raw: float, *, shrink_self_reported: bool = False) -> float:
    """把策略原始置信度映射到统一采纳标尺（归一化出口）。

    所有策略产出 RepairCandidate 前必须调用：报告 / 知识库 / 裁决共用 effective 值。
    未知策略键按恒等处理并保持值域（防御：新策略忘登记不改变行为，而非抛异常）。
    raw 必须为 [0, 1] 内数值（调用方策略已做护栏校验）；越界按原值返回并保留 round 精度。
    """
    if not isinstance(raw, (int, float)) or isinstance(raw, bool) or not math.isfinite(float(raw)):
        return 0.0
    fn = CALIBRATORS.get(strategy_key, _identity)
    effective = fn(raw, shrink_self_reported)
    # 防御值域漂移：收缩/校准实现不得把有效置信度推出 [0, 1]（如出现则钳制，不静默吞掉）
    if not (0.0 <= effective <= 1.0):
        effective = min(max(effective, 0.0), 1.0)
    return round(effective, 3)


def _logit(prob: float) -> float:
    p = min(max(float(prob), 1e-4), 1.0 - 1e-4)
    return math.log(p / (1.0 - p))


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


def _isotonic_interp(x: float, xs: Sequence[float], ys: Sequence[float]) -> float:
    """严格递增拐点分段线性插值，自然钳位至 [ys[0], ys[-1]]（与 np.interp 逐值等价）。"""
    if not xs or len(xs) != len(ys):
        return x
    if x <= xs[0]:
        return float(ys[0])
    if x >= xs[-1]:
        return float(ys[-1])
    hi = bisect.bisect_right(xs, x)
    lo = hi - 1
    x0, x1 = xs[lo], xs[hi]
    y0, y1 = ys[lo], ys[hi]
    if x1 <= x0:
        return float(y1)
    ratio = (x - x0) / (x1 - x0)
    return float(y0 + ratio * (y1 - y0))


def calibration_bucket_key(calibration_key: str, embedding_version: str = "") -> str:
    """构造分桶查询键：向量策略强制绑定非空 embedding_version（空版本返回 '' 永不串桶）。"""
    key = (calibration_key or "").strip()
    if not key:
        return ""
    if key in VECTOR_CALIBRATION_KEYS:
        ver = (embedding_version or "").strip()
        return f"{key}@{ver}" if ver else ""
    return key


def is_bucket_calibrated(
    calibration_key: str,
    cal_cfg: CalibrationConfig | None,
    *,
    embedding_version: str = "",
) -> bool:
    """判定指定 `(calibration_key, embedding_version)` 是否具备有效（>=50 样本）已校准桶。"""
    if cal_cfg is None or not cal_cfg.enabled:
        return False
    bkey = calibration_bucket_key(calibration_key, embedding_version)
    if not bkey:
        return False
    bucket = cal_cfg.buckets.get(bkey)
    return (
        bucket is not None
        and bucket.status == "calibrated"
        and bucket.sample_count >= MIN_CALIBRATED_SAMPLES
    )


def strategy_has_calibrated_bucket(
    strategy_name: str,
    cal_cfg: CalibrationConfig | None,
    *,
    embedding_version: str = "",
) -> bool:
    """判定某调度策略名（如 semantic 展开为 l25/l3/llm）是否至少持有一个有效已校准桶。"""
    if cal_cfg is None or not cal_cfg.enabled:
        return False
    keys = STRATEGY_TO_CAL_KEYS.get(strategy_name, (strategy_name,))
    return any(is_bucket_calibrated(k, cal_cfg, embedding_version=embedding_version) for k in keys)


def apply_bucket_calibration(
    calibration_key: str,
    raw: float,
    cal_cfg: CalibrationConfig | None,
    *,
    embedding_version: str = "",
) -> tuple[float, bool]:
    """按向量版本分桶将原始分映射为后验概率；返回 `(mapped_confidence, is_calibrated)`。

    - 未启用校准：`is_calibrated=False`，原样返回；
    - 启用但无匹配桶 / `status != "calibrated"` / `sample_count < 50`：走未校准降级通道，
      返回 `(min(raw, uncalibrated_prob_cap), False)`；
    - 匹配有效已校准桶：按 `temperature` / `platt` / `isotonic` / `identity` 映射并返回 `True`。
    """
    try:
        numeric = float(raw)
    except (TypeError, ValueError):
        return 0.0, False
    if not math.isfinite(numeric):
        return 0.0, False
    clamped = min(max(numeric, 0.0), 1.0)
    if cal_cfg is None or not cal_cfg.enabled:
        return round(clamped, 3), False
    bkey = calibration_bucket_key(calibration_key, embedding_version)
    bucket = cal_cfg.buckets.get(bkey) if bkey else None
    if (
        bucket is None
        or bucket.status != "calibrated"
        or bucket.sample_count < MIN_CALIBRATED_SAMPLES
    ):
        return round(min(clamped, cal_cfg.uncalibrated_prob_cap), 3), False
    if bucket.method == "temperature":
        prob = _sigmoid(_logit(clamped) / bucket.temperature)
    elif bucket.method == "platt":
        prob = _sigmoid(bucket.platt_a * _logit(clamped) + bucket.platt_b)
    elif bucket.method == "isotonic":
        prob = _isotonic_interp(clamped, bucket.iso_x, bucket.iso_y)
    else:
        prob = clamped
    prob = min(max(prob, 0.0), 1.0)
    return round(prob, 3), True
