# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""跨层共享的中立契约（D19：分层倒置修复的落点）。

**约束**：本模块只允许依赖 Python 标准库（不得 import playwright 或任何业务包），
确保 `engine/`、`collect/` 与 `agent/`、`reporting/` 共用 DTO 与无状态协议时
不会触发 `tests/unit/test_layering.py` 的反向依赖拦截。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import CodeType
from typing import Any, Literal

TraceActiveProvider = Callable[[], bool]

LocatorKind = Literal[
    "css",
    "xpath",
    "role",
    "text",
    "label",
    "placeholder",
    "alt_text",
    "title",
    "testid",
]

# 跳过帧注册表：存储 @skip_selfheal_frame 标记函数的 __code__（O(1) 判定，零 wrapper 开销）
_SKIPPED_CODES: set[CodeType] = set()

_KIND_TO_METHOD: dict[str, str] = {
    "role": "get_by_role",
    "text": "get_by_text",
    "label": "get_by_label",
    "placeholder": "get_by_placeholder",
    "alt_text": "get_by_alt_text",
    "title": "get_by_title",
    "testid": "get_by_test_id",
}
_CHAIN_KIND_TO_METHOD: dict[str, str] = dict(_KIND_TO_METHOD)


def _split_chain_outside_quotes(selector: str) -> list[str]:
    """按引号外的 `>>` 拆出 Playwright 链式定位器各段（不误拆属性值内的 `>>`）。"""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(selector)
    while i < n:
        ch = selector[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(selector[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ">" and i + 1 < n and selector[i + 1] == ">":
            parts.append("".join(buf))
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return parts


def _looks_like_xpath(selector: str) -> bool:
    """与 dom.selector_builder.is_xpath_selector 同口径：识别各类大小写/链式 XPath 写法。"""
    s = (selector or "").strip()
    if not s:
        return False
    for raw_seg in _split_chain_outside_quotes(s):
        seg = raw_seg.strip()
        if not seg:
            continue
        if seg.startswith(("//", "..", "(//", ".//", "(.//")) or seg.lower().startswith("xpath="):
            return True
    return False


def skip_selfheal_frame(fn):
    """装饰器：将业务基类辅助方法的 __code__ 注册进跳过集，使双栈归因穿透至真正子类。

    不包裹 wrapper、零运行开销；兼容普通函数、方法、staticmethod 与叠层装饰器。
    """
    target = getattr(fn, "__func__", fn)
    code = getattr(target, "__code__", None)
    if code is not None:
        _SKIPPED_CODES.add(code)
    return fn


def is_skipped_frame(code: CodeType | None) -> bool:
    """判断给定代码对象是否已通过 @skip_selfheal_frame 注册为跳过帧。"""
    return code is not None and code in _SKIPPED_CODES


def encode_pattern_value(value: Any) -> Any:
    """将正则与嵌套容器递归规范化为纯 JSON 安全结构，并始终返回全新容器（深拷贝隔离）。"""
    if isinstance(value, re.Pattern):
        return {"__regex__": value.pattern, "flags": int(value.flags)}
    if isinstance(value, Mapping):
        return {str(k): encode_pattern_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(encode_pattern_value(item) for item in value)
    if isinstance(value, list):
        return [encode_pattern_value(item) for item in value]
    return value


def decode_pattern_value(value: Any) -> Any:
    """将 ``{"__regex__": ..., "flags": ...}`` 递归还原为 ``re.Pattern`` 供 Playwright 回放。"""
    if isinstance(value, Mapping):
        if (
            "__regex__" in value
            and isinstance(value["__regex__"], str)
            and set(value.keys()) <= {"__regex__", "flags"}
        ):
            return re.compile(value["__regex__"], int(value.get("flags", 0)))
        return {k: decode_pattern_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(decode_pattern_value(item) for item in value)
    if isinstance(value, list):
        return [decode_pattern_value(item) for item in value]
    return value


def extract_intent_text(value: Any) -> str:
    """从标量或规范化正则字典提取干净的意图文本（不含英文壳）。"""
    if isinstance(value, re.Pattern):
        return value.pattern.strip()
    if isinstance(value, Mapping) and "__regex__" in value:
        return str(value["__regex__"]).strip()
    if value is None:
        return ""
    return str(value).strip()


def _format_spec_value(value: Any) -> str:
    """把定位器值序列化为规范字符串片段（字符串按 JSON 双引号转义，避免与 `>>` 冲突）。"""
    if isinstance(value, Mapping) and "__regex__" in value:
        pat = json.dumps(value["__regex__"], ensure_ascii=False)
        flags = int(value.get("flags", 0))
        return f"regex({pat},{flags})"
    return json.dumps(value, ensure_ascii=False)


def _format_options_suffix(options: Mapping[str, Any]) -> str:
    if not options:
        return ""
    items: list[str] = []
    for k in sorted(options):
        v = options[k]
        if k in ("has", "has_not") and v == "*":
            items.append(f"{k}=*")
        else:
            items.append(f"{k}={_format_spec_value(v)}")
    return f"[{','.join(items)}]"


@dataclass(frozen=True)
class CallSite:
    """业务代码定位点（构造定义点或动作触发点）。"""

    file: str
    line: int
    function: str = ""
    class_name: str | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | CallSite | None) -> CallSite | None:
        """从字典还原 CallSite（已是 CallSite 或 None 时原样返回；非 Mapping 安全返回 None）。"""
        if data is None or isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            return None
        raw_line = data.get("line", 0)
        try:
            line = int(raw_line or 0)
        except (TypeError, ValueError):
            line = 0
        return cls(
            file=str(data.get("file", "")),
            line=line,
            function=str(data.get("function", "")),
            class_name=data.get("class_name"),
        )


@dataclass(frozen=True)
class LocatorSpec:
    """结构化定位器规格（JSON 安全，不承担可哈希契约；缓存键统一走 canonical_selector()）。"""

    kind: LocatorKind = "css"
    value: Any = ""
    options: dict[str, Any] = field(default_factory=dict)
    chain: tuple[dict[str, Any], ...] = ()

    @classmethod
    def create(
        cls,
        kind: LocatorKind,
        value: Any,
        options: Mapping[str, Any] | None = None,
        chain: Sequence[Mapping[str, Any]] = (),
    ) -> LocatorSpec:
        """规范化构造方法：编码全部 re.Pattern，并深拷贝隔离外部传入容器。"""
        encoded_opts = encode_pattern_value(dict(options or {}))
        encoded_chain = tuple(encode_pattern_value(dict(step)) for step in chain)
        return cls(
            kind=kind,
            value=encode_pattern_value(value),
            options=encoded_opts,
            chain=encoded_chain,
        )

    @classmethod
    def from_selector(cls, selector: str) -> LocatorSpec:
        """由字符串定位器构造基础 LocatorSpec（区分 css 与 xpath，与 is_xpath_selector 同口径）。"""
        kind: LocatorKind = "xpath" if _looks_like_xpath(selector) else "css"
        return cls.create(kind, selector)

    def has_opaque_filter(self) -> bool:
        """判断是否含无法无损重放的 has / has_not 子定位器占位符。"""
        if any(self.options.get(k) is not None for k in ("has", "has_not")):
            return True
        for step in self.chain:
            opts = step.get("options")
            if isinstance(opts, Mapping) and any(
                opts.get(k) is not None for k in ("has", "has_not")
            ):
                return True
        return False

    def with_chain_op(self, op: Mapping[str, Any]) -> LocatorSpec:
        """追加一个同帧内子链操作并返回新 LocatorSpec（深拷贝隔离）。"""
        encoded_op = encode_pattern_value(dict(op))
        return LocatorSpec(
            kind=self.kind,
            value=encode_pattern_value(self.value),
            options=encode_pattern_value(self.options),
            chain=(*encode_pattern_value(self.chain), encoded_op),
        )

    def canonical_selector(self) -> str:
        """生成确定性规范串：css/xpath 无选项且无链时原样返回保 L1 兼容，其余拼规范后缀/前缀。"""
        if self.kind in ("css", "xpath") and not self.options and not self.chain:
            return str(self.value)
        if self.kind in ("css", "xpath"):
            root = f"{self.value}{_format_options_suffix(self.options)}"
        else:
            root = f"{self.kind}:{_format_spec_value(self.value)}{_format_options_suffix(self.options)}"
        if not self.chain:
            return root
        segments = [root]
        for step in self.chain:
            op = step.get("op", "")
            if op in ("first", "last"):
                segments.append(op)
            elif op == "nth":
                segments.append(f"nth:{int(step.get('index', 0))}")
            elif op == "filter":
                segments.append(f"filter{_format_options_suffix(step.get('options') or {})}")
            else:
                opts = _format_options_suffix(step.get("options") or {})
                segments.append(f"{op}:{_format_spec_value(step.get('value', ''))}{opts}")
        return " >> ".join(segments)

    def intent_text(self) -> str:
        """提取干净意图文本（供 auto_description 使用，不含 `role=button` 等英文壳）。"""
        parts: list[str] = []
        if self.kind == "role":
            name_text = extract_intent_text(self.options.get("name"))
            base = name_text or extract_intent_text(self.value)
            if base:
                parts.append(base)
        elif self.kind in ("label", "placeholder", "text", "testid", "alt_text", "title"):
            base = extract_intent_text(self.value)
            if base:
                parts.append(base)
        elif self.kind in ("css", "xpath"):
            base = extract_intent_text(self.options.get("has_text"))
            if base:
                parts.append(base)
        for step in self.chain:
            op = step.get("op", "")
            if op == "role":
                opts = step.get("options") or {}
                txt = extract_intent_text(opts.get("name")) or extract_intent_text(
                    step.get("value")
                )
            elif op in ("label", "placeholder", "text", "testid", "alt_text", "title"):
                txt = extract_intent_text(step.get("value"))
            elif op in ("filter", "locator"):
                opts = step.get("options") or {}
                txt = extract_intent_text(opts.get("has_text"))
            else:
                txt = ""
            if txt and txt not in parts:
                parts.append(txt)
        return " ".join(parts).strip()


def normalize_frame_chain(frame_chain: Sequence[str] | str | None) -> tuple[str, ...]:
    """将帧链归一为选择器元组；空串 / None / 空序列返回 ()。

    仅当字符串以 `frame:` 开头时按 `" >> frame:"` 拆段，绝不盲目按 `" >> "` 拆分，
    避免撕裂 `"div >> iframe"` 等合法的 Playwright 组合帧选择器。
    """
    if frame_chain is None:
        return ()
    if isinstance(frame_chain, str):
        raw = frame_chain.strip()
        if not raw:
            return ()
        if raw.startswith("frame:"):
            parts = raw[len("frame:") :].split(" >> frame:")
            return tuple(p.strip() for p in parts if p.strip())
        return (raw,)
    normalized: list[str] = []
    for item in frame_chain:
        normalized.extend(normalize_frame_chain(str(item)))
    return tuple(normalized)


def format_frame_chain(frame_chain: Sequence[str] | str | None) -> str:
    """将帧链序列化为与 `LocatorSpec.canonical_selector()` 同风格的规范串。

    主 frame 返回 `""`；非空按 `frame:<sel1> >> frame:<sel2>` 拼接。
    """
    parts = normalize_frame_chain(frame_chain)
    if not parts:
        return ""
    return " >> ".join(f"frame:{sel}" for sel in parts)


def resolve_playwright_locator(
    page: Any,
    selector: str,
    spec: LocatorSpec | None = None,
    *,
    frame_chain: Sequence[str] | str = (),
) -> Any:
    """唯一定位器解析入口（鸭子类型）：支持跨帧链，有 spec 按结构重放，无 spec 统一走 locator(selector)。"""
    scope = page
    for frame_sel in normalize_frame_chain(frame_chain):
        scope = scope.frame_locator(frame_sel)
    if spec is None:
        return scope.locator(selector)
    if spec.kind in ("css", "xpath"):
        raw_root_opts = dict(spec.options or {})
        loc_opts: dict[str, Any] = {}
        for key in ("has_text", "has_not_text"):
            if key in raw_root_opts and raw_root_opts[key] is not None:
                loc_opts[key] = decode_pattern_value(raw_root_opts[key])
        target = (
            scope.locator(str(spec.value), **loc_opts)
            if loc_opts
            else scope.locator(str(spec.value))
        )
    elif spec.kind in _KIND_TO_METHOD:
        root_opts = decode_pattern_value(spec.options)
        method_name = _KIND_TO_METHOD[spec.kind]
        target = getattr(scope, method_name)(decode_pattern_value(spec.value), **root_opts)
    else:
        target = scope.locator(selector)

    for step in spec.chain:
        op = step.get("op", "")
        if op in ("first", "last"):
            target = getattr(target, op)
        elif op == "nth":
            target = target.nth(int(step["index"]))
        elif op == "locator":
            raw_step_opts = dict(step.get("options") or {})
            step_opts: dict[str, Any] = {}
            for key in ("has_text", "has_not_text"):
                if key in raw_step_opts and raw_step_opts[key] is not None:
                    step_opts[key] = decode_pattern_value(raw_step_opts[key])
            target = (
                target.locator(str(step["value"]), **step_opts)
                if step_opts
                else target.locator(str(step["value"]))
            )
        elif op in _CHAIN_KIND_TO_METHOD:
            step_opts = decode_pattern_value(step.get("options") or {})
            target = getattr(target, _CHAIN_KIND_TO_METHOD[op])(
                decode_pattern_value(step.get("value")), **step_opts
            )
        elif op == "filter":
            raw_opts = dict(step.get("options") or {})
            filter_opts: dict[str, Any] = {}
            for key in ("has_text", "has_not_text", "visible"):
                if key in raw_opts and raw_opts[key] is not None:
                    filter_opts[key] = decode_pattern_value(raw_opts[key])
            if filter_opts:
                target = target.filter(**filter_opts)
    return target


@dataclass
class FailureContext:
    """定位失败的上下文（供 LLM 诊断参考，可空）。"""

    failure_type: str | None = None
    message: str | None = None


@dataclass
class HealOutcome:
    """一次自愈的最终结果。"""

    success: bool
    new_selector: str | None = None
    confidence: float = 0.0
    strategy: str | None = None
    root_cause: str | None = None
    proposed_selector: str | None = None
    attempt_id: str | None = None
    round: int = 1
    locator_kind: str = "css"
    # 阶段 3：独立复用追踪 ID（统一承接 L1/legacy 与 L3 复用成败回执，不污染 attempt_id/_pending）
    reuse_id: str | None = None
    # 阶段 3：细粒度标尺/分桶子键（semantic_l25 / semantic_l3 / semantic_llm / knowledge_l1 等，
    # 与粗粒度向后兼容字段 strategy 职责分离）
    calibration_key: str | None = None
    # 校准闭环字段：保存校准/封顶前的原始分与向量版本，供知识库沉淀与运行时记录回流校准消费
    raw_confidence: float | None = None
    embedding_version: str | None = None


@dataclass
class PopupFeature:
    """一条弹窗特征：如何识别 + 如何关闭。"""

    signature: str
    dismiss_selector: str
    category: str = "generic"


__all__ = [
    "CallSite",
    "FailureContext",
    "HealOutcome",
    "LocatorKind",
    "LocatorSpec",
    "PopupFeature",
    "TraceActiveProvider",
    "decode_pattern_value",
    "encode_pattern_value",
    "extract_intent_text",
    "format_frame_chain",
    "is_skipped_frame",
    "normalize_frame_chain",
    "resolve_playwright_locator",
    "skip_selfheal_frame",
]
