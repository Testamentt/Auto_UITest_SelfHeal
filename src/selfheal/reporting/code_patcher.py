# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""白名单 LibCST 定位器代码补丁引擎（P1-3）。

安全与保守红线：
- ``libcst`` 为可选依赖（``pip install -e ".[patch]"``），顶层不强导入；缺包时
  ``apply_proposals()`` 返回 ``libcst_available=False``，由上层降级为纯 Markdown 建议；
- 仅处理 ``verified=True``、高置信（默认 ``>= 0.80``）且不含内部规范前缀（``role:`` 等）的提案；
- 路径穿越防线：仅允许修改 ``repo_root`` 内且不位于 ``src/selfheal/`` 下的 ``.py`` 文件；
- 统一从目标行 ``cst.Call`` 出发匹配（支持 ``page`` / ``self`` / ``self.page`` 等任意接收者与多行调用）；
- 跨类型改写（``get_by_*`` → ``locator``）严格消费 ``proposal["locator_spec"]``，
  仅白名单保留 ``description`` 与 ``fallback`` 两个 kwarg，剥离 ``name``/``exact``/``level``/
  ``checked``/``pressed`` 等语义专用参数；含任何上游/下游定位器链修饰（``.filter`` / ``.nth`` /
  ``.first`` / ``.last`` / ``.and_`` / ``.or_`` / ``.locator`` / ``.get_by_*``）、动态表达式、
  正则或未知参数一律保守跳过；
- 单模块常量引用计数（``ScopeProvider`` + 同类属性扫描）：
  - ``ref_count == 1``：就地更新静态常量字面量；
  - ``ref_count >= 2``：默认保守跳过并返回单模块全部引用行号；显式 ``patch_multi_ref=True``
    时保留常量不动、仅改写失效调用点并仍附全部引用行号；
  - 跨模块 ``import`` 或动态赋值常量一律跳过（``imported_or_dynamic_constant``），严禁退化改调用点；
- 同文件多补丁按目标行号降序应用防行号漂移，写盘前强制 ``ast.parse`` 语法校验，失败绝不写盘。
"""

from __future__ import annotations

import ast
import contextlib
import difflib
import logging
import math
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

logger = logging.getLogger(__name__)

_SAME_KIND_METHOD = "locator"
_SEMANTIC_METHOD_TO_KIND: dict[str, str] = {
    "get_by_role": "role",
    "get_by_text": "text",
    "get_by_label": "label",
    "get_by_placeholder": "placeholder",
    "get_by_test_id": "testid",
    "get_by_alt_text": "alt_text",
    "get_by_title": "title",
}
_ALL_LOCATOR_METHODS = frozenset({_SAME_KIND_METHOD, *_SEMANTIC_METHOD_TO_KIND})

# 上游或下游出现以下任一定位器链修饰即保守跳过（终结动作如 .click/.fill/.wait_for/.native 放行）
_CHAIN_MODIFIERS = frozenset(
    {
        "locator",
        "get_by_role",
        "get_by_text",
        "get_by_label",
        "get_by_placeholder",
        "get_by_test_id",
        "get_by_alt_text",
        "get_by_title",
        "filter",
        "nth",
        "first",
        "last",
        "and_",
        "or_",
        "frame_locator",
    }
)
_LOCATOR_FILTER_KWARGS = frozenset({"has", "has_not", "has_text", "has_not_text"})

# 跨类型改写（get_by_* → locator）严格参数白名单：仅保留 description / fallback
_CROSS_KIND_KEEP_KWARGS = frozenset({"description", "fallback"})
_CROSS_KIND_DROP_KWARGS = frozenset(
    {
        "name",
        "exact",
        "level",
        "checked",
        "pressed",
        "selected",
        "expanded",
        "disabled",
        "include_hidden",
    }
)
_FIRST_ARG_KW_BY_METHOD: dict[str, str] = {
    "locator": "selector",
    "get_by_role": "role",
    "get_by_text": "text",
    "get_by_label": "text",
    "get_by_placeholder": "text",
    "get_by_test_id": "test_id",
    "get_by_alt_text": "text",
    "get_by_title": "text",
}

# 禁止把内部规范化前缀误当作可执行 CSS 选择器写入业务代码
_CANONICAL_PREFIXES = (
    "role:",
    "text:",
    "label:",
    "placeholder:",
    "testid:",
    "alt_text:",
    "title:",
    "frame:",
)

# 同类型语义定位器风格保真正则：仅匹配无额外谓词/组合器/大小写标志的简单等价选择器
_DATA_TESTID_RE = re.compile(r"""^\[\s*data-testid\s*=\s*(?:"([^"\\]+)"|'([^'\\]+)')\s*\]$""")
_TEXT_SELECTOR_RE = re.compile(r"""^text=(?:"([^"\\]+)"|'([^'\\]+)')$""")
_PLACEHOLDER_SELECTOR_RE = re.compile(
    r"""^(?:input|textarea)?\[\s*placeholder\s*=\s*(?:"([^"\\]+)"|'([^'\\]+)')\s*\]$"""
)
_ALT_TEXT_SELECTOR_RE = re.compile(r"""^(?:img)?\[\s*alt\s*=\s*(?:"([^"\\]+)"|'([^'\\]+)')\s*\]$""")
_TITLE_SELECTOR_RE = re.compile(r"""^\[\s*title\s*=\s*(?:"([^"\\]+)"|'([^'\\]+)')\s*\]$""")

PatchAction = Literal[
    "same_kind_update",
    "cross_kind_rewrite",
    "constant_update",
    "multi_ref_callsite_update",
    "none",
]


@dataclass(frozen=True)
class ConstantRef:
    """单模块内常量的一处真实读引用位置。"""

    file: str
    line: int
    snippet: str = ""


@dataclass(frozen=True)
class PatchResult:
    """单条修复建议的补丁裁决结果。"""

    proposal_id: str
    original_selector: str
    new_selector: str
    target_file: str | None
    target_line: int | None
    status: Literal["applied", "skipped"]
    action: PatchAction
    reason: str
    constant_name: str | None = None
    constant_refs: tuple[ConstantRef, ...] = ()
    diff_preview: str = ""


@dataclass(frozen=True)
class PatchBatchReport:
    """整批修复建议的补丁执行汇总。"""

    libcst_available: bool
    applied_files: tuple[str, ...]
    results: tuple[PatchResult, ...]

    @property
    def applied(self) -> list[PatchResult]:
        return [r for r in self.results if r.status == "applied"]

    @property
    def skipped(self) -> list[PatchResult]:
        return [r for r in self.results if r.status == "skipped"]

    @property
    def multi_ref_items(self) -> list[PatchResult]:
        return [r for r in self.results if len(r.constant_refs) >= 2]


def is_libcst_available() -> bool:
    """检测运行环境是否已安装 libcst（不触发顶层强依赖）。"""
    try:
        import libcst  # noqa: F401

        return True
    except ImportError:
        return False


def _quote_selector(selector: str) -> str:
    """把选择器编码为合法 Python 字符串字面量（含双引号且无单引号/反斜杠/换行时用单引号，其余用 repr）。"""
    if (
        '"' in selector
        and "'" not in selector
        and "\\" not in selector
        and "\n" not in selector
        and "\r" not in selector
    ):
        return f"'{selector}'"
    return repr(selector)


def _extract_site(raw: Any) -> tuple[str, int] | None:
    if not isinstance(raw, Mapping):
        return None
    file_path = str(raw.get("file") or "").strip()
    try:
        line = int(raw.get("line") or 0)
    except (TypeError, ValueError):
        return None
    if not file_path or line <= 0:
        return None
    return file_path, line


def _atomic_write_text(target: Path, content: str) -> None:
    """UTF-8 无 BOM 原子写入，newline='' 保留 LibCST 原始换行风格。"""
    tmp = target.parent / f".tmp-{os.getpid()}-{uuid4().hex[:8]}-{target.name}"
    try:
        with tmp.open("w", encoding="utf-8", newline="") as f:
            f.write(content)
        os.replace(tmp, target)
    except Exception:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()
        raise


