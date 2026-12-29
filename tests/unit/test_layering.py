# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""架构守卫测试 —— 分层倒置护栏（源码级 AST 静态扫描）。

**不变量**（源码级静态扫描；判定走 AST，注释 / docstring / 字符串里的路径名不算）：

- `llm/`、`knowledge/`：不得反向 import `selfheal.agent`（`llm/io.py` 反向依赖
  `agent.dom` 构建精简 DOM 即属此类）。
- `engine/`（能力建设层）、`collect/`（数据采集层）：不得 import 上层
  `selfheal.agent` / `selfheal.knowledge` / `selfheal.reporting`（DTO 与装配点若落在
  引擎层，`import selfheal.engine.*` 会在 import 期拉起整个 Agent 层）。
- `dom/`（中立 DOM 工具包）：不得 import 任何业务层（agent / knowledge / reporting /
  engine / collect）——否则 engine 与 collect 会经由 dom 被动拉起上层，护栏被绕过。

**为什么用 AST 而非正则**：正则会把注释与 docstring 里出现的模块名误判为违规
（本文件自身、`llm/io.py` 的历史说明都提到过旧路径）；AST 只看真实的 Import / ImportFrom
节点，且 `if TYPE_CHECKING:` 内的导入同样计入（它照样表达跨层依赖）。

