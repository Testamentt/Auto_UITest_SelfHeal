# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""阶段 2 离线结构化快照评测引擎与变异唯一性门禁（无网、无浏览器可运行）。

核心能力：
1. **结构化 Element 快照加载与变异门禁**：直接消费由浏览器 `_NATIVE_ATTRS_JS` 采集的
   `Element` 列表 JSON（保真运行时 `accessible_name` 与 `tag_path`）；提供 4 种精简变异算子
   （`rename_attr` / `drop_attr` / `set_text` / `wrap_tag_path`），并在写入/执行前强制校验
   `count_selector_matches(elements, expected_selector) == 1`。
2. **与在线 `FixGenerator` 同源的唯一性过滤**：对 `HeuristicStrategy` 与 `SemanticStrategy`
   产出的候选统一执行唯一性底线（`match_count == 1`）与策略阈值裁决，避免多命中候选（如列表项
   同名「删除」按钮）在离线评测中误判为命中。
3. **阶段 2 严格口径**：
   - `L1`：同路径精确命中 + 路径变异 miss 验证；
   - `L2`：标准样本召回率 + `cold_zero_shot` 启发式必败自检 100%；
   - `L2.5`：阶段 2 显式标 **`N/A (stage 3)`**（待阶段 3 启用 `fastembed` 后产出实测列）；
   - `L3-local`：前置硬断言 L1 miss 且 `page_fingerprint` 同桶，分列纯向量 Top-1 召回
     （`l3_retrieval_recall`）、叠加身份护栏与阈值后的自动采纳率（`l3_e2e_accept_recall`）
     与负样本误愈率（`l3_false_positive_rate`）；
   - `L4`：显式标 **`N/A (offline)`**。
4. **快照采集入口（`--capture-snapshots`）**：仅维护者更新归档快照时启动 Chromium 刷新
   `tests/fixtures/eval/snapshots/*.json`。

用法：
    python scripts/offline_eval.py
    python scripts/offline_eval.py --archive docs/evidence/offline-baseline-v1-ngram.md
    python scripts/offline_eval.py --capture-snapshots
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import json
import logging
import os
import re
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from selfheal.agent.confidence import (  # noqa: E402
    KEY_HEURISTIC,
    KEY_SEMANTIC_L3,
    KEY_SEMANTIC_L25,
)
from selfheal.agent.strategies.heuristic import (  # noqa: E402
    HeuristicStrategy,
    _score,
    _tokenize,
)
from selfheal.agent.strategies.semantic import L3_MIN_SIM, SemanticStrategy  # noqa: E402
from selfheal.collect.collector import Scene  # noqa: E402
from selfheal.config import Settings, ZeroShotSemanticConfig  # noqa: E402
from selfheal.dom import (  # noqa: E402
    Element,
    ElementContext,
    build_stable_selector,
    compute_page_fingerprint,
    compute_repair_key,
    deserialize_elements,
    dom_fingerprint_from_elements,
)
from selfheal.knowledge.schema import RepairCase, RepairQuery  # noqa: E402
from selfheal.knowledge.store import KnowledgeStore  # noqa: E402
from selfheal.llm.embedding import (  # noqa: E402
    EmbeddingClient,
    comparable_embedding,
    get_embedding_for_settings,
)

DEFAULT_SNAPSHOTS_DIR = ROOT / "tests" / "fixtures" / "eval" / "snapshots"
DEFAULT_DATASET_PATH = ROOT / "tests" / "fixtures" / "eval" / "cases.jsonl"
DEFAULT_OUT_DIR = ROOT / "reports" / "offline-eval"

# 本地离线快照采集清单：(snapshot_id, 相对页面路径)
SNAPSHOT_TARGETS: tuple[tuple[str, str], ...] = (
    ("demo_page_v1", "tests/e2e/pages/demo_page.html"),
    ("popup_page_v1", "tests/e2e/pages/popup_page.html"),
    ("stage1_semantic_v1", "tests/e2e/pages/stage1_semantic_page.html"),
    ("benchmark_challenge_v1", "tests/e2e/pages/benchmark_challenge_page.html"),
)

# 允许的 4 种精简变异算子（阶段 2 收口，无死代码算子）
ALLOWED_MUTATION_OPS = frozenset({"rename_attr", "drop_attr", "set_text", "wrap_tag_path"})

_QUOTED_TEXT_RE = re.compile(r'^text\s*=\s*(?:"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\')$')
_UNQUOTED_TEXT_RE = re.compile(r"^text\s*=\s*(.+)$")
_TAG_ID_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9_-]*)?#([A-Za-z0-9_.:-]+)$")
_TAG_ATTRS_RE = re.compile(
    r'^([a-zA-Z][a-zA-Z0-9_-]*)?((?:\[[a-zA-Z_][a-zA-Z0-9_:-]*=(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')\])+)$'
)
_SINGLE_ATTR_RE = re.compile(
    r'\[([a-zA-Z_][a-zA-Z0-9_:-]*)=(?:"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\')\]'
)


