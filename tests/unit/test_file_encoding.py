"""文件编码契约守卫 —— 全仓文本文件统一 UTF-8（无 BOM）。

两条硬断言：
1. 文本文件必须能按 **UTF-8 严格解码**（防止 GBK / GB18030 / UTF-16 导致中文乱码）。
2. 文件**不得带 UTF-8 BOM**（`\\ufeff`），防止污染首行 shebang、YAML 首个键名或 Markdown 标题。

扫描范围：`git ls-files` + `git ls-files --others --exclude-standard`（覆盖未提交新文件），
跳过 `LICENSE` 与 `docs/archive/`。
"""

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]

_PY_SUFFIXES = (".py",)
_HTML_SUFFIXES = (".md", ".html")
_HASH_SUFFIXES = (
    ".yml",
    ".yaml",
    ".toml",
    ".example",
    ".cfg",
    ".ini",
    ".sh",
    ".txt",
    ".json",
    ".jsonl",
    ".ps1",
)
_HASH_NAMES = (".gitignore", ".gitattributes", ".editorconfig")

_SKIP_PREFIXES = ("docs/archive/",)
_SKIP_NAMES = ("LICENSE",)

_BOM = b"\xef\xbb\xbf"

KIND_ENCODING = "encoding"
KIND_BOM = "bom"


def _git_paths(*args: str) -> list[str]:
    """调用 git 列出文件（`-z` 避免中文路径被转义；`check=True` 杜绝无 .git 静默空列表）。"""
    out = subprocess.run(
        ["git", *args, "-z"],
        cwd=_ROOT,
        capture_output=True,
        check=True,
    ).stdout
    return [item for item in out.decode("utf-8").split("\0") if item]


def _iter_text_files():
    """仓库全部需检查的文本文件（tracked + 未提交的新文件）。"""
    seen: set[str] = set()
    for rel in _git_paths("ls-files") + _git_paths("ls-files", "--others", "--exclude-standard"):
        if rel in seen:
            continue
        seen.add(rel)
        if rel in _SKIP_NAMES or any(rel.startswith(p) for p in _SKIP_PREFIXES):
            continue
        if not (
            rel.endswith(_PY_SUFFIXES)
            or rel.endswith(_HTML_SUFFIXES)
            or rel.endswith(_HASH_SUFFIXES)
            or Path(rel).name in _HASH_NAMES
        ):
            continue
        path = _ROOT / rel
        if path.is_file():
            yield rel, path


def check_encoding(rel: str, raw: bytes) -> list[tuple[str, str]]:
    """检查单个文件的 UTF-8 解码与 BOM，返回 [(类别, 说明)]（空列表 = 合规）。"""
    problems: list[tuple[str, str]] = []
    if raw.startswith(_BOM):
        problems.append((KIND_BOM, f"{rel}: 带 UTF-8 BOM（首字节 EF BB BF）"))
        raw = raw[len(_BOM) :]
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        problems.append(
            (
                KIND_ENCODING,
                f"{rel}: 无法按 UTF-8 解码（{exc.reason}，字节偏移 {exc.start}）",
            )
        )
    return problems


def check_text_file(rel: str, raw: bytes) -> list[tuple[str, str]]:
    """检查单个文件的编码契约（UTF-8 无 BOM）。"""
    return check_encoding(rel, raw)


def _sweep(kind: str) -> list[str]:
    """全仓扫描，挑出指定类别的问题（同时断言扫描文件集非空，杜绝静默绿灯）。"""
    files = list(_iter_text_files())
    assert files, "全仓文本文件扫描结果为空（请检查 .git 元数据或 git ls-files 可用性）"
    return [
        message
        for rel, path in files
        for problem_kind, message in check_text_file(rel, path.read_bytes())
        if problem_kind == kind
    ]


def test_files_decode_as_utf8():
    """全仓文本文件必须能按 UTF-8 严格解码（GBK / GB18030 / UTF-16 存盘一律失败）。"""
    failures = _sweep(KIND_ENCODING)
    assert not failures, "以下文件不是合法 UTF-8：\n  " + "\n  ".join(failures)


def test_files_have_no_bom():
    """全仓文本文件不得带 UTF-8 BOM。"""
    failures = _sweep(KIND_BOM)
    assert not failures, "以下文件带 BOM，请另存为「UTF-8 无 BOM」：\n  " + "\n  ".join(failures)


def test_guard_detects_gbk_file():
    """守卫自检：按 GBK 存盘的中文文件必须被判为编码违规。"""
    raw = "# 中文注释\n".encode("gbk")
    kinds = [kind for kind, _ in check_text_file("gbk.py", raw)]
    assert KIND_ENCODING in kinds


def test_guard_detects_bom():
    """守卫自检：带 BOM 的文件必须被判为违规。"""
    raw = _BOM + "# 标题\n".encode()
    kinds = [kind for kind, _ in check_text_file("bom.md", raw)]
    assert KIND_BOM in kinds


def test_guard_allows_plain_utf8_without_declaration():
    """无首行编码声明的普通 UTF-8（无 BOM）文件应正常通过。"""
    cases = {
        "plain.py": '"""普通模块"""\nx = "中文"\n'.encode(),
        "plain.md": "# 标题\n正文\n".encode(),
        "plain.yml": "name: 示例\n".encode(),
    }
    for rel, raw in cases.items():
        assert check_text_file(rel, raw) == [], rel