def _make_skipped(
    proposal_id: str,
    orig: str,
    new: str,
    reason: str,
    *,
    target_file: str | None = None,
    target_line: int | None = None,
    constant_name: str | None = None,
    constant_refs: Sequence[ConstantRef] = (),
) -> PatchResult:
    return PatchResult(
        proposal_id=proposal_id,
        original_selector=orig,
        new_selector=new,
        target_file=target_file,
        target_line=target_line,
        status="skipped",
        action="none",
        reason=reason,
        constant_name=constant_name,
        constant_refs=tuple(constant_refs),
    )


def _extract_static_scalar(cst: Any, mod: Any, node: Any) -> tuple[bool, Any]:
    """仅解析纯静态 Python 字面量（字符串 / 整数 / 布尔 / None），拒绝 f-string、拼接与调用。"""
    if isinstance(node, cst.SimpleString):
        try:
            return True, ast.literal_eval(mod.code_for_node(node))
        except (SyntaxError, ValueError):
            return False, None
    if isinstance(node, cst.ConcatenatedString):
        parts = _flatten_concat_strings(cst, node)
        if parts is None:
            return False, None
        try:
            return True, ast.literal_eval(mod.code_for_node(node))
        except (SyntaxError, ValueError):
            return False, None
    if isinstance(node, cst.Integer):
        try:
            return True, ast.literal_eval(mod.code_for_node(node))
        except (SyntaxError, ValueError):
            return False, None
    if (
        isinstance(node, cst.UnaryOperation)
        and isinstance(node.operator, cst.Minus)
        and isinstance(node.expression, cst.Integer)
    ):
        try:
            return True, -ast.literal_eval(mod.code_for_node(node.expression))
        except (SyntaxError, ValueError):
            return False, None
    if isinstance(node, cst.Name):
        if node.value == "True":
            return True, True
        if node.value == "False":
            return True, False
        if node.value == "None":
            return True, None
    return False, None


def _flatten_concat_strings(cst: Any, node: Any) -> list[Any] | None:
    """确认 ConcatenatedString 仅由纯 SimpleString 组成（排除隐式拼接的 f-string）。"""
    out: list[Any] = []
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, cst.SimpleString):
            out.append(cur)
        elif isinstance(cur, cst.ConcatenatedString):
            stack.append(cur.right)
            stack.append(cur.left)
        else:
            return None
    return out


def _check_chain_context(cst: Any, call: Any, parents: Mapping[Any, Any]) -> str | None:
    """检查目标定位器调用的上游与下游是否存在定位器链修饰（终结动作如 .click/.fill/.native 放行）。"""
    # 上游检查：receiver 本身来自 locator / get_by_* / filter / nth / first / last / and_ / or_ / frame_locator
    recv = call.func.value
    if isinstance(recv, cst.Call) and isinstance(recv.func, cst.Attribute):
        if recv.func.attr.value in _CHAIN_MODIFIERS:
            return "chained_locator_call"
    elif isinstance(recv, cst.Attribute) and recv.attr.value in _CHAIN_MODIFIERS:
        return "chained_locator_call"

    # 下游检查：直接父节点为 Attribute 且该属性名属于定位器链修饰
    parent = parents.get(call)
    if isinstance(parent, cst.Attribute) and parent.value is call:
        next_attr = parent.attr.value
        if next_attr == "filter":
            return "has_filter_chain"
        if next_attr in _CHAIN_MODIFIERS:
            return "chained_locator_call"
    return None


def _iter_target_nodes(cst: Any, target_node: Any) -> list[Any]:
    """递归解包 Tuple / List / Element / StarredElement，返回全部实际被赋值或删除的叶子目标节点。"""
    if isinstance(target_node, (cst.Tuple, cst.List)):
        out: list[Any] = []
        for elem in target_node.elements:
            out.extend(_iter_target_nodes(cst, elem))
        return out
    if isinstance(target_node, (cst.Element, cst.StarredElement)):
        return _iter_target_nodes(cst, target_node.value)
    return [target_node]


def _is_assignment_target(cst: Any, node: Any, parents: Mapping[Any, Any]) -> bool:
    """判断表达式节点是否处于赋值/删除左值（含解包 Tuple / List / Element / StarredElement）。"""
    cur = node
    while cur is not None:
        parent = parents.get(cur)
        if parent is None:
            return False
        if isinstance(parent, cst.AssignTarget) and parent.target is cur:
            return True
        if isinstance(parent, cst.AnnAssign) and parent.target is cur:
            return True
        if isinstance(parent, cst.AugAssign) and parent.target is cur:
            return True
        if isinstance(parent, cst.Del) and parent.target is cur:
            return True
        if isinstance(parent, cst.For) and parent.target is cur:
            return True
        if isinstance(parent, cst.AsName) and parent.name is cur:
            return True
        if isinstance(parent, cst.NamedExpr) and parent.target is cur:
            return True
        if isinstance(parent, (cst.Tuple, cst.List, cst.Element, cst.StarredElement)):
            cur = parent
            continue
        return False
    return False


def _find_enclosing_class(cst: Any, node: Any, parents: Mapping[Any, Any]) -> Any | None:
    cur = parents.get(node)
    while cur is not None:
        if isinstance(cur, cst.ClassDef):
            return cur
        cur = parents.get(cur)
    return None


def _find_class_by_name(cst: Any, mod: Any, class_name: str) -> Any | None:
    found: list[Any] = []

    class _Finder(cst.CSTVisitor):
        def visit_ClassDef(self, node: Any) -> bool | None:
            if node.name.value == class_name:
                found.append(node)
            return True

    mod.visit(_Finder())
    return found[0] if len(found) == 1 else None