def _fold_ws(text: str) -> str:
    """折叠连续空白（对齐 Playwright text 匹配空白归一语义）。"""
    return " ".join((text or "").split())


def _unescape_quoted(raw: str) -> str:
    """反转义引号字面量中的 `\"`、`\'` 与 `\\`。"""
    return raw.replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\")


def element_matches_selector(el: Element, selector: str) -> bool:
    """判断单个结构化 Element 是否命中稳定/属性/文本选择器。

    覆盖 `selector_builder.py` 全模板及常见属性组合：
    - 带引号 `text="..."` / `text='...'`：Playwright 精确匹配（折叠空白、区分大小写）；
    - 无引号 `text=foo`：Playwright 包含匹配（折叠空白、大小写不敏感）；
    - `[tag]#id`：`#submit-btn`、`button#submit-btn`；
    - `[tag][attr="val"]...`：`[data-testid="..."]`、`[id="..."]`、`[aria-label="..."]`、
      `tag[name="..."]`、`input[placeholder="..."]`、`[title="..."]` 等任意单/多属性组合；
    - 其余形态回退 `build_stable_selector(el) == selector`。
    """
    sel = (selector or "").strip()
    if not sel:
        return False

    if m := _QUOTED_TEXT_RE.fullmatch(sel):
        raw = m.group(1) if m.group(1) is not None else m.group(2)
        return _fold_ws(el.field("text")) == _fold_ws(_unescape_quoted(raw))

    if m := _UNQUOTED_TEXT_RE.fullmatch(sel):
        needle = _fold_ws(m.group(1)).lower()
        return bool(needle) and needle in _fold_ws(el.field("text")).lower()

    if m := _TAG_ID_RE.fullmatch(sel):
        tag, target_id = m.group(1), m.group(2)
        if tag and el.tag != tag.lower():
            return False
        return el.attr("id") == target_id

    if m := _TAG_ATTRS_RE.fullmatch(sel):
        tag, attrs_blob = m.group(1), m.group(2)
        if tag and el.tag != tag.lower():
            return False
        for attr_m in _SINGLE_ATTR_RE.finditer(attrs_blob):
            attr_name = attr_m.group(1)
            raw_val = attr_m.group(2) if attr_m.group(2) is not None else attr_m.group(3)
            if el.attr(attr_name) != _unescape_quoted(raw_val):
                return False
        return True

    return build_stable_selector(el) == sel


def count_selector_matches(elements: Sequence[Element], selector: str) -> int:
    """统计结构化 Element 列表中命中给定选择器的元素数量。"""
    return sum(1 for el in elements if element_matches_selector(el, selector))


def _find_target_indices(rows: list[dict[str, Any]], mutation: Mapping[str, Any]) -> list[int]:
    """定位变异目标在快照行中的索引（支持 `index` 或 `target_selector`）。"""
    if "index" in mutation and mutation["index"] is not None:
        idx = int(mutation["index"])
        return [idx] if 0 <= idx < len(rows) else []
    target_sel = str(mutation.get("target_selector") or "").strip()
    if not target_sel:
        return []
    elements = deserialize_elements(rows)
    return [i for i, el in enumerate(elements) if element_matches_selector(el, target_sel)]


