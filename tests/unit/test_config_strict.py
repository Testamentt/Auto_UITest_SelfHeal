# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""配置严格性测试：extra=forbid 全层下发 + 阈值/dim 校验。

另含低优先级用例：viewport 键名白名单 / embedding.method 能力清单，
以及相对路径以项目根解析。
"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from selfheal.config import BrowserConfig, EmbeddingConfig, HealingConfig, Settings, load_settings

pytestmark = pytest.mark.unit

EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "settings.example.yaml"


def test_example_settings_yaml_loads():
    """配置示例文件必须始终通过严格校验（防文档与模型漂移）。"""
    assert isinstance(load_settings(EXAMPLE), Settings)


def test_nested_unknown_key_rejected():
    """嵌套段（healing:）里的拼错/多余键必须报错，而非被静默丢弃。"""
    with pytest.raises(ValidationError):
        Settings.model_validate({"healing": {"dryrun": True}})


def test_top_level_unknown_key_rejected():
    """顶层未建模字段报错（execution/reporting 段不得出现）。"""
    with pytest.raises(ValidationError):
        Settings.model_validate({"execution": {"timeout": 1}})


def test_global_threshold_out_of_range_rejected():
    """全局三阈值补 [0,1] 值域校验（负数=全采纳垃圾修复，>1=永不采纳）。"""
    for field in ("confidence_threshold", "early_accept_threshold", "llm_diagnose_threshold"):
        with pytest.raises(ValidationError):
            HealingConfig(**{field: -0.1})
        with pytest.raises(ValidationError):
            HealingConfig(**{field: 1.1})


def test_embedding_dim_must_be_positive():
    """dim 非正整数在加载期拒绝（0 → NgramEmbedding 取模除零，负数 → 负索引错向量）。"""
    with pytest.raises(ValidationError):
        EmbeddingConfig(dim=0)
    with pytest.raises(ValidationError):
        EmbeddingConfig(dim=-3)
    assert EmbeddingConfig(dim=1).dim == 1


# --- viewport 键名白名单 + embedding.method 能力清单 ---


def test_viewport_default_and_valid_values_keep_dict_shape():
    """默认视口与显式合法配置照常通过，且仍是**普通 dict**（engine 直接交给 new_context）。"""
    assert BrowserConfig().viewport == {"width": 1280, "height": 800}
    cfg = BrowserConfig(viewport={"width": 1920, "height": 1080})
    assert isinstance(cfg.viewport, dict)
    assert cfg.viewport == {"width": 1920, "height": 1080}
    assert Settings.model_validate(
        {"browser": {"viewport": {"width": 800, "height": 600}}}
    ).browser.viewport == {
        "width": 800,
        "height": 600,
    }


def test_viewport_typo_key_rejected():
    """`wdith` 这类拼错键必须报错——裸 dict 会静默放行，Playwright 退回默认视口。"""
    with pytest.raises(ValidationError, match="未知键"):
        BrowserConfig(viewport={"wdith": 1280, "height": 800})
    with pytest.raises(ValidationError, match="未知键"):
        Settings.model_validate({"browser": {"viewport": {"width": 1280, "hight": 800}}})


def test_viewport_missing_or_invalid_size_rejected():
    """缺字段 / 非正尺寸 / bool 都在加载期拒绝（0 与负值会让 Playwright 直接报错或行为未定义）。"""
    for bad in (
        {"width": 1280},
        {"height": 800},
        {},
        {"width": 0, "height": 800},
        {"width": -1, "height": 8},
    ):
        with pytest.raises(ValidationError):
            BrowserConfig(viewport=bad)
    with pytest.raises(ValidationError):
        BrowserConfig(viewport={"width": "1280", "height": 800})
    with pytest.raises(ValidationError):
        BrowserConfig(viewport={"width": True, "height": 800})


def test_embedding_method_literal_rejects_unknown_spelling():
    """method 收敛为 Literal，拼错（ngarm）加载期即报错，不再被当字符串放行。"""
    with pytest.raises(ValidationError):
        EmbeddingConfig(method="ngarm")
    with pytest.raises(ValidationError):
        Settings.model_validate({"embedding": {"method": "text-embedding-3"}})


def test_embedding_fastembed_enabled_in_stage3():
    """阶段 3 解锁 fastembed：接受 ngram / fastembed 与 model_name/cache_dir/local_files_only。"""
    assert EmbeddingConfig(method="ngram").method == "ngram"
    cfg = EmbeddingConfig(method="fastembed")
    assert cfg.method == "fastembed"
    assert cfg.model_name == "BAAI/bge-small-zh-v1.5"
    assert cfg.cache_dir is None
    assert cfg.local_files_only is False
    loaded = Settings.model_validate(
        {"embedding": {"method": "fastembed", "local_files_only": True}}
    )
    assert loaded.embedding.method == "fastembed"
    assert loaded.embedding.local_files_only is True


# --- 相对路径以项目根解析（换 CWD 不分叉） ---