def _strict_options_equal(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """严格比对语义定位器选项：避免 Python 中 True == 1 / False == 0 造成的跨类型误匹配。"""
    if set(left.keys()) != set(right.keys()):
        return False
    for k, lv in left.items():
        rv = right[k]
        if type(lv) is not type(rv) or lv != rv:
            return False
    return True


def _extract_same_kind_semantic_value(
    method: str,
    new_selector: str,
    semantic_opts: Mapping[str, Any],
) -> str | None:
    """当新选择器与原语义 API 同构且无选项冲突时，提取可直接原地更新的语义主参字符串。"""
    raw = new_selector.strip()
    if not raw or "\n" in raw or "\r" in raw:
        return None
    if method == "get_by_test_id":
        if semantic_opts:
            return None
        match = _DATA_TESTID_RE.match(raw)
    elif method == "get_by_text":
        if any(k != "exact" for k in semantic_opts):
            return None
        match = _TEXT_SELECTOR_RE.match(raw)
    elif method == "get_by_placeholder":
        if any(k != "exact" for k in semantic_opts):
            return None
        match = _PLACEHOLDER_SELECTOR_RE.match(raw)
    elif method == "get_by_alt_text":
        if any(k != "exact" for k in semantic_opts):
            return None
        match = _ALT_TEXT_SELECTOR_RE.match(raw)
    elif method == "get_by_title":
        if any(k != "exact" for k in semantic_opts):
            return None
        match = _TITLE_SELECTOR_RE.match(raw)
    else:
        return None

    if match is None:
        return None
    return match.group(1) if match.group(1) is not None else match.group(2)


def _collect_class_ownership(
    cst: Any, mod: Any, cls_node: Any
) -> tuple[set[Any], set[str], set[str]]:
    """收集同模块内自身及直接/间接子类节点集合、类名集合及显式实例化变量名集合。"""
    cls_name = cls_node.name.value
    owner_classes: set[Any] = {cls_node}
    owner_names: set[str] = {cls_name}
    all_classes: list[Any] = []

    class _AllCls(cst.CSTVisitor):
        def visit_ClassDef(self, node: Any) -> bool | None:
            all_classes.append(node)
            return True

    mod.visit(_AllCls())
    changed = True
    while changed:
        changed = False
        for c in all_classes:
            if c in owner_classes:
                continue
            for base in c.bases:
                if isinstance(base.value, cst.Name) and base.value.value in owner_names:
                    owner_classes.add(c)
                    owner_names.add(c.name.value)
                    changed = True
                    break

    # 收集同模块中显式实例化 `obj = Cls(...)` 的变量名（保守计入读引用与属性篡改检查）
    instance_names: set[str] = set()

    class _InstFinder(cst.CSTVisitor):
        def visit_Assign(self, node: Any) -> bool | None:
            if (
                isinstance(node.value, cst.Call)
                and isinstance(node.value.func, cst.Name)
                and node.value.func.value in owner_names
            ):
                for t in node.targets:
                    if isinstance(t.target, cst.Name):
                        instance_names.add(t.target.value)
            return True

        def visit_AnnAssign(self, node: Any) -> bool | None:
            if isinstance(node.target, cst.Name):
                is_owner_call = (
                    isinstance(node.value, cst.Call)
                    and isinstance(node.value.func, cst.Name)
                    and node.value.func.value in owner_names
                )
                is_owner_ann = (
                    isinstance(node.annotation.annotation, cst.Name)
                    and node.annotation.annotation.value in owner_names
                )
                if is_owner_call or is_owner_ann:
                    instance_names.add(node.target.value)
            return True

    mod.visit(_InstFinder())
    return owner_classes, owner_names, instance_names


def _find_class_constant_assign(
    cst: Any,
    mod: Any,
    cls_node: Any,
    const_name: str,
    *,
    ownership: tuple[set[Any], set[str], set[str]] | None = None,
) -> tuple[str, Any | None, str | None]:
    """在类体顶层查找唯一静态字符串常量赋值，并检测类体分支/子类/实例属性重赋值 → (status, value_node, str_value)。

    status 取值：'ok' | 'missing' | 'reassigned' | 'complex' | 'dynamic'
    """
    top_level_stmts: set[int] = set()
    if isinstance(cls_node.body, cst.IndentedBlock):
        for stmt in cls_node.body.body:
            if isinstance(stmt, cst.SimpleStatementLine):
                for small in stmt.body:
                    top_level_stmts.add(id(small))
    elif isinstance(cls_node.body, cst.SimpleStatementSuite):
        for small in cls_node.body.body:
            top_level_stmts.add(id(small))

    # 递归扫描 cls_node.body（不进入嵌套 ClassDef/FunctionDef）中裸名 const_name 的全部绑定/删除
    bare_hits: list[tuple[bool, str, Any | None]] = []

    class _ClassBodyBareScanner(cst.CSTVisitor):
        def visit_ClassDef(self, node: Any) -> bool | None:
            return False

        def visit_FunctionDef(self, node: Any) -> bool | None:
            return False

        def visit_Assign(self, node: Any) -> bool | None:
            is_top = id(node) in top_level_stmts
            for t in node.targets:
                for leaf in _iter_target_nodes(cst, t.target):
                    if isinstance(leaf, cst.Name) and leaf.value == const_name:
                        if not is_top:
                            bare_hits.append((False, "reassigned", None))
                        elif len(node.targets) != 1 or not isinstance(t.target, cst.Name):
                            bare_hits.append((True, "complex", None))
                        else:
                            bare_hits.append((True, "assign", node.value))
            return True

        def visit_AnnAssign(self, node: Any) -> bool | None:
            is_top = id(node) in top_level_stmts
            for leaf in _iter_target_nodes(cst, node.target):
                if isinstance(leaf, cst.Name) and leaf.value == const_name:
                    if not is_top:
                        bare_hits.append((False, "reassigned", None))
                    elif not isinstance(node.target, cst.Name):
                        bare_hits.append((True, "complex", None))
                    elif node.value is None:
                        bare_hits.append((True, "dynamic", None))
                    else:
                        bare_hits.append((True, "assign", node.value))
            return True

        def _mark_reassigned(self, target_node: Any) -> None:
            bare_hits.extend(
                (False, "reassigned", None)
                for leaf in _iter_target_nodes(cst, target_node)
                if isinstance(leaf, cst.Name) and leaf.value == const_name
            )

        def visit_AugAssign(self, node: Any) -> bool | None:
            self._mark_reassigned(node.target)
            return True

        def visit_Del(self, node: Any) -> bool | None:
            self._mark_reassigned(node.target)
            return True

        def visit_For(self, node: Any) -> bool | None:
            self._mark_reassigned(node.target)
            return True

        def visit_AsName(self, node: Any) -> bool | None:
            self._mark_reassigned(node.name)
            return True

        def visit_NamedExpr(self, node: Any) -> bool | None:
            if isinstance(node.target, cst.Name) and node.target.value == const_name:
                bare_hits.append((False, "reassigned", None))
            return True

    cls_node.body.visit(_ClassBodyBareScanner())
    if not bare_hits:
        return "missing", None, None
    if len(bare_hits) > 1 or any(not is_top for is_top, _, _ in bare_hits):
        return "reassigned", None, None
    _, kind, val_node = bare_hits[0]
    if kind != "assign" or val_node is None:
        return kind, None, None

    # 检测同类及子类方法内 self/cls.CONST、以及同模块 Cls/SubCls/instance.CONST 重赋值/删除（含解包）
    owner_classes, owner_names, instance_names = (
        ownership if ownership is not None else _collect_class_ownership(cst, mod, cls_node)
    )
    mutated = False

    def _is_attr_mutating(target_node: Any, in_owner_class: bool) -> bool:
        for leaf in _iter_target_nodes(cst, target_node):
            if (
                isinstance(leaf, cst.Attribute)
                and leaf.attr.value == const_name
                and isinstance(leaf.value, cst.Name)
            ):
                rname = leaf.value.value
                if (
                    rname in owner_names
                    or rname in instance_names
                    or (in_owner_class and rname in ("self", "cls"))
                ):
                    return True
        return False

    class _MutationFinder(cst.CSTVisitor):
        def __init__(self) -> None:
            self._class_stack: list[Any] = []

        def _in_owner_class(self) -> bool:
            return bool(self._class_stack and self._class_stack[-1] in owner_classes)

        def visit_ClassDef(self, node: Any) -> bool | None:
            self._class_stack.append(node)
            return True

        def leave_ClassDef(self, node: Any) -> None:
            if self._class_stack:
                self._class_stack.pop()

        def visit_AssignTarget(self, node: Any) -> bool | None:
            nonlocal mutated
            if _is_attr_mutating(node.target, self._in_owner_class()):
                mutated = True
            return True

        def visit_AnnAssign(self, node: Any) -> bool | None:
            nonlocal mutated
            if _is_attr_mutating(node.target, self._in_owner_class()):
                mutated = True
            return True

        def visit_AugAssign(self, node: Any) -> bool | None:
            nonlocal mutated
            if _is_attr_mutating(node.target, self._in_owner_class()):
                mutated = True
            return True

        def visit_Del(self, node: Any) -> bool | None:
            nonlocal mutated
            if _is_attr_mutating(node.target, self._in_owner_class()):
                mutated = True
            return True

        def visit_For(self, node: Any) -> bool | None:
            nonlocal mutated
            if _is_attr_mutating(node.target, self._in_owner_class()):
                mutated = True
            return True

        def visit_AsName(self, node: Any) -> bool | None:
            nonlocal mutated
            if _is_attr_mutating(node.name, self._in_owner_class()):
                mutated = True
            return True

    mod.visit(_MutationFinder())
    if mutated:
        return "reassigned", None, None

    ok, scalar = _extract_static_scalar(cst, mod, val_node)
    if not ok or not isinstance(scalar, str):
        return "dynamic", None, None
    return "ok", val_node, scalar


def _collect_class_constant_refs(
    cst: Any,
    wrapper: Any,
    cls_node: Any,
    const_name: str,
    rel_file: str,
    lines: Sequence[str],
    positions: Mapping[Any, Any],
    parents: Mapping[Any, Any],
    *,
    ownership: tuple[set[Any], set[str], set[str]] | None = None,
) -> tuple[ConstantRef, ...]:
    """统计同类（及同模块直接子类）中 self/cls.CONST、类体裸名 CONST、全模块 Cls.CONST 及已知实例 obj.CONST 的全部读引用。"""
    owner_classes, owner_names, instance_names = (
        ownership
        if ownership is not None
        else _collect_class_ownership(cst, wrapper.module, cls_node)
    )

    ref_nodes: list[tuple[int, int, Any]] = []
    seen_ids: set[int] = set()

    def _is_in_class_body_direct(node: Any) -> bool:
        """判断是否位于 owner_classes 类体直接作用域（含方法默认参数、类型注解与装饰器，排除函数/Lambda 体）。"""
        prev = node
        cur = parents.get(node)
        while cur is not None:
            if isinstance(cur, cst.FunctionDef) and prev is cur.body:
                return False
            if isinstance(cur, cst.Lambda) and prev is cur.body:
                return False
            if isinstance(cur, cst.ClassDef) and prev is cur.body:
                return cur in owner_classes
            prev = cur
            cur = parents.get(cur)
        return False

    class _RefFinder(cst.CSTVisitor):
        def visit_Attribute(self, node: Any) -> bool | None:
            if node.attr.value != const_name:
                return True
            if _is_assignment_target(cst, node, parents):
                return True
            if isinstance(node.value, cst.Name):
                recv_name = node.value.value
                matched = False
                if recv_name in owner_names or recv_name in instance_names:
                    matched = True
                elif recv_name in ("self", "cls"):
                    enc = _find_enclosing_class(cst, node, parents)
                    if enc in owner_classes:
                        matched = True
                if matched and id(node) not in seen_ids:
                    seen_ids.add(id(node))
                    pos = positions[node]
                    ref_nodes.append((pos.start.line, pos.start.column, node))
            return True

        def visit_Name(self, node: Any) -> bool | None:
            if node.value != const_name:
                return True
            if _is_assignment_target(cst, node, parents):
                return True
            parent = parents.get(node)
            # 跳过 Attribute.attr、关键字参数名、形参名及函数/类定义名
            if isinstance(parent, cst.Attribute) and parent.attr is node:
                return True
            if isinstance(parent, cst.Arg) and parent.keyword is node:
                return True
            if isinstance(parent, cst.Param) and parent.name is node:
                return True
            if isinstance(parent, (cst.FunctionDef, cst.ClassDef)) and parent.name is node:
                return True
            if _is_in_class_body_direct(node) and id(node) not in seen_ids:
                seen_ids.add(id(node))
                pos = positions[node]
                ref_nodes.append((pos.start.line, pos.start.column, node))
            return True

    wrapper.visit(_RefFinder())
    ref_nodes.sort(key=lambda item: (item[0], item[1]))
    return tuple(
        ConstantRef(
            file=rel_file,
            line=line_no,
            snippet=lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else "",
        )
        for line_no, _, _ in ref_nodes
    )


def _resolve_module_constant(
    cst: Any,
    wrapper: Any,
    name_node: Any,
    rel_file: str,
    lines: Sequence[str],
    positions: Mapping[Any, Any],
    parents: Mapping[Any, Any],
    scopes: Mapping[Any, Any],
) -> tuple[str, Any | None, str | None, tuple[ConstantRef, ...]]:
    """基于 LibCST ScopeProvider 反查模块级静态常量及其单模块全部读引用。

    返回 ``(status, value_node, str_value, refs)``：
    status 取值：'ok' | 'imported_or_dynamic' | 'reassigned' | 'complex'
    """
    from libcst.metadata import Assignment, GlobalScope, ImportAssignment

    scope = scopes.get(name_node)
    if scope is None:
        return "imported_or_dynamic", None, None, ()

    referents: list[Any] = []
    for access in scope.accesses[name_node]:
        referents.extend(access.referents)
    if not referents:
        return "imported_or_dynamic", None, None, ()

    # 任何 import 绑定或非模块级（函数局部/参数）绑定一律视为 imported_or_dynamic_constant
    if any(isinstance(r, ImportAssignment) for r in referents):
        return "imported_or_dynamic", None, None, ()
    if any(
        not isinstance(r, Assignment) or not isinstance(r.scope, GlobalScope) for r in referents
    ):
        return "imported_or_dynamic", None, None, ()

    global_scope = referents[0].scope
    all_global_assigns = list(global_scope[name_node.value])
    if any(isinstance(a, ImportAssignment) for a in all_global_assigns):
        return "imported_or_dynamic", None, None, ()
    if len(all_global_assigns) != 1:
        return "reassigned", None, None, ()

    assignment = all_global_assigns[0]
    target_name_node = assignment.node
    # 向上找到对应的 Assign / AnnAssign 节点
    val_node = None
    cur = target_name_node
    while cur is not None:
        parent = parents.get(cur)
        if isinstance(parent, cst.Assign):
            if len(parent.targets) != 1:
                return "complex", None, None, ()
            val_node = parent.value
            break
        if isinstance(parent, cst.AnnAssign):
            val_node = parent.value
            break
        if isinstance(parent, cst.AssignTarget):
            cur = parent
            continue
        break

    if val_node is None:
        return "imported_or_dynamic", None, None, ()
    ok, scalar = _extract_static_scalar(cst, wrapper.module, val_node)
    if not ok or not isinstance(scalar, str):
        return "imported_or_dynamic", None, None, ()

    ref_items: list[tuple[int, int]] = []
    seen_ids: set[int] = set()
    for ref in assignment.references:
        rnode = ref.node
        if id(rnode) in seen_ids:
            continue
        seen_ids.add(id(rnode))
        pos = positions.get(rnode)
        if pos is not None:
            ref_items.append((pos.start.line, pos.start.column))
    ref_items.sort()
    refs = tuple(
        ConstantRef(
            file=rel_file,
            line=line_no,
            snippet=lines[line_no - 1].strip() if 1 <= line_no <= len(lines) else "",
        )
        for line_no, _ in ref_items
    )
    return "ok", val_node, scalar, refs


def _extract_primary_arg(call: Any, method_name: str) -> tuple[Any | None, int | None]:
    """提取定位器调用的主定位实参（首位置参数或对应关键字参数），含 *args/**kwargs 返回 None。"""
    if any(a.star for a in call.args):
        return None, None
    expected_kw = _FIRST_ARG_KW_BY_METHOD.get(method_name)
    for idx, arg in enumerate(call.args):
        if arg.keyword is None:
            return (arg, idx) if idx == 0 else (None, None)
        if expected_kw and arg.keyword.value == expected_kw:
            return arg, idx
    return None, None


@dataclass(frozen=True)
class _ParsedSource:
    """同一份源码文本的 LibCST 解析与元数据缓存，避免跳过提案时重复构建 MetadataWrapper。"""

    source: str
    wrapper: Any
    positions: Mapping[Any, Any]
    parents: Mapping[Any, Any]
    scopes: Mapping[Any, Any]
    lines: tuple[str, ...]


def _parse_source_with_metadata(cst: Any, source: str) -> _ParsedSource:
    """一次性解析源码并预计算 Position / Parent / Scope 元数据。"""
    from libcst.metadata import MetadataWrapper, ParentNodeProvider, PositionProvider, ScopeProvider

    mod = cst.parse_module(source)
    wrapper = MetadataWrapper(mod)
    positions = wrapper.resolve(PositionProvider)
    parents = wrapper.resolve(ParentNodeProvider)
    scopes = wrapper.resolve(ScopeProvider)
    return _ParsedSource(
        source=source,
        wrapper=wrapper,
        positions=positions,
        parents=parents,
        scopes=scopes,
        lines=tuple(source.splitlines()),
    )


@dataclass(frozen=True)
class _PlannedEdit:
    kind: Literal["replace_node", "cross_kind_call"]
    target_node: Any
    action: PatchAction
    new_selector: str
    kept_kwargs: tuple[Any, ...] = ()
    constant_name: str | None = None
    constant_refs: tuple[ConstantRef, ...] = ()


def _evaluate_call_candidate(
    cst: Any,
    wrapper: Any,
    call: Any,
    *,
    original_selector: str,
    new_selector: str,
    locator_kind: str,
    locator_spec: Mapping[str, Any] | None,
    patch_multi_ref: bool,
    rel_file: str,
    lines: Sequence[str],
    positions: Mapping[Any, Any],
    parents: Mapping[Any, Any],
    scopes: Mapping[Any, Any],
    frozen_module_refs: Mapping[str, tuple[ConstantRef, ...]] | None = None,
    frozen_class_refs: Mapping[str, tuple[ConstantRef, ...]] | None = None,
) -> tuple[_PlannedEdit | None, str | None, str | None, tuple[ConstantRef, ...]]:
    """对单个候选 cst.Call 做完整白名单与常量引用裁决。

    返回 ``(planned_edit, skip_reason, constant_name, constant_refs)``：
    - ``planned_edit is not None``：命中且可执行改写；
    - ``skip_reason is not None``：命中该调用但须保守跳过（携带明确原因码）；
    - 两者皆为 None：非本次提案对应的调用（例如同一行上另一个无关的 locator 调用）。
    """
    method = call.func.attr.value
    mod = wrapper.module

    # --- 分支 1：同类型 locator(...) ---
    if method == _SAME_KIND_METHOD:
        if locator_kind not in ("css", "xpath", ""):
            return None, None, None, ()
        if any(a.star for a in call.args):
            return None, "unsupported_kwargs_or_star_args", None, ()
        primary_arg, _ = _extract_primary_arg(call, method)
        if primary_arg is None:
            return None, "call_site_not_found", None, ()

        def _check_locator_safety() -> str | None:
            for arg in call.args:
                if arg.keyword is not None and arg.keyword.value in _LOCATOR_FILTER_KWARGS:
                    return "locator_has_filter_kwargs"
            return _check_chain_context(cst, call, parents)

        val_expr = primary_arg.value
        # 1A. 纯静态字符串字面量（先确认匹配 original_selector，再检查过滤参数与链式修饰）
        ok, scalar = _extract_static_scalar(cst, mod, val_expr)
        if ok:
            if not isinstance(scalar, str) or scalar != original_selector:
                return None, None, None, ()
            safety_err = _check_locator_safety()
            if safety_err is not None:
                return None, safety_err, None, ()
            return (
                _PlannedEdit(
                    kind="replace_node",
                    target_node=val_expr,
                    action="same_kind_update",
                    new_selector=new_selector,
                ),
                None,
                None,
                (),
            )

        # 1B. 模块级常量引用：locator(SUBMIT_BTN)
        if isinstance(val_expr, cst.Name):
            const_name = val_expr.value
            status, assign_val, str_val, refs = _resolve_module_constant(
                cst, wrapper, val_expr, rel_file, lines, positions, parents, scopes
            )
            if status == "imported_or_dynamic":
                return None, "imported_or_dynamic_constant", const_name, ()
            if status == "reassigned":
                return None, "reassigned_constant", const_name, ()
            if status == "complex":
                return None, "complex_constant_assignment", const_name, ()
            if str_val != original_selector:
                return None, None, None, ()
            safety_err = _check_locator_safety()
            if safety_err is not None:
                return None, safety_err, const_name, ()
            if frozen_module_refs is not None and const_name in frozen_module_refs:
                refs = frozen_module_refs[const_name]
            if len(refs) == 0:
                return None, "constant_unreferenced_or_external", const_name, ()
            if len(refs) == 1:
                return (
                    _PlannedEdit(
                        kind="replace_node",
                        target_node=assign_val,
                        action="constant_update",
                        new_selector=new_selector,
                        constant_name=const_name,
                        constant_refs=refs,
                    ),
                    None,
                    const_name,
                    refs,
                )
            if not patch_multi_ref:
                return None, "multi_ref_constant", const_name, refs
            return (
                _PlannedEdit(
                    kind="replace_node",
                    target_node=val_expr,
                    action="multi_ref_callsite_update",
                    new_selector=new_selector,
                    constant_name=const_name,
                    constant_refs=refs,
                ),
                None,
                const_name,
                refs,
            )

        # 1C. 类级常量引用：locator(self.SUBMIT_BTN) / locator(cls.SUBMIT_BTN) / locator(Cls.SUBMIT_BTN)
        if isinstance(val_expr, cst.Attribute) and isinstance(val_expr.value, cst.Name):
            recv_name = val_expr.value.value
            const_name = val_expr.attr.value
            if recv_name in ("self", "cls"):
                cls_node = _find_enclosing_class(cst, call, parents)
            else:
                cls_node = _find_class_by_name(cst, mod, recv_name)
            if cls_node is None:
                return None, "imported_or_dynamic_constant", f"{recv_name}.{const_name}", ()
            full_name = f"{cls_node.name.value}.{const_name}"
            ownership = _collect_class_ownership(cst, mod, cls_node)
            status, assign_val, str_val = _find_class_constant_assign(
                cst, mod, cls_node, const_name, ownership=ownership
            )
            if status in ("missing", "dynamic"):
                return None, "imported_or_dynamic_constant", full_name, ()
            if status == "reassigned":
                return None, "reassigned_constant", full_name, ()
            if status == "complex":
                return None, "complex_constant_assignment", full_name, ()
            if str_val != original_selector:
                return None, None, None, ()
            safety_err = _check_locator_safety()
            if safety_err is not None:
                return None, safety_err, full_name, ()
            if frozen_class_refs is not None and full_name in frozen_class_refs:
                refs = frozen_class_refs[full_name]
            else:
                refs = _collect_class_constant_refs(
                    cst,
                    wrapper,
                    cls_node,
                    const_name,
                    rel_file,
                    lines,
                    positions,
                    parents,
                    ownership=ownership,
                )
            if len(refs) == 0:
                return None, "constant_unreferenced_or_external", full_name, ()
            if len(refs) == 1:
                return (
                    _PlannedEdit(
                        kind="replace_node",
                        target_node=assign_val,
                        action="constant_update",
                        new_selector=new_selector,
                        constant_name=full_name,
                        constant_refs=refs,
                    ),
                    None,
                    full_name,
                    refs,
                )
            if not patch_multi_ref:
                return None, "multi_ref_constant", full_name, refs
            return (
                _PlannedEdit(
                    kind="replace_node",
                    target_node=val_expr,
                    action="multi_ref_callsite_update",
                    new_selector=new_selector,
                    constant_name=full_name,
                    constant_refs=refs,
                ),
                None,
                full_name,
                refs,
            )

        # 其余动态表达式（f-string / 拼接 / 函数调用等）一律保守跳过
        safety_err = _check_locator_safety()
        if safety_err is not None:
            return None, safety_err, None, ()
        return None, "complex_or_dynamic_arg", None, ()

    # --- 分支 2：语义定位器（get_by_* → 同构原地更新或跨类型改写为 locator）---
    expected_kind = _SEMANTIC_METHOD_TO_KIND.get(method)
    if expected_kind is None:
        return None, None, None, ()
    if locator_kind and locator_kind != expected_kind:
        return None, None, None, ()

    # 硬约束（Review Fix #1）：语义定位器匹配必须消费 locator_spec，缺失即保守跳过
    if not isinstance(locator_spec, Mapping) or not locator_spec.get("kind"):
        return None, "missing_locator_spec", None, ()
    if str(locator_spec.get("kind")) != expected_kind:
        return None, None, None, ()
    if locator_spec.get("chain"):
        return None, "chained_locator_call", None, ()

    if any(a.star for a in call.args):
        return None, "unsupported_kwargs_or_star_args", None, ()

    primary_arg, primary_idx = _extract_primary_arg(call, method)
    if primary_arg is None or primary_idx is None:
        return None, "call_site_not_found", None, ()

    # 语义主参数为常量标识符时保守跳过（防止把语义常量篡改或遗留死常量）
    if isinstance(primary_arg.value, cst.Name) or (
        isinstance(primary_arg.value, cst.Attribute)
        and isinstance(primary_arg.value.value, cst.Name)
    ):
        return None, "cross_kind_constant_arg", None, ()

    # 主参数必须是纯静态标量且与 locator_spec["value"] 严格相等
    spec_value = locator_spec.get("value")
    if isinstance(spec_value, Mapping) and "__regex__" in spec_value:
        return None, "complex_or_dynamic_arg", None, ()
    ok_primary, primary_val = _extract_static_scalar(cst, mod, primary_arg.value)
    if not ok_primary or not isinstance(primary_val, str):
        return None, "complex_or_dynamic_arg", None, ()
    if primary_val != spec_value:
        return None, None, None, ()

    # 逐一校验所有其余参数：严守 KEEP ∪ DROP 白名单，且语义选项必须与 locator_spec["options"] 对齐
    spec_options = locator_spec.get("options") or {}
    if not isinstance(spec_options, Mapping):
        return None, "missing_locator_spec", None, ()
    for opt_v in spec_options.values():
        if isinstance(opt_v, Mapping) and "__regex__" in opt_v:
            return None, "complex_or_dynamic_arg", None, ()

    kept_kwargs: list[Any] = []
    parsed_semantic_opts: dict[str, Any] = {}
    for idx, arg in enumerate(call.args):
        if idx == primary_idx:
            continue
        if arg.keyword is None:
            # 额外未知位置参数 → 保守跳过
            return None, "unsupported_kwargs_or_star_args", None, ()
        kw_name = arg.keyword.value
        if kw_name in _CROSS_KIND_KEEP_KWARGS:
            # 保留参数禁止嵌套调用/复杂表达式（允许纯静态标量如字符串/None）
            ok_keep, _ = _extract_static_scalar(cst, mod, arg.value)
            if not ok_keep:
                return None, "complex_or_dynamic_arg", None, ()
            kept_kwargs.append(arg)
        elif kw_name in _CROSS_KIND_DROP_KWARGS:
            ok_opt, opt_val = _extract_static_scalar(cst, mod, arg.value)
            if not ok_opt:
                return None, "complex_or_dynamic_arg", None, ()
            parsed_semantic_opts[kw_name] = opt_val
        else:
            return None, "unsupported_kwargs_or_star_args", None, ()

    # 校验 CST 中的语义选项与 locator_spec["options"] 严格一致（含类型严格一致，防 True == 1 误匹配）
    if not _strict_options_equal(parsed_semantic_opts, spec_options):
        return None, None, None, ()

    # 确认命中目标调用后再检查上下游定位器链修饰，避免同行无关链式调用抢先掩盖命中项
    chain_err = _check_chain_context(cst, call, parents)
    if chain_err is not None:
        return None, chain_err, None, ()

    # 同类型语义定位器风格保真：新选择器等价于同一语义 API 时优先原地更新主参字符串
    same_kind_val = _extract_same_kind_semantic_value(method, new_selector, parsed_semantic_opts)
    if same_kind_val is not None and same_kind_val != primary_val:
        return (
            _PlannedEdit(
                kind="replace_node",
                target_node=primary_arg.value,
                action="same_kind_update",
                new_selector=same_kind_val,
            ),
            None,
            None,
            (),
        )

    return (
        _PlannedEdit(
            kind="cross_kind_call",
            target_node=call,
            action="cross_kind_rewrite",
            new_selector=new_selector,
            kept_kwargs=tuple(kept_kwargs),
        ),
        None,
        None,
        (),
    )


def _apply_planned_edit(cst: Any, mod: Any, edit: _PlannedEdit) -> str:
    """用 LibCST CSTTransformer 精确执行单次已批准的节点改写，保留其余代码原样。"""
    target_id = id(edit.target_node)

    class _Rewriter(cst.CSTTransformer):
        def leave_Call(self, original_node: Any, updated_node: Any) -> Any:
            if edit.kind == "cross_kind_call" and id(original_node) == target_id:
                new_func = updated_node.func.with_changes(attr=cst.Name(_SAME_KIND_METHOD))
                raw_args: list[Any] = [
                    cst.Arg(value=cst.SimpleString(_quote_selector(edit.new_selector)))
                ]
                raw_args.extend(
                    cst.Arg(
                        keyword=kept.keyword,
                        value=kept.value,
                        equal=cst.AssignEqual(
                            whitespace_before=cst.SimpleWhitespace(""),
                            whitespace_after=cst.SimpleWhitespace(""),
                        ),
                    )
                    for kept in edit.kept_kwargs
                )
                formatted_args: list[Any] = []
                for idx, item in enumerate(raw_args):
                    comma = (
                        cst.Comma(whitespace_after=cst.SimpleWhitespace(" "))
                        if idx < len(raw_args) - 1
                        else cst.MaybeSentinel.DEFAULT
                    )
                    formatted_args.append(item.with_changes(comma=comma))
                return updated_node.with_changes(
                    func=new_func,
                    args=formatted_args,
                    whitespace_before_args=cst.SimpleWhitespace(""),
                )
            return updated_node

        def leave_SimpleString(self, original_node: Any, updated_node: Any) -> Any:
            if edit.kind == "replace_node" and id(original_node) == target_id:
                return cst.SimpleString(_quote_selector(edit.new_selector))
            return updated_node

        def leave_ConcatenatedString(self, original_node: Any, updated_node: Any) -> Any:
            if edit.kind == "replace_node" and id(original_node) == target_id:
                return cst.SimpleString(_quote_selector(edit.new_selector))
            return updated_node

        def leave_Name(self, original_node: Any, updated_node: Any) -> Any:
            if edit.kind == "replace_node" and id(original_node) == target_id:
                return cst.SimpleString(_quote_selector(edit.new_selector))
            return updated_node

        def leave_Attribute(self, original_node: Any, updated_node: Any) -> Any:
            if edit.kind == "replace_node" and id(original_node) == target_id:
                return cst.SimpleString(_quote_selector(edit.new_selector))
            return updated_node

    return mod.visit(_Rewriter()).code


def _snapshot_initial_constant_refs(
    cst: Any,
    source: str,
    rel_file: str,
    *,
    parsed: _ParsedSource | None = None,
) -> tuple[dict[str, tuple[ConstantRef, ...]], dict[str, tuple[ConstantRef, ...]]]:
    """在单文件补丁循环前冻结初始模块常量 / 类常量引用表。

    防止 `--patch-multi-ref` 连续改写同一多引用常量的第 1 处调用点后，
    后续迭代重解析源码时剩余引用计数缩水为 1 而误改原常量定义。
    """
    if parsed is None or parsed.source != source:
        try:
            parsed = _parse_source_with_metadata(cst, source)
        except Exception:  # noqa: BLE001 - 解析失败交由单条补丁报告 cst_parse_failed
            return {}, {}

    wrapper = parsed.wrapper
    positions = parsed.positions
    parents = parsed.parents
    scopes = parsed.scopes
    lines = parsed.lines
    mod_refs: dict[str, tuple[ConstantRef, ...]] = {}
    cls_refs: dict[str, tuple[ConstantRef, ...]] = {}

    class _Scan(cst.CSTVisitor):
        def visit_Call(self, node: Any) -> bool | None:
            if isinstance(node.func, cst.Attribute) and node.func.attr.value == _SAME_KIND_METHOD:
                arg, _ = _extract_primary_arg(node, _SAME_KIND_METHOD)
                if arg is None:
                    return True
                val = arg.value
                if isinstance(val, cst.Name) and val.value not in mod_refs:
                    status, _av, _sv, refs = _resolve_module_constant(
                        cst, wrapper, val, rel_file, lines, positions, parents, scopes
                    )
                    if status == "ok":
                        mod_refs[val.value] = refs
                elif isinstance(val, cst.Attribute) and isinstance(val.value, cst.Name):
                    rname = val.value.value
                    cname = val.attr.value
                    cls_node = (
                        _find_enclosing_class(cst, node, parents)
                        if rname in ("self", "cls")
                        else _find_class_by_name(cst, wrapper.module, rname)
                    )
                    if cls_node is not None:
                        full = f"{cls_node.name.value}.{cname}"
                        if full not in cls_refs:
                            cls_refs[full] = _collect_class_constant_refs(
                                cst, wrapper, cls_node, cname, rel_file, lines, positions, parents
                            )
            return True

    wrapper.visit(_Scan())
    return mod_refs, cls_refs


def _patch_single_proposal_in_source(
    cst: Any,
    source: str,
    *,
    proposal_id: str,
    rel_file: str,
    target_line: int,
    original_line: int | None = None,
    original_selector: str,
    new_selector: str,
    locator_kind: str,
    locator_spec: Mapping[str, Any] | None,
    patch_multi_ref: bool,
    frozen_module_refs: Mapping[str, tuple[ConstantRef, ...]] | None = None,
    frozen_class_refs: Mapping[str, tuple[ConstantRef, ...]] | None = None,
    parsed: _ParsedSource | None = None,
) -> tuple[str, PatchResult, int | None, int]:
    """在内存源码中尝试对单条提案执行 LibCST 改写。

    返回 ``(new_source, PatchResult, edit_start_line, line_delta)``，供上层同步校正
    位于改动节点下方的剩余提案目标行号（如多行拼接常量替换为单行字面量）。
    """
    report_line = target_line if original_line is None else original_line
    if parsed is None or parsed.source != source:
        try:
            parsed = _parse_source_with_metadata(cst, source)
        except Exception:  # noqa: BLE001 - 源码解析失败直接保守跳过
            logger.warning("LibCST 解析目标文件失败（跳过）：%s", rel_file, exc_info=True)
            return (
                source,
                _make_skipped(
                    proposal_id,
                    original_selector,
                    new_selector,
                    "cst_parse_failed",
                    target_file=rel_file,
                    target_line=report_line,
                ),
                None,
                0,
            )

    wrapper = parsed.wrapper
    positions = parsed.positions
    parents = parsed.parents
    scopes = parsed.scopes
    lines = parsed.lines
    candidate_calls: list[Any] = []

    class _CallFinder(cst.CSTVisitor):
        def visit_Call(self, node: Any) -> bool | None:
            if (
                isinstance(node.func, cst.Attribute)
                and node.func.attr.value in _ALL_LOCATOR_METHODS
            ):
                pos = positions.get(node)
                if pos is not None and pos.start.line <= target_line <= pos.end.line:
                    candidate_calls.append(node)
            return True

    wrapper.visit(_CallFinder())
    if not candidate_calls:
        return (
            source,
            _make_skipped(
                proposal_id,
                original_selector,
                new_selector,
                "call_site_not_found",
                target_file=rel_file,
                target_line=report_line,
            ),
            None,
            0,
        )

    planned: list[_PlannedEdit] = []
    skip_hits: list[tuple[str, str | None, tuple[ConstantRef, ...]]] = []
    for call in candidate_calls:
        edit, reason, cname, crefs = _evaluate_call_candidate(
            cst,
            wrapper,
            call,
            original_selector=original_selector,
            new_selector=new_selector,
            locator_kind=locator_kind,
            locator_spec=locator_spec,
            patch_multi_ref=patch_multi_ref,
            rel_file=rel_file,
            lines=lines,
            positions=positions,
            parents=parents,
            scopes=scopes,
            frozen_module_refs=frozen_module_refs,
            frozen_class_refs=frozen_class_refs,
        )
        if edit is not None:
            planned.append(edit)
        elif reason is not None:
            skip_hits.append((reason, cname, crefs))

    if len(planned) > 1:
        return (
            source,
            _make_skipped(
                proposal_id,
                original_selector,
                new_selector,
                "ambiguous_call_site",
                target_file=rel_file,
                target_line=report_line,
            ),
            None,
            0,
        )
    if len(planned) == 0:
        if skip_hits:
            reason, cname, crefs = skip_hits[0]
            return (
                source,
                _make_skipped(
                    proposal_id,
                    original_selector,
                    new_selector,
                    reason,
                    target_file=rel_file,
                    target_line=report_line,
                    constant_name=cname,
                    constant_refs=crefs,
                ),
                None,
                0,
            )
        return (
            source,
            _make_skipped(
                proposal_id,
                original_selector,
                new_selector,
                "call_site_not_found",
                target_file=rel_file,
                target_line=report_line,
            ),
            None,
            0,
        )

    chosen = planned[0]
    edit_pos = positions.get(chosen.target_node)
    edit_start_line = edit_pos.start.line if edit_pos is not None else target_line
    updated = _apply_planned_edit(cst, wrapper.module, chosen)
    line_delta = len(updated.splitlines()) - len(lines)
    diff = "".join(
        difflib.unified_diff(
            source.splitlines(keepends=True),
            updated.splitlines(keepends=True),
            fromfile=f"a/{rel_file}",
            tofile=f"b/{rel_file}",
            n=2,
        )
    )
    return (
        updated,
        PatchResult(
            proposal_id=proposal_id,
            original_selector=original_selector,
            new_selector=new_selector,
            target_file=rel_file,
            target_line=report_line,
            status="applied",
            action=chosen.action,
            reason="applied",
            constant_name=chosen.constant_name,
            constant_refs=chosen.constant_refs,
            diff_preview=diff,
        ),
        edit_start_line,
        line_delta,
    )


def apply_proposals(
    proposals: Sequence[Mapping[str, Any]],
    repo_root: str | Path,
    *,
    min_confidence: float = 0.80,
    patch_multi_ref: bool = False,
    dry_run: bool = False,
) -> PatchBatchReport:
    """对一批修复建议执行白名单 LibCST 补丁（缺包优雅降级、ast.parse 失败绝不写盘）。"""
    if not is_libcst_available():
        skipped = tuple(
            _make_skipped(
                str(p.get("proposal_id") or f"proposal-{idx + 1}"),
                str(p.get("original_selector") or ""),
                str(p.get("new_selector") or ""),
                "libcst_unavailable",
            )
            for idx, p in enumerate(proposals)
        )
        return PatchBatchReport(libcst_available=False, applied_files=(), results=skipped)

    import libcst as cst

    root = Path(repo_root).resolve()
    framework_dir = (root / "src" / "selfheal").resolve()

    results: list[PatchResult | None] = [None] * len(proposals)
    # 收集通过前置准入的条目，按 (file, line, original_selector) 检测去重与冲突
    eligible: list[dict[str, Any]] = []
    by_slot: dict[tuple[str, int, str], list[dict[str, Any]]] = {}

    for idx, p in enumerate(proposals):
        pid = str(p.get("proposal_id") or f"proposal-{idx + 1}")
        orig = str(p.get("original_selector") or "")
        new = str(p.get("new_selector") or "").strip()
        if not bool(p.get("verified")):
            results[idx] = _make_skipped(pid, orig, new, "not_verified")
            continue
        try:
            conf = float(p.get("confidence") or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        if not math.isfinite(conf) or conf < min_confidence:
            results[idx] = _make_skipped(pid, orig, new, "low_confidence")
            continue
        if not new or new == orig:
            results[idx] = _make_skipped(pid, orig, new, "invalid_or_noop_selector")
            continue
        if any(new.startswith(pfx) for pfx in _CANONICAL_PREFIXES):
            results[idx] = _make_skipped(pid, orig, new, "canonical_selector_not_executable")
            continue
        spec = p.get("locator_spec")
        if isinstance(spec, Mapping) and spec.get("chain"):
            results[idx] = _make_skipped(pid, orig, new, "chained_locator_call")
            continue
        site = _extract_site(p.get("defined_at")) or _extract_site(p.get("invoked_at"))
        if site is None:
            results[idx] = _make_skipped(pid, orig, new, "missing_call_site")
            continue
        raw_file, target_line = site
        candidate_path = Path(raw_file)
        resolved = (
            candidate_path.resolve()
            if candidate_path.is_absolute()
            else (root / candidate_path).resolve()
        )
        if (
            not resolved.is_relative_to(root)
            or not resolved.is_file()
            or resolved.suffix != ".py"
            or resolved.is_relative_to(framework_dir)
        ):
            results[idx] = _make_skipped(
                pid,
                orig,
                new,
                "unsafe_or_missing_target_file",
                target_file=raw_file.replace("\\", "/"),
                target_line=target_line,
            )
            continue

        rel_file = resolved.relative_to(root).as_posix()
        item = {
            "idx": idx,
            "pid": pid,
            "orig": orig,
            "new": new,
            "rel_file": rel_file,
            "resolved": resolved,
            "line": target_line,
            "locator_kind": str(p.get("locator_kind") or "css"),
            "locator_spec": spec if isinstance(spec, Mapping) else None,
        }
        eligible.append(item)
        by_slot.setdefault((rel_file, target_line, orig), []).append(item)

    # 去重与冲突裁决
    per_file: dict[str, list[dict[str, Any]]] = {}
    for items in by_slot.values():
        distinct_new = {it["new"] for it in items}
        if len(distinct_new) > 1:
            for it in items:
                results[it["idx"]] = _make_skipped(
                    it["pid"],
                    it["orig"],
                    it["new"],
                    "conflicting_proposals",
                    target_file=it["rel_file"],
                    target_line=it["line"],
                )
            continue
        first = items[0]
        per_file.setdefault(first["rel_file"], []).append(first)
        for dup in items[1:]:
            results[dup["idx"]] = _make_skipped(
                dup["pid"],
                dup["orig"],
                dup["new"],
                "duplicate_proposal",
                target_file=dup["rel_file"],
                target_line=dup["line"],
            )

    applied_files: list[str] = []
    for rel_file, items in sorted(per_file.items()):
        resolved = items[0]["resolved"]
        try:
            with resolved.open("r", encoding="utf-8", newline="") as f:
                original_source = f.read()
        except (OSError, UnicodeDecodeError):
            logger.warning("读取目标源码失败（跳过）：%s", rel_file, exc_info=True)
            for it in items:
                results[it["idx"]] = _make_skipped(
                    it["pid"],
                    it["orig"],
                    it["new"],
                    "file_read_error",
                    target_file=rel_file,
                    target_line=it["line"],
                )
            continue

        # 缓存同一源码文本的 CST 与元数据，供初始快照与连续跳过提案复用
        parsed_cache: _ParsedSource | None = None
        parse_failed_source: str | None = None
        try:
            parsed_cache = _parse_source_with_metadata(cst, original_source)
        except Exception:  # noqa: BLE001 - 解析失败交由单条补丁报告 cst_parse_failed
            logger.warning("LibCST 解析目标文件失败（跳过）：%s", rel_file, exc_info=True)
            parse_failed_source = original_source

        # 在单文件循环前冻结初始常量引用计数表，防止 --patch-multi-ref 后续轮次误改共享常量
        if parsed_cache is not None:
            frozen_mod_refs, frozen_cls_refs = _snapshot_initial_constant_refs(
                cst, original_source, rel_file, parsed=parsed_cache
            )
        else:
            frozen_mod_refs, frozen_cls_refs = {}, {}

        # 同文件按目标行号降序应用，并按历史修改顺序依次变换坐标系避免行号漂移
        items_desc = sorted(items, key=lambda it: it["line"], reverse=True)
        working_source = original_source
        file_results: list[tuple[int, PatchResult]] = []
        line_shifts: list[tuple[int, int]] = []  # (edit_start_line, delta)
        for it in items_desc:
            effective_line = it["line"]
            for edit_line, delta in line_shifts:
                if edit_line < effective_line:
                    effective_line += delta

            if working_source == parse_failed_source:
                file_results.append(
                    (
                        it["idx"],
                        _make_skipped(
                            it["pid"],
                            it["orig"],
                            it["new"],
                            "cst_parse_failed",
                            target_file=rel_file,
                            target_line=it["line"],
                        ),
                    )
                )
                continue

            if parsed_cache is None or parsed_cache.source != working_source:
                try:
                    parsed_cache = _parse_source_with_metadata(cst, working_source)
                except Exception:  # noqa: BLE001 - 源码解析失败保守跳过
                    logger.warning("LibCST 解析目标文件失败（跳过）：%s", rel_file, exc_info=True)
                    parsed_cache = None
                    parse_failed_source = working_source
                    file_results.append(
                        (
                            it["idx"],
                            _make_skipped(
                                it["pid"],
                                it["orig"],
                                it["new"],
                                "cst_parse_failed",
                                target_file=rel_file,
                                target_line=it["line"],
                            ),
                        )
                    )
                    continue

            working_source, res, edit_start_line, line_delta = _patch_single_proposal_in_source(
                cst,
                working_source,
                proposal_id=it["pid"],
                rel_file=rel_file,
                target_line=effective_line,
                original_line=it["line"],
                original_selector=it["orig"],
                new_selector=it["new"],
                locator_kind=it["locator_kind"],
                locator_spec=it["locator_spec"],
                patch_multi_ref=patch_multi_ref,
                frozen_module_refs=frozen_mod_refs,
                frozen_class_refs=frozen_cls_refs,
                parsed=parsed_cache,
            )
            if res.status == "applied" and edit_start_line is not None and line_delta != 0:
                line_shifts.append((edit_start_line, line_delta))
            file_results.append((it["idx"], res))

        has_applied = any(res.status == "applied" for _, res in file_results)
        if has_applied and working_source != original_source:
            # 写盘前强制 ast.parse 语法门禁：失败绝不写盘、回滚该文件并标记 syntax_check_failed
            try:
                ast.parse(working_source)
            except SyntaxError:
                logger.warning("LibCST 补丁语法校验失败，已回滚不写盘：%s", rel_file, exc_info=True)
                for idx_i, res in file_results:
                    if res.status == "applied":
                        results[idx_i] = _make_skipped(
                            res.proposal_id,
                            res.original_selector,
                            res.new_selector,
                            "syntax_check_failed",
                            target_file=res.target_file,
                            target_line=res.target_line,
                            constant_name=res.constant_name,
                            constant_refs=res.constant_refs,
                        )
                    else:
                        results[idx_i] = res
                continue

            if not dry_run:
                try:
                    _atomic_write_text(resolved, working_source)
                except OSError:
                    logger.warning("原子写回目标文件失败（跳过）：%s", rel_file, exc_info=True)
                    for idx_i, res in file_results:
                        if res.status == "applied":
                            results[idx_i] = _make_skipped(
                                res.proposal_id,
                                res.original_selector,
                                res.new_selector,
                                "file_write_error",
                                target_file=res.target_file,
                                target_line=res.target_line,
                                constant_name=res.constant_name,
                                constant_refs=res.constant_refs,
                            )
                        else:
                            results[idx_i] = res
                    continue
            applied_files.append(rel_file)

        for idx_i, res in file_results:
            results[idx_i] = res

    final_results = tuple(r for r in results if r is not None)
    return PatchBatchReport(
        libcst_available=True,
        applied_files=tuple(applied_files),
        results=final_results,
    )