def apply_mutations(
    snapshot_rows: Sequence[Mapping[str, Any]],
    mutations: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """对快照元素深拷贝副本施加变异算子（仅支持 4 种规范算子）。"""
    rows = [copy.deepcopy(dict(row)) for row in snapshot_rows]
    for mutation in mutations:
        op = str(mutation.get("op") or "").strip()
        if op not in ALLOWED_MUTATION_OPS:
            raise ValueError(f"不支持的变异算子: {op!r}（仅支持 {sorted(ALLOWED_MUTATION_OPS)}）")
        indices = _find_target_indices(rows, mutation)
        if not indices:
            logger.warning(
                "变异算子未命中任何快照元素（op=%r, target_selector=%r, index=%r）",
                op,
                mutation.get("target_selector"),
                mutation.get("index"),
            )
        for idx in indices:
            row = rows[idx]
            attrs = dict(row.get("attrs") or {})
            if op == "rename_attr":
                attr = str(mutation["attr"])
                attrs[attr] = str(mutation["value"])
                row["attrs"] = attrs
            elif op == "drop_attr":
                attr = str(mutation["attr"])
                attrs.pop(attr, None)
                row["attrs"] = attrs
            elif op == "set_text":
                row["text"] = str(mutation.get("value") or "")
            elif op == "wrap_tag_path":
                wrapper = str(mutation.get("wrapper") or "div:nth-of-type(1)").strip()
                parts = [p for p in str(row.get("tag_path") or "").split(">") if p]
                if parts:
                    parts.insert(-1, wrapper)
                    row["tag_path"] = ">".join(parts[-8:])
                else:
                    row["tag_path"] = wrapper
    return rows


def validate_mutated_case(
    elements: Sequence[Element], expected_selector: str | None
) -> tuple[bool, int]:
    """强制变异唯一性门禁：正样本必须 `match_count == 1`，负样本（expected=None）直接放行。"""
    if expected_selector is None:
        return True, 0
    count = count_selector_matches(elements, expected_selector)
    return count == 1, count


def _resolve_query_tag_path(
    rows: Sequence[Mapping[str, Any]],
    elements: Sequence[Element],
    query_ctx: Mapping[str, Any],
) -> str:
    """读取样本查询 tag_path：支持显式写死或按 `tag_path_from_selector` 从当前快照动态抽取。"""
    explicit = str(query_ctx.get("tag_path") or "").strip()
    if explicit:
        return explicit
    ref_sel = str(query_ctx.get("tag_path_from_selector") or "").strip()
    if not ref_sel:
        return ""
    for row, el in zip(rows, elements, strict=False):
        if element_matches_selector(el, ref_sel):
            return str(row.get("tag_path") or "").strip()
    return ""


def _seed_knowledge_store(
    seed_specs: Sequence[Mapping[str, Any]],
    *,
    url: str,
    elements: Sequence[Element],
    snapshot_rows: Sequence[Mapping[str, Any]],
    embedding: EmbeddingClient,
) -> tuple[KnowledgeStore, list[RepairCase]]:
    """为离线单条样本构造独立内存知识库与预置案例。"""
    kb = KnowledgeStore()
    page_fp = compute_page_fingerprint(url, elements=elements)
    dom_fp = dom_fingerprint_from_elements(elements)
    seeded: list[RepairCase] = []
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    for spec in seed_specs:
        seed_tag_path = str(spec.get("tag_path") or "").strip()
        if not seed_tag_path and (ref_sel := str(spec.get("tag_path_from_selector") or "").strip()):
            snap_elements = deserialize_elements(snapshot_rows)
            for row, el in zip(snapshot_rows, snap_elements, strict=False):
                if element_matches_selector(el, ref_sel):
                    seed_tag_path = str(row.get("tag_path") or "").strip()
                    break
        repair_key = (
            compute_repair_key(page_fp, seed_tag_path)
            if seed_tag_path
            else str(spec.get("repair_key") or "")
        )
        sem_text = str(spec.get("semantic_text") or "").strip()
        emb_bytes = comparable_embedding(embedding, sem_text) if sem_text else None
        case = RepairCase(
            original_selector=str(spec.get("original_selector") or ""),
            new_selector=str(spec["new_selector"]),
            strategy=str(spec.get("strategy") or "heuristic"),
            confidence=float(spec.get("confidence", 0.9)),
            page_url=url,
            dom_fingerprint=dom_fp,
            page_fingerprint=page_fp,
            repair_key=repair_key or None,
            semantic_text=sem_text or None,
            embedding=emb_bytes,
            embedding_version=embedding.embedding_version if emb_bytes else None,
            is_verified=bool(spec.get("is_verified", True)),
            created_at=str(spec.get("created_at") or now_iso),
        )
        kb.add_repair(case)
        seeded.append(case)
    return kb, seeded


def _build_offline_embedding(
    embedding_method: str,
    *,
    model_name: str | None = None,
    cache_dir: str | None = None,
    local_files_only: bool = False,
) -> EmbeddingClient:
    """构建离线评测专用向量后端（fastembed 强制 allow_fallback=False，绝不静默退回 ngram）。"""
    if embedding_method not in ("ngram", "fastembed"):
        raise ValueError(
            f"不支持的 embedding_method: {embedding_method!r}（仅支持 ngram / fastembed）"
        )
    settings = Settings()
    settings.embedding.enabled = True
    settings.embedding.method = embedding_method
    if model_name:
        settings.embedding.model_name = model_name
    if cache_dir:
        settings.embedding.cache_dir = cache_dir
    if local_files_only:
        settings.embedding.local_files_only = True
    emb = get_embedding_for_settings(settings, allow_fallback=False)
    if emb is None:
        raise RuntimeError(f"无法初始化离线向量后端: {embedding_method!r}")
    return emb


def evaluate_offline_dataset(
    cases: Sequence[Mapping[str, Any]],
    snapshots: Mapping[str, Mapping[str, Any]],
    *,
    l2_threshold: float = 0.6,
    embedding_method: str = "ngram",
    embedding: EmbeddingClient | None = None,
    zero_shot_cfg: ZeroShotSemanticConfig | None = None,
    model_name: str | None = None,
    cache_dir: str | None = None,
    local_files_only: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """执行全量离线结构化快照评测（纯内存、无网、无浏览器）。"""
    active_embedding = (
        embedding
        if embedding is not None
        else _build_offline_embedding(
            embedding_method,
            model_name=model_name,
            cache_dir=cache_dir,
            local_files_only=local_files_only,
        )
    )
    active_method = (
        embedding_method
        if embedding is None
        else ("fastembed" if getattr(active_embedding, "is_semantic", False) else "ngram")
    )
    is_semantic = bool(getattr(active_embedding, "is_semantic", False))
    active_zs_cfg = zero_shot_cfg or ZeroShotSemanticConfig()
    heuristic = HeuristicStrategy()

    l25_section: Any = (
        {
            "standard_total": 0,
            "standard_hit": 0,
            "standard_false_positive": 0,
            "cold_total": 0,
            "cold_pos_total": 0,
            "cold_hit": 0,
            "cold_false_positive": 0,
            "cold_hit_ids": [],
            "cold_fp_ids": [],
            "min_sim": active_zs_cfg.min_sim,
            "min_margin": active_zs_cfg.min_margin,
        }
        if is_semantic and active_zs_cfg.enabled
        else "N/A (ngram)"
    )

    stats: dict[str, Any] = {
        "embedding_method": active_method,
        "embedding_version": active_embedding.embedding_version,
        "l2_threshold": l2_threshold,
        "total_cases": len(cases),
        "dropped_invalid_mutations": 0,
        "l1": {"pos_total": 0, "pos_hit": 0, "neg_total": 0, "neg_miss": 0, "false_positive": 0},
        "l2": {
            "standard_total": 0,
            "standard_hit": 0,
            "standard_false_positive": 0,
            "cold_total": 0,
            "cold_must_fail_passed": 0,
            "cold_failed_ids": [],
        },
        "l25": l25_section,
        "l3_local": {
            "pos_total": 0,
            "retrieval_hit": 0,
            "e2e_accept_hit": 0,
            "neg_total": 0,
            "pos_false_positive": 0,
            "neg_false_positive": 0,
            "false_positive": 0,
            "l1_miss_violations": [],
        },
        "l4": "N/A (offline)",
    }
    predictions: list[dict[str, Any]] = []

    for raw_case in cases:
        case_id = str(raw_case["case_id"])
        caliber = str(raw_case["caliber"])
        snap_id = str(raw_case["snapshot_id"])
        if snap_id not in snapshots:
            raise FileNotFoundError(
                f"样本 {case_id} 引用的快照不存在：{snap_id}（请检查快照目录或运行 --capture-snapshots）"
            )
        snapshot = snapshots[snap_id]
        url = str(snapshot["url"])
        base_rows = snapshot["elements"]
        mutations = raw_case.get("mutations") or []
        mutated_rows = apply_mutations(base_rows, mutations)
        elements = deserialize_elements(mutated_rows)
        expected = raw_case.get("expected_selector")

        valid, _match_cnt = validate_mutated_case(elements, expected)
        if not valid:
            stats["dropped_invalid_mutations"] += 1
            continue

        original_selector = str(raw_case["original_selector"])
        description = raw_case.get("description")
        scene = Scene(url=url, dom_snapshot=None, native_elements=elements)
        page_fp = compute_page_fingerprint(url, elements=elements)
        dom_fp = dom_fingerprint_from_elements(elements)

        def _offline_unique(sel: str, _els: Sequence[Element] = elements) -> bool:
            return count_selector_matches(_els, sel) == 1

        if caliber == "l1_exact":
            kb, _seeded = _seed_knowledge_store(
                raw_case.get("seed_cases") or [],
                url=url,
                elements=elements,
                snapshot_rows=base_rows,
                embedding=active_embedding,
            )
            q_tag_path = _resolve_query_tag_path(
                mutated_rows, elements, raw_case.get("query_context") or {}
            )
            repair_key = compute_repair_key(page_fp, q_tag_path) if q_tag_path else None
            # 仅按 repair_key 做 L1 精确键查验（不回退 legacy selector 匹配）
            hit_case = kb.find_by_repair_key(repair_key) if repair_key else None
            accepted_sel = (
                hit_case.new_selector
                if hit_case is not None and _offline_unique(hit_case.new_selector)
                else None
            )
            if expected is not None:
                stats["l1"]["pos_total"] += 1
                if accepted_sel == expected:
                    stats["l1"]["pos_hit"] += 1
                elif accepted_sel is not None:
                    stats["l1"]["false_positive"] += 1
            else:
                stats["l1"]["neg_total"] += 1
                if accepted_sel is None:
                    stats["l1"]["neg_miss"] += 1
                else:
                    stats["l1"]["false_positive"] += 1

        elif caliber in ("l2_standard", "cold_zero_shot"):
            cand = heuristic.repair(scene, original_selector, description)
            intent_tokens = _tokenize(original_selector) | _tokenize(description)
            all_scores = [_score(el, intent_tokens, description) for el in elements]
            max_raw = max(all_scores, default=0.0)
            cand_unique = cand is not None and _offline_unique(cand.selector)
            accepted = cand is not None and cand.confidence >= l2_threshold and cand_unique
            predicted_sel = cand.selector if accepted else None

            if caliber == "l2_standard":
                stats["l2"]["standard_total"] += 1
                if expected is not None and predicted_sel == expected:
                    stats["l2"]["standard_hit"] += 1
                elif predicted_sel is not None and predicted_sel != expected:
                    stats["l2"]["standard_false_positive"] += 1
            else:
                stats["l2"]["cold_total"] += 1
                allow_multi_reject = bool(raw_case.get("allow_multi_match_reject", False))
                must_fail_ok = (not accepted) if allow_multi_reject else (max_raw < l2_threshold)
                if must_fail_ok:
                    stats["l2"]["cold_must_fail_passed"] += 1
                else:
                    stats["l2"]["cold_failed_ids"].append(case_id)

            predictions.append(
                {
                    "sample_id": f"{case_id}::{KEY_HEURISTIC}",
                    "case_id": case_id,
                    "caliber": caliber,
                    "strategy": KEY_HEURISTIC,
                    "embedding_version": "",
                    "raw_confidence": round(cand.confidence if cand is not None else 0.0, 3),
                    "expected_selector": expected,
                    "predicted_selector": predicted_sel,
                    "human_label": None,
                    "labeled_at": None,
                    "source": "offline_eval",
                }
            )

            # 阶段 3：真实语义后端下复用生产 SemanticStrategy._zero_shot_semantic 评测 L2.5
            if isinstance(stats["l25"], dict):
                l25_strat = SemanticStrategy(
                    client=None,
                    knowledge=None,
                    embedding=active_embedding,
                    zero_shot_cfg=active_zs_cfg,
                    selector_validator=_offline_unique,
                )
                l25_cand = l25_strat._zero_shot_semantic(scene, original_selector, description)
                l25_pred = l25_cand.selector if l25_cand is not None else None
                if caliber == "l2_standard":
                    stats["l25"]["standard_total"] += 1
                    if expected is not None and l25_pred == expected:
                        stats["l25"]["standard_hit"] += 1
                    elif l25_pred is not None and l25_pred != expected:
                        stats["l25"]["standard_false_positive"] += 1
                else:
                    stats["l25"]["cold_total"] += 1
                    if expected is not None:
                        stats["l25"]["cold_pos_total"] += 1
                        if l25_pred == expected:
                            stats["l25"]["cold_hit"] += 1
                            stats["l25"]["cold_hit_ids"].append(case_id)
                        elif l25_pred is not None:
                            stats["l25"]["cold_false_positive"] += 1
                            stats["l25"]["cold_fp_ids"].append(case_id)
                    elif l25_pred is not None:
                        stats["l25"]["cold_false_positive"] += 1
                        stats["l25"]["cold_fp_ids"].append(case_id)

                predictions.append(
                    {
                        "sample_id": f"{case_id}::{KEY_SEMANTIC_L25}",
                        "case_id": case_id,
                        "caliber": caliber,
                        "strategy": KEY_SEMANTIC_L25,
                        "embedding_version": active_embedding.embedding_version,
                        "raw_confidence": round(
                            l25_cand.confidence if l25_cand is not None else 0.0, 3
                        ),
                        "expected_selector": expected,
                        "predicted_selector": l25_pred,
                        "human_label": None,
                        "labeled_at": None,
                        "source": "offline_eval",
                    }
                )

        elif caliber == "l3_drift":
            kb, seeded = _seed_knowledge_store(
                raw_case.get("seed_cases") or [],
                url=url,
                elements=elements,
                snapshot_rows=base_rows,
                embedding=active_embedding,
            )
            q_spec = raw_case.get("query_context") or {}
            q_tag_path = _resolve_query_tag_path(mutated_rows, elements, q_spec)
            q_ctx = ElementContext(
                text=str(q_spec.get("text") or ""),
                tag_path=q_tag_path,
                attrs=dict(q_spec.get("attrs") or {}),
                accessible_name=str(q_spec.get("accessible_name") or ""),
                source="snapshot",
            )
            # 口径 B 硬前置断言：L1 必 miss 且 page_fingerprint 必同桶
            repair_key = compute_repair_key(page_fp, q_tag_path) if q_tag_path else None
            l1_hits = kb.query(
                RepairQuery(
                    original_selector=original_selector,
                    dom_fingerprint=dom_fp,
                    repair_key=repair_key,
                )
            )
            same_bucket = bool(seeded) and all(c.page_fingerprint == page_fp for c in seeded)
            if l1_hits or not same_bucket:
                stats["l3_local"]["l1_miss_violations"].append(case_id)

            # 1) 纯向量 Top-1 检索召回（不含身份护栏，直接为 fastembed 提供对照）
            query_vec = comparable_embedding(active_embedding, q_ctx.semantic_text)
            raw_hits = (
                kb.find_semantic(
                    query_vec,
                    page_fp,
                    active_embedding.embedding_version,
                    k=1,
                    threshold=L3_MIN_SIM,
                )
                if query_vec is not None
                else []
            )
            raw_top_sel = raw_hits[0][0].new_selector if raw_hits else None
            raw_top_sim = float(raw_hits[0][1]) if raw_hits else 0.0

            # 2) 严格隔离评测 L3-local（关闭 L2.5 防其落入 L3 指标，注入离线唯一性校验）
            strat = SemanticStrategy(
                client=None,
                knowledge=kb,
                embedding=active_embedding,
                page_fingerprint=page_fp,
                element_context=q_ctx,
                zero_shot_cfg=ZeroShotSemanticConfig(enabled=False),
                selector_validator=_offline_unique,
            )
            cand = strat.repair(scene, original_selector, description)
            accepted_sel = cand.selector if cand is not None else None

            if expected is not None:
                stats["l3_local"]["pos_total"] += 1
                if raw_top_sel == expected:
                    stats["l3_local"]["retrieval_hit"] += 1
                if accepted_sel == expected:
                    stats["l3_local"]["e2e_accept_hit"] += 1
                elif accepted_sel is not None:
                    stats["l3_local"]["pos_false_positive"] += 1
                    stats["l3_local"]["false_positive"] += 1
            else:
                stats["l3_local"]["neg_total"] += 1
                if accepted_sel is not None:
                    stats["l3_local"]["neg_false_positive"] += 1
                    stats["l3_local"]["false_positive"] += 1

            predictions.append(
                {
                    "sample_id": f"{case_id}::{KEY_SEMANTIC_L3}",
                    "case_id": case_id,
                    "caliber": caliber,
                    "strategy": KEY_SEMANTIC_L3,
                    "embedding_version": active_embedding.embedding_version,
                    "raw_confidence": round(
                        cand.confidence if cand is not None else raw_top_sim, 3
                    ),
                    "expected_selector": expected,
                    "predicted_selector": accepted_sel,
                    "human_label": None,
                    "labeled_at": None,
                    "source": "offline_eval",
                }
            )
        else:
            raise ValueError(f"未知的样本 caliber: {caliber!r}（case_id={case_id}）")

    return stats, predictions


def _pct(num: int, den: int) -> str:
    return f"{num}/{den}（{num / den:.1%}）" if den else "0/0（N/A）"


def render_offline_report(
    stats: Mapping[str, Any],
    *,
    anchor_note: str | None = None,
) -> str:
    """将离线评测统计渲染为 Markdown 基线报告（符合阶段 2 唯一口径）。"""
    l1 = stats["l1"]
    l2 = stats["l2"]
    l25 = stats["l25"]
    l3 = stats["l3_local"]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    emb_method = stats.get("embedding_method", "ngram")
    repro_cmd = (
        f"python scripts/offline_eval.py --embedding {emb_method} "
        f"--out-dir reports/{'baseline-v2-fastembed' if emb_method == 'fastembed' else 'regression-stage3-ngram'}"
    )
    if isinstance(l25, dict):
        cold_neg = l25["cold_total"] - l25["cold_pos_total"]
        l25_row = (
            f"| `L2.5` | `l2_standard` + `cold_zero_shot` | "
            f"标准 {_pct(l25['standard_hit'], l25['standard_total'])}；"
            f"单目标冷启动 {_pct(l25['cold_hit'], l25['cold_pos_total'])}（另 {cold_neg} 条多命中负样本 `a3` 单独校验误愈） | "
            f"标准 {_pct(l25['standard_false_positive'], l25['standard_total'])}；"
            f"冷启动全集 {_pct(l25['cold_false_positive'], l25['cold_total'])} | "
            f"`min_sim={l25['min_sim']}`, `min_margin={l25['min_margin']}`；复用生产 `_zero_shot_semantic` + 唯一性校验 |"
        )
    else:
        l25_row = f"| `L2.5` | — | **{l25}** | **{l25}** | 仅在真实语义向量后端（`is_semantic=True`）启用 |"

    l3_neg_fp = l3.get("neg_false_positive", l3["false_positive"])
    l3_pos_fp = l3.get("pos_false_positive", 0)
    l3_fp_cell = (
        f"负样本误采纳 {_pct(l3_neg_fp, l3['neg_total'])}；正例误愈 {_pct(l3_pos_fp, l3['pos_total'])}"
        if l3_pos_fp > 0
        else f"负样本误采纳 {_pct(l3_neg_fp, l3['neg_total'])}"
    )

    lines = [
        "<!-- 本项目统一使用 UTF-8（无 BOM）编码。 -->",
        f"# 离线结构化快照基线报告（{stats['embedding_version']}）",
        "",
        f"> **生成日期**：{today} · **向量版本**：`{stats['embedding_version']}` · "
        f"**L2 阈值**：`{stats['l2_threshold']}`",
        "> **数据源**：`tests/fixtures/eval/snapshots/*.json` + `tests/fixtures/eval/cases.jsonl`"
        "（无网、无浏览器可复现）",
        f"> **复现命令**：`{repro_cmd}`",
        "",
        "## 核心指标汇总",
        "",
        "| 策略 | 适用口径桶 | 召回 / 通过率 | 误愈率 / 误采纳率 | 说明 |",
        "| :--- | :--- | :--- | :--- | :--- |",
        f"| `L1` | `l1_exact` | 正例 {_pct(l1['pos_hit'], l1['pos_total'])}；路径漂移 miss {_pct(l1['neg_miss'], l1['neg_total'])} | {_pct(l1['false_positive'], l1['pos_total'] + l1['neg_total'])} | `repair_key` 同路径命中 + 容器包裹失效验证 |",
        f"| `L2` | `l2_standard` + `cold_zero_shot` | 标准 {_pct(l2['standard_hit'], l2['standard_total'])}；必败自检 {_pct(l2['cold_must_fail_passed'], l2['cold_total'])} | {_pct(l2['standard_false_positive'], l2['standard_total'])} | 与在线 `FixGenerator` 同源执行唯一性（`match_count == 1`）过滤 |",
        l25_row,
        f"| `L3-local` | `l3_drift` | 纯向量 Top-1 {_pct(l3['retrieval_hit'], l3['pos_total'])}；叠加护栏自动采纳 {_pct(l3['e2e_accept_hit'], l3['pos_total'])} | {l3_fp_cell} | 前置硬断言 L1 miss 与同桶违规数：{len(l3['l1_miss_violations'])} |",
        "| `L4` | — | **N/A (offline)** | **N/A (offline)** | 视觉策略依赖渲染截图，由在线 E2E + 录放缓存评估 |",
        "",
        f"- 样本总数：{stats['total_cases']}；因唯一性门禁丢弃的无效变异数：{stats['dropped_invalid_mutations']}。",
        "",
        "## 离线快照适用范围与在线/离线相关性锚点",
        "",
        "- **适用范围**：本离线集直接保存浏览器运行 `_NATIVE_ATTRS_JS` 产出的结构化 `Element` 列表 JSON，"
        "完整覆盖 DOM 属性、W3C `accessible_name`、文本、L1/L3 指纹与向量打分；**不覆盖** CSS 可见性遮挡、"
        "动画时序、实时布局坐标与 VLM 像素渲染。",
        f"- **在线/离线相关性锚点**：{anchor_note or '由 `tests/e2e/test_stage2_eval_anchor_e2e.py` 拿仓库已归档 `tests/fixtures/eval/snapshots/*.json` 与实时 Chromium 同场景逐条比对 `HeuristicStrategy` 得分，断言 `max_abs_diff <= 1e-6` 且预测选择器 100% 一致。'}",
        "- **声明**：离线/录放基线仅衡量受控样本上的策略行为可复现性，不代表生产 SLA 或人工真值标签（`human_label`）。",
        "",
    ]
    return "\n".join(lines)


def _atomic_write_text(path: Path, content: str) -> None:
    """自动建父目录并通过同目录临时文件 + os.replace 原子落盘，防中断留下半写文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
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
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise


def load_snapshots(snapshots_dir: Path) -> dict[str, dict[str, Any]]:
    """读取目录下全部 `*.json` 结构化快照，按 `snapshot_id` 索引。"""
    if not snapshots_dir.exists() or not snapshots_dir.is_dir():
        raise FileNotFoundError(f"快照目录不存在: {snapshots_dir}")
    loaded: dict[str, dict[str, Any]] = {}
    for path in sorted(snapshots_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"快照文件 JSON 解析失败 ({path}): {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"快照文件顶层应为 JSON 对象 ({path})")
        snap_id = str(data.get("snapshot_id") or path.stem)
        loaded[snap_id] = data
    if not loaded:
        raise FileNotFoundError(f"快照目录下未找到任何 *.json 快照文件: {snapshots_dir}")
    return loaded


def load_cases(dataset_path: Path) -> list[dict[str, Any]]:
    """读取 JSONL 离线评测样本集。"""
    if not dataset_path.exists():
        raise FileNotFoundError(f"离线评测样本集不存在: {dataset_path}")
    cases: list[dict[str, Any]] = []
    for lineno, line in enumerate(dataset_path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            cases.append(json.loads(stripped))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{dataset_path}:{lineno} JSON 解析失败: {exc}") from exc
    return cases


def capture_snapshots_from_browser(snapshots_dir: Path = DEFAULT_SNAPSHOTS_DIR) -> list[Path]:
    """启动本地 Chromium，使用 `capture_native_snapshot` 采集归档 4 份本地页面快照。"""
    from playwright.sync_api import sync_playwright

    from selfheal.config import load_settings
    from selfheal.dom import capture_native_snapshot

    snapshots_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    captured_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    browser_cfg = load_settings().browser
    launch_kwargs: dict[str, Any] = {"headless": True}
    if browser_cfg.channel and browser_cfg.channel != "chromium":
        launch_kwargs["channel"] = browser_cfg.channel

    with sync_playwright() as p:
        browser = p.chromium.launch(**launch_kwargs)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            for snap_id, rel_html in SNAPSHOT_TARGETS:
                html_path = (ROOT / rel_html).resolve()
                page.goto(html_path.as_uri(), wait_until="domcontentloaded")
                elements = capture_native_snapshot(page)
                payload = {
                    "schema_version": 1,
                    "snapshot_id": snap_id,
                    "url": f"file:///{rel_html}",
                    "captured_at": captured_at,
                    "capture_source": "browser_native_js",
                    "elements": elements,
                }
                out_path = snapshots_dir / f"{snap_id}.json"
                _atomic_write_text(
                    out_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
                )
                written.append(out_path)
        finally:
            browser.close()
    return written


def write_outputs(
    stats: Mapping[str, Any],
    predictions: Iterable[Mapping[str, Any]],
    *,
    out_dir: Path,
    archive: Path | None = None,
) -> Path:
    """原子写出 `summary.json`、`predictions.jsonl`、`report.md` 及可选归档报告。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        out_dir / "summary.json",
        json.dumps(dict(stats), ensure_ascii=False, indent=2) + "\n",
    )
    pred_lines = [json.dumps(dict(p), ensure_ascii=False) for p in predictions]
    _atomic_write_text(
        out_dir / "predictions.jsonl",
        ("\n".join(pred_lines) + "\n") if pred_lines else "",
    )
    report = render_offline_report(stats)
    report_path = out_dir / "report.md"
    _atomic_write_text(report_path, report)
    if archive is not None:
        _atomic_write_text(archive, report)
    return report_path


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="AutoAiSelfHeal 离线结构化快照评测与基线生成")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET_PATH), help="JSONL 样本集路径")
    parser.add_argument(
        "--snapshots-dir", default=str(DEFAULT_SNAPSHOTS_DIR), help="结构化快照目录"
    )
    parser.add_argument(
        "--embedding",
        default="ngram",
        choices=["ngram", "fastembed"],
        help="离线向量实现（ngram 或 fastembed；fastembed 严格禁止静默降级）",
    )
    parser.add_argument("--model-name", default=None, help="fastembed 模型名覆写")
    parser.add_argument("--cache-dir", default=None, help="fastembed 缓存目录覆写")
    parser.add_argument(
        "--local-files-only", action="store_true", help="fastembed 仅使用本地缓存（不联网）"
    )
    parser.add_argument("--l2-threshold", type=float, default=0.6, help="L2 启发式采纳阈值")
    parser.add_argument("--l25-min-sim", type=float, default=None, help="L2.5 最低余弦相似度覆写")
    parser.add_argument(
        "--l25-min-margin", type=float, default=None, help="L2.5 最小 top1-top2 间隔覆写"
    )
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="报告与预测输出目录")
    parser.add_argument("--archive", default="", help="可选归档 Markdown 报告路径")
    parser.add_argument(
        "--capture-snapshots",
        action="store_true",
        help="启动 Chromium 重新采集归档结构化快照（维护者显式触发）",
    )
    args = parser.parse_args(argv)

    snapshots_dir = Path(args.snapshots_dir)
    if args.capture_snapshots:
        paths = capture_snapshots_from_browser(snapshots_dir)
        for p in paths:
            print(f"已采集归档快照：{p}")
        return 0

    zs_cfg = ZeroShotSemanticConfig()
    if args.l25_min_sim is not None:
        zs_cfg.min_sim = args.l25_min_sim
    if args.l25_min_margin is not None:
        zs_cfg.min_margin = args.l25_min_margin

    try:
        snapshots = load_snapshots(snapshots_dir)
        cases = load_cases(Path(args.dataset))
        stats, predictions = evaluate_offline_dataset(
            cases,
            snapshots,
            l2_threshold=args.l2_threshold,
            embedding_method=args.embedding,
            zero_shot_cfg=zs_cfg,
            model_name=args.model_name,
            cache_dir=args.cache_dir,
            local_files_only=args.local_files_only,
        )
    except (FileNotFoundError, ValueError, KeyError, OSError) as exc:
        print(f"离线评测数据加载或校验失败：{exc}", file=sys.stderr)
        return 1
    archive_path = Path(args.archive) if args.archive else None
    report_path = write_outputs(
        stats, predictions, out_dir=Path(args.out_dir), archive=archive_path
    )
    print(report_path.read_text(encoding="utf-8"))
    if stats["l2"]["cold_failed_ids"] or stats["l3_local"]["l1_miss_violations"]:
        print(
            f"评测自检失败：cold_failed_ids={stats['l2']['cold_failed_ids']} "
            f"l1_miss_violations={stats['l3_local']['l1_miss_violations']}"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
