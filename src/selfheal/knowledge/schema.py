# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""知识库数据模型。

`PopupFeature` 的定义位于中立契约层 `selfheal.contracts`（D19 分层倒置修复）：它的产出方是
engine 层的 `popup_guard`，持久化方是 knowledge 层——DTO 留在 knowledge 会让 engine
反向依赖 knowledge（分层倒置）。本模块保留 re-export，
`from selfheal.knowledge.schema import PopupFeature` 继续可用（零破坏）。
"""

from __future__ import annotations

from dataclasses import dataclass

from selfheal.contracts import PopupFeature

__all__ = ["CaseRef", "PopupFeature", "RepairCase", "RepairQuery"]


@dataclass
class RepairCase:
    """一条修复案例：原定位器 -> 新定位器。

    语义化扩展字段：
    - page_fingerprint: URL 路径 + 关键 DOM 结构哈希（页面隔离，防跨页误修复）。
    - repair_key: md5(page_fingerprint + 标签路径)，L1 精确命中键（确定性哈希）。
    - semantic_text: 写入时元素**自身**的语义字段（文本 + aria-label 等），L3 身份护栏用。
      刻意不存兄弟文本/标签路径：那是结构信号（由 repair_key 承担），混进语义身份比对会把
      "同页不同元素"误判成同一个（详见 `dom/extractor.ElementContext.semantic_text`）。
    - embedding / embedding_version: 本地向量（BLOB）与版本（迁移用）。
    - hit_count / last_hit_at: 命中次数与时间（热度与衰减）。
    - is_verified: 人工确认标记（防误修复自命中）。
    - created_at: 创建时间（新鲜度特权）。
    - fail_count / last_fail_at: 复用失败计数与最近失败时间（阶段 3 保守负反馈与衰减）。
    - locator_kind: 原定位器写法（阶段 1 DTO，阶段 3 随 1→2 迁移正式落库）。
    """

    original_selector: str
    new_selector: str
    strategy: str  # heuristic / semantic / visual / knowledge
    confidence: float
    page_url: str
    dom_fingerprint: str | None = None  # 旧相似度指纹（保留兼容）
    page_fingerprint: str | None = None
    repair_key: str | None = None
    semantic_text: str | None = None
    embedding: bytes | None = None
    embedding_version: str | None = None
    hit_count: int = 0
    last_hit_at: str | None = None
    is_verified: bool = False
    created_at: str | None = None
    fail_count: int = 0
    last_fail_at: str | None = None
    locator_kind: str = "css"
    frame_chain: str = ""


@dataclass(frozen=True)
class CaseRef:
    """知识库单条修复案例的唯一引用（对齐 upsert 4 列唯一键，覆盖 repair_key 为 None 的 legacy 行）。"""

    original_selector: str
    new_selector: str
    dom_fingerprint: str | None = None
    repair_key: str | None = None
    frame_chain: str = ""

    @classmethod
    def from_case(cls, case: RepairCase) -> CaseRef:
        return cls(
            original_selector=case.original_selector,
            new_selector=case.new_selector,
            dom_fingerprint=case.dom_fingerprint or None,
            repair_key=case.repair_key,
            frame_chain=case.frame_chain or "",
        )


@dataclass(frozen=True)
class RepairQuery:
    """一次修复案例检索请求（统一检索入口）。

    repair_key 提供时优先 L1 精确命中；未提供或未命中则按 original_selector + dom_fingerprint
    旧式检索。置信度/缓存验证等编排决策保留在调用方（FixGenerator）。
    """

    original_selector: str
    dom_fingerprint: str | None = None
    repair_key: str | None = None
    frame_chain: str = ""