def test_relative_paths_resolved_against_project_root_regardless_of_cwd(tmp_path, monkeypatch):
    """换工作目录后，同一份配置解析出的路径仍指向项目根（不再随 CWD 分叉）。"""
    from selfheal.config import PROJECT_ROOT

    cfg = tmp_path / "settings.yaml"
    cfg.write_text(
        "browser:\n  trace_dir: reports/traces\nknowledge:\n  path: .cache/knowledge.db\n",
        encoding="utf-8",
    )
    first = load_settings(cfg)
    assert Path(first.browser.trace_dir).is_absolute()
    assert Path(first.knowledge.path).is_absolute()
    assert Path(first.browser.trace_dir) == (PROJECT_ROOT / "reports/traces").resolve()
    assert Path(first.knowledge.path) == (PROJECT_ROOT / ".cache" / "knowledge.db").resolve()

    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    second = load_settings(cfg)
    assert second.browser.trace_dir == first.browser.trace_dir
    assert second.knowledge.path == first.knowledge.path


def test_relative_paths_from_example_resolve_to_project_root():
    """仓库示例配置（settings.example.yaml）的相对路径同样落在项目根，而非 CWD。"""
    from selfheal.config import PROJECT_ROOT

    loaded = load_settings(EXAMPLE)
    assert Path(loaded.browser.trace_dir) == (PROJECT_ROOT / "reports" / "traces").resolve()
    assert Path(loaded.knowledge.path) == (PROJECT_ROOT / ".cache" / "knowledge.db").resolve()


def test_explicit_absolute_paths_are_left_untouched(tmp_path):
    """显式绝对路径原样保留（用户有意指向仓库外时不得被"纠正"）。"""
    db = tmp_path / "shared" / "knowledge.db"
    cfg = tmp_path / "settings.yaml"
    cfg.write_text(
        f"browser:\n  trace_dir: {tmp_path.as_posix()}/my-traces\n"
        f"knowledge:\n  path: {db.as_posix()}\n",
        encoding="utf-8",
    )
    loaded = load_settings(cfg)
    assert Path(loaded.knowledge.path) == db
    assert Path(loaded.browser.trace_dir) == tmp_path / "my-traces"


def test_missing_config_file_also_resolves_paths(tmp_path, monkeypatch):
    """配置文件缺失时的默认配置同样按项目根解析（换 CWD 也不分叉）。"""
    from selfheal.config import PROJECT_ROOT

    monkeypatch.chdir(tmp_path)
    loaded = load_settings(tmp_path / "nope.yaml")
    assert Path(loaded.browser.trace_dir) == (PROJECT_ROOT / "reports" / "traces").resolve()


def test_programmatic_settings_keep_literal_relative_defaults():
    """直接构造的 Settings() 不做隐式改写——只有 load_settings 有"项目根"语境。"""
    assert Settings().knowledge.path == ".cache/knowledge.db"
    assert Settings().browser.trace_dir == "reports/traces"


_ALL_PATH_FIELD_CASES = [
    ("browser", "trace_dir", "reports/custom-traces"),
    ("browser", "evidence_dir", "reports/custom-evidence"),
    ("knowledge", "path", ".cache/custom-kb.db"),
    ("replay", "cache_dir", ".cache/custom-replay"),
    ("embedding", "cache_dir", ".cache/custom-embed"),
]


def test_path_fields_registry_matches_parametrized_cases():
    """防止 config._PATH_FIELDS 新增路径字段却遗漏参数化覆盖。"""
    from selfheal.config import _PATH_FIELDS

    assert tuple((sec, fld) for sec, fld, _ in _ALL_PATH_FIELD_CASES) == _PATH_FIELDS


@pytest.mark.parametrize(("section", "field", "rel_value"), _ALL_PATH_FIELD_CASES)
def test_all_path_fields_resolve_relative_against_project_root(
    section, field, rel_value, tmp_path, monkeypatch
):
    """全部 5 个 _PATH_FIELDS 相对路径在任意 CWD 下均解析到 PROJECT_ROOT。"""
    from selfheal.config import PROJECT_ROOT

    cfg = tmp_path / "all_paths.yaml"
    cfg.write_text(f"{section}:\n  {field}: {rel_value}\n", encoding="utf-8")
    elsewhere = tmp_path / "other_cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    loaded = load_settings(cfg, load_env=False)
    resolved = getattr(getattr(loaded, section), field)
    assert Path(resolved) == (PROJECT_ROOT / rel_value).resolve()


@pytest.mark.parametrize(("section", "field", "_rel_value"), _ALL_PATH_FIELD_CASES)
def test_all_path_fields_preserve_explicit_absolute_paths(section, field, _rel_value, tmp_path):
    """全部 5 个 _PATH_FIELDS 显式绝对路径原样保留不被改写。"""
    target = tmp_path / f"abs_{section}_{field}"
    cfg = tmp_path / "abs_paths.yaml"
    cfg.write_text(f"{section}:\n  {field}: {target.as_posix()}\n", encoding="utf-8")

    loaded = load_settings(cfg, load_env=False)
    actual = getattr(getattr(loaded, section), field)
    assert Path(actual) == target


def test_embedding_cache_dir_none_is_not_rewritten(tmp_path, monkeypatch):
    """embedding.cache_dir 为 None（默认或显式 null）时原样保留，不拼接项目根。"""
    cfg = tmp_path / "embed_none.yaml"
    cfg.write_text("embedding:\n  cache_dir: null\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    loaded = load_settings(cfg, load_env=False)
    assert loaded.embedding.cache_dir is None