护栏自身有自检用例（`test_guard_detects_violation`）：确保扫描器真能拦截违规，
避免"空转的绿色"。
"""

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SRC = Path(__file__).resolve().parents[2] / "src" / "selfheal"

# 层 → 禁止 import 的包（按"包或子模块"前缀匹配）
_FORBIDDEN: dict[str, tuple[str, ...]] = {
    "agent": (
        "selfheal.plugin",
        "selfheal.engine",
    ),
    "llm": (
        "selfheal.agent",
        "selfheal.plugin",
        "selfheal.reporting",
        "selfheal.engine",
        "selfheal.collect",
    ),
    "knowledge": (
        "selfheal.agent",
        "selfheal.plugin",
        "selfheal.reporting",
        "selfheal.engine",
        "selfheal.collect",
    ),
    "engine": (
        "selfheal.agent",
        "selfheal.knowledge",
        "selfheal.reporting",
        "selfheal.plugin",
        "selfheal.llm",
    ),
    "collect": (
        "selfheal.agent",
        "selfheal.knowledge",
        "selfheal.reporting",
        "selfheal.plugin",
        "selfheal.llm",
    ),
    "dom": (
        "selfheal.agent",
        "selfheal.knowledge",
        "selfheal.reporting",
        "selfheal.engine",
        "selfheal.collect",
        "selfheal.plugin",
        "selfheal.llm",
    ),
    "reporting": (
        "selfheal.agent",
        "selfheal.plugin",
        "selfheal.engine",
        "selfheal.knowledge",
        "selfheal.llm",
    ),
}

# reporting/ 层按文件精细例外：仅 reporting/evidence.py 允许消费 collect/collector.py（如 ElementClip）
_REPORTING_COLLECT_ALLOWED: dict[str, tuple[str, ...]] = {
    "reporting/evidence.py": ("selfheal.collect.collector",),
}

# pytest11 插件顶层禁区（守住 Stage 5 B7：默认休眠顶层零重导入）
_PYTEST_PLUGIN_TOP_LEVEL_FORBIDDEN: tuple[str, ...] = (
    "playwright",
    "PIL",
    "libcst",
    "fastembed",
    "openai",
    "numpy",
    "bs4",
    "pydantic",
    "yaml",
    "selfheal",
)

# contracts.py 保持中立纯标准库契约（不得依赖任何业务层或重型第三方库）
_CONTRACTS_FORBIDDEN: tuple[str, ...] = (
    "selfheal",
    "playwright",
    "pydantic",
    "yaml",
    "PIL",
    "numpy",
    "libcst",
    "openai",
    "fastembed",
    "bs4",
)


def _package_for_path(path: Path) -> str:
    """将 src/selfheal/.../*.py 映射为所属包名（用于解析相对导入）。"""
    rel_parts = path.relative_to(_SRC.parent).with_suffix("").parts
    return ".".join(rel_parts[:-1])


def _resolve_relative_import(node: ast.ImportFrom, package: str | None) -> list[str]:
    """把 ImportFrom（含 level >= 2 跨包相对导入）解析为目标绝对模块名列表。"""
    if node.level == 0:
        return [node.module or ""]
    if package is None:
        if node.level == 1:
            return []
        # 未提供包名但 level >= 2：假定处于 selfheal 下的子层包，向根解析以便片段自检生效
        pkg_parts = ("selfheal", *("_" for _ in range(node.level - 1)))
    else:
        pkg_parts = tuple(part for part in package.split(".") if part)
    up = node.level - 1
    base = pkg_parts[: len(pkg_parts) - up] if up < len(pkg_parts) else ()
    if node.module:
        return [".".join((*base, node.module))]
    resolved: list[str] = []
    for alias in node.names:
        if alias.name == "*":
            if base:
                resolved.append(".".join(base))
        else:
            resolved.append(".".join((*base, alias.name)))
    return resolved


def _imported_modules(source: str, *, package: str | None = None) -> list[tuple[int, str]]:
    """源码文本里全部导入（绝对导入 + 解析后的相对导入）的 (行号, 模块名)。"""
    tree = ast.parse(source)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.extend(
                (node.lineno, resolved) for resolved in _resolve_relative_import(node, package)
            )
    return found


def _matches_prefix(module: str, prefixes: tuple[str, ...]) -> bool:
    return any(module == pfx or module.startswith(f"{pfx}.") for pfx in prefixes)


def _hits(
    source: str,
    forbidden: tuple[str, ...],
    *,
    package: str | None = None,
) -> list[tuple[int, str]]:
    """源码文本里命中禁止清单的导入（行号, 模块名），按出现顺序返回。"""
    return [
        (lineno, module)
        for lineno, module in _imported_modules(source, package=package)
        if _matches_prefix(module, forbidden)
    ]


def _check_reporting_collect_imports(
    source: str,
    rel_posix: str,
    *,
    package: str | None = None,
) -> list[str]:
    """检查 reporting/ 文件对 selfheal.collect 的精细边界。"""
    allowed = _REPORTING_COLLECT_ALLOWED.get(rel_posix, ())
    violations: list[str] = []
    for lineno, module in _imported_modules(source, package=package):
        if not _matches_prefix(module, ("selfheal.collect",)):
            continue
        if allowed and _matches_prefix(module, allowed):
            continue
        violations.append(f"{rel_posix}:{lineno} -> {module}")
    return violations


def _scan_layer(layer: str) -> list[str]:
    """扫描某层全部 .py，返回 "相对路径:行号 -> 模块" 形式的违规清单（空列表 = 合规）。"""
    forbidden = _FORBIDDEN[layer]
    violations: list[str] = []
    for path in sorted((_SRC / layer).rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        pkg = _package_for_path(path)
        src = path.read_text(encoding="utf-8")
        for lineno, module in _hits(src, forbidden, package=pkg):
            violations.append(f"{rel}:{lineno} -> {module}")
    return violations


def _is_type_checking_guard(node: ast.If) -> bool:
    """判定是否为 `if TYPE_CHECKING:` 或 `if typing.TYPE_CHECKING:` 静态类型分支。"""
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _check_zero_heavy_top_level_imports(
    source: str,
    label: str,
    *,
    allow_type_checking: bool = False,
) -> list[str]:
    """检查模块顶层是否引入重型库 / selfheal 业务层 / 任意顶层相对导入。"""
    tree = ast.parse(source)
    bad: list[str] = []

    def _collect_top(nodes) -> None:
        for node in nodes:
            if isinstance(node, ast.Import):
                bad.extend(
                    f"{label}:{node.lineno} -> {alias.name}"
                    for alias in node.names
                    if _matches_prefix(alias.name, _PYTEST_PLUGIN_TOP_LEVEL_FORBIDDEN)
                )
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    target = f"{'.' * node.level}{node.module or ''}"
                    bad.append(f"{label}:{node.lineno} -> relative import ({target})")
                else:
                    mod = node.module or ""
                    if _matches_prefix(mod, _PYTEST_PLUGIN_TOP_LEVEL_FORBIDDEN):
                        bad.append(f"{label}:{node.lineno} -> {mod}")
            elif isinstance(node, ast.If):
                if not (allow_type_checking and _is_type_checking_guard(node)):
                    _collect_top(node.body)
                _collect_top(node.orelse)
            elif isinstance(node, (ast.Try, ast.With)):
                _collect_top(getattr(node, "body", ()))
                _collect_top(getattr(node, "orelse", ()))
                _collect_top(getattr(node, "finalbody", ()))
                for handler in getattr(node, "handlers", ()):
                    _collect_top(handler.body)

    _collect_top(tree.body)
    return bad


@pytest.mark.parametrize("layer", sorted(_FORBIDDEN))
def test_layer_does_not_import_upper_layers(layer):
    """各层不得反向 import 上层（分层倒置护栏，见模块 docstring）。"""
    violations = _scan_layer(layer)
    assert violations == [], f"{layer}/ 层出现反向依赖（分层倒置）: {violations}"


def test_reporting_only_evidence_may_import_collector():
    """reporting/ 精细守卫：除 reporting/evidence.py 仅允许引用 collect/collector.py 外，其余一律禁止 import selfheal.collect。"""
    violations: list[str] = []
    for path in sorted((_SRC / "reporting").rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        pkg = _package_for_path(path)
        violations.extend(
            _check_reporting_collect_imports(path.read_text(encoding="utf-8"), rel, package=pkg)
        )
    assert violations == [], f"reporting/ 层出现越界引用 selfheal.collect: {violations}"


def test_guard_detects_violation():
    """护栏自检：导入违规必须被拦下，而 docstring / 注释 / 同包相对导入里的同名字样不算。

    没有这条用例，"扫描器写错 → 恒绿"的分层失守不会被任何测试发现。
    """
    source = (
        '"""engine 层不该 `from selfheal.agent import x`——这里只是文档文字，不算违规。"""\n'
        "# 注释里的 selfheal.knowledge 同样不算\n"
        "import selfheal.knowledge.store\n"
        "from selfheal.reporting import hooks\n"
        "from .sibling import helper\n"
        "from __future__ import annotations\n"
    )
    hits = _hits(source, _FORBIDDEN["engine"])
    assert [module for _, module in hits] == ["selfheal.knowledge.store", "selfheal.reporting"]
    assert [lineno for lineno, _ in hits] == [3, 4]


def test_guard_detects_relative_cross_layer_violation():
    """护栏自检：level >= 2 相对导入跨层违规必须被准确解析并拦截，同层向上回退不误报。"""
    engine_src = (
        "from .popup_guard import PopupGuard\n"
        "from ..agent.orchestrator import SelfHealOrchestrator\n"
        "from .. import knowledge\n"
    )
    engine_hits = _hits(engine_src, _FORBIDDEN["engine"], package="selfheal.engine")
    assert [mod for _, mod in engine_hits] == [
        "selfheal.agent.orchestrator",
        "selfheal.knowledge",
    ]

    # agent/strategies/ 中 `from ..context` 仍属于 agent 层（合法），但 `from ...plugin` / `from ... import engine` 违规
    strat_src = (
        "from ..context import HealingContext\n"
        "from ...plugin import pytest_plugin\n"
        "from ... import engine\n"
    )
    strat_hits = _hits(strat_src, _FORBIDDEN["agent"], package="selfheal.agent.strategies")
    assert [mod for _, mod in strat_hits] == ["selfheal.plugin", "selfheal.engine"]

    # reporting/ 精细守卫：非 evidence.py 通过相对导入引用 collect 同样被拦；evidence.py 引用非 collector 子模块也被拦
    assert _check_reporting_collect_imports(
        "from ..collect.collector import ElementClip\n",
        "reporting/dashboard.py",
        package="selfheal.reporting",
    ) == ["reporting/dashboard.py:1 -> selfheal.collect.collector"]
    assert (
        _check_reporting_collect_imports(
            "from ..collect.collector import ElementClip\n",
            "reporting/evidence.py",
            package="selfheal.reporting",
        )
        == []
    )
    assert _check_reporting_collect_imports(
        "from ..collect import other\n",
        "reporting/evidence.py",
        package="selfheal.reporting",
    ) == ["reporting/evidence.py:1 -> selfheal.collect"]


def test_guard_ignores_layer_internal_and_unrelated_imports():
    """层内互引与无关依赖（stdlib / config / dom / contracts）不误报——护栏只拦跨层反向依赖。"""
    source = (
        "import ast\n"
        "from selfheal.config import Settings\n"
        "from selfheal.contracts import HealOutcome\n"
        "from selfheal.dom import Element\n"
        "from selfheal.engine.popup_guard import PopupGuard\n"
    )
    assert _hits(source, _FORBIDDEN["engine"], package="selfheal.engine") == []


def test_contracts_and_config_stay_neutral():
    """contracts.py 保持纯标准库中立 DTO；config.py 不得反向依赖任何 selfheal 业务层。"""
    contracts_src = (_SRC / "contracts.py").read_text(encoding="utf-8")
    assert _hits(contracts_src, _CONTRACTS_FORBIDDEN, package="selfheal") == []

    config_src = (_SRC / "config.py").read_text(encoding="utf-8")
    assert _hits(config_src, ("selfheal",), package="selfheal") == []


def test_pytest_plugin_has_zero_heavy_top_level_imports():
    """pytest11 插件及其包入口顶层零重导入、零顶层相对导入。

    - `plugin/pytest_plugin.py` 与 `selfheal/__init__.py` 严格禁止一切顶层重库/selfheal/相对导入；
    - `plugin/__init__.py` 运行时顶层零重导入与零相对导入（仅允许 `if TYPE_CHECKING:` 静态类型注释配合 PEP 562 懒导出）。
    """
    entries = (
        (_SRC / "plugin" / "pytest_plugin.py", "plugin/pytest_plugin.py", False),
        (_SRC / "__init__.py", "selfheal/__init__.py", False),
        (_SRC / "plugin" / "__init__.py", "plugin/__init__.py", True),
    )
    violations: list[str] = []
    for path, label, allow_tc in entries:
        violations.extend(
            _check_zero_heavy_top_level_imports(
                path.read_text(encoding="utf-8"),
                label,
                allow_type_checking=allow_tc,
            )
        )
    assert violations == [], f"插件/包入口顶层出现重型、selfheal 或相对导入: {violations}"


def test_guard_rejects_top_level_relative_imports_in_plugin_entries():
    """守卫自检：顶层相对导入在插件入口检查中必须被拦截。"""
    bad_src = "from . import healing_page\nfrom ..config import Settings\n"
    hits = _check_zero_heavy_top_level_imports(bad_src, "plugin/pytest_plugin.py")
    assert len(hits) == 2
    assert all("relative import" in item for item in hits)
