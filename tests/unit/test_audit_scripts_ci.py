# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""单元测试：脚本 / CI / 架构与编码守卫审计修复回归覆盖。

覆盖范围：
- P0-5 `scripts/knowledge_admin.py`：只读/WAL、空库守卫、`BEGIN IMMEDIATE` + 二次条件守卫、
  dry-run 只读探测、原子导出、`--integrity-check` / `--vacuum`；
- P0-6 & P1-5 `scripts/propose_pr.py`：零 selfheal 顶层依赖、分支隔离与 `--only` 提交、
  `--body-file -` 与 60k 截断、表格转义/动态围栏/安全置信度；
- P0-7 & P1-8 `scripts/notify.py`：路径型凭据脱敏、64KiB 读上限、`verified` 缺键对齐、
  顶层容错永不非 0、`--dry-run`、钉钉 HMAC-SHA256 加签；
- P1-6 `.github/workflows/ci.yml`：`pr-check` 失败置 `unknown` 跳过强推、隔离 `.uploaded`；
- P1-7 & P1-8 `ab_compare` / `heal_brief` / `verify_case` / `calibrate_confidence` /
  `offline_eval` / `benchmark_probe` / `resilience_demo` 加固回归；
- `test_file_encoding.py` `check=True` 非静默失败验证。
"""

from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import ab_compare  # noqa: E402
import benchmark_probe  # noqa: E402
import calibrate_confidence  # noqa: E402
import heal_brief  # noqa: E402
import knowledge_admin as ka  # noqa: E402
import notify  # noqa: E402
import offline_eval  # noqa: E402
import propose_pr  # noqa: E402
import resilience_demo  # noqa: E402
import verify_case  # noqa: E402

from selfheal.llm.embedding import NgramEmbedding  # noqa: E402

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# P0-5: scripts/knowledge_admin.py
# ---------------------------------------------------------------------------


def _make_repairs_db(path: Path, *, with_fail_count: bool = True) -> None:
    conn = sqlite3.connect(path)
    extra_col = ", fail_count INTEGER DEFAULT 0" if with_fail_count else ""
    conn.execute(
        f"""
        CREATE TABLE repairs (
            original_selector TEXT NOT NULL,
            new_selector TEXT NOT NULL,
            strategy TEXT NOT NULL,
            confidence REAL NOT NULL,
            page_url TEXT NOT NULL,
            dom_fingerprint TEXT,
            page_fingerprint TEXT,
            repair_key TEXT,
            semantic_text TEXT,
            embedding BLOB,
            embedding_version TEXT,
            hit_count INTEGER DEFAULT 0,
            last_hit_at TEXT,
            is_verified INTEGER DEFAULT 0,
            created_at TEXT
            {extra_col}
        )
        """
    )
    conn.commit()
    conn.close()


def test_p0_5_connect_wal_and_readonly_enforcement(tmp_path):
    """写模式开启 WAL，只读模式拒绝任何写入。"""
    db = tmp_path / "kb.db"
    _make_repairs_db(db)

    wconn = ka._connect(db, readonly=False)
    try:
        mode = wconn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
    finally:
        wconn.close()

    rconn = ka._connect(db, readonly=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            rconn.execute(
                "INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url)"
                " VALUES ('#a', '#b', 'heuristic', 0.9, 'u')"
            )
    finally:
        rconn.close()


def test_p0_5_empty_db_without_repairs_table_is_safe(tmp_path):
    """无 repairs 表的空库：prune_stale / dedupe / export_cases 均安全返回 0 或空列表。"""
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()

    conn = sqlite3.connect(db)
    try:
        assert ka.prune_stale(conn, older_than_days=30, apply=True)["candidates"] == 0
        assert ka.dedupe(conn, apply=True) == {"groups": 0, "removable": 0, "applied": False}
        assert ka.export_cases(conn) == []
    finally:
        conn.close()


def test_p0_5_prune_uses_begin_immediate_secondary_guards_and_rollback(tmp_path, monkeypatch):
    """prune_stale(apply=True) 走 BEGIN IMMEDIATE + 二次守卫 SQL，拦截并发变更并在异常时 ROLLBACK。"""
    db = tmp_path / "guarded.db"
    _make_repairs_db(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url,"
        " hit_count, is_verified, created_at, fail_count)"
        " VALUES ('#v', '#v2', 'heuristic', 0.9, 'u', 0, 1, '2020-01-01T00:00:00+00:00', 5)"
    )
    conn.execute(
        "INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url,"
        " hit_count, is_verified, created_at, fail_count)"
        " VALUES ('#h', '#h2', 'heuristic', 0.9, 'u', 3, 0, '2020-01-01T00:00:00+00:00', 0)"
    )
    conn.execute(
        "INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url,"
        " hit_count, is_verified, created_at, fail_count)"
        " VALUES ('#s', '#s2', 'heuristic', 0.9, 'u', 0, 0, '2020-01-01T00:00:00+00:00', 0)"
    )
    conn.commit()

    # 模拟 TOCTOU：强行把受保护行（rowid=1 已人审、rowid=2 已命中）混入候选列表，验证二次守卫保住它们
    monkeypatch.setattr(ka, "_select_prune_candidates", lambda _c, _cut: [1, 2, 3])
    monkeypatch.setattr(ka, "_select_high_fail_candidates", lambda _c, _m: [1])

    traced: list[str] = []
    conn.set_trace_callback(traced.append)
    try:
        res = ka.prune_stale(conn, older_than_days=30, apply=True, min_fail_count=2)
    finally:
        conn.set_trace_callback(None)

    assert res["applied"] is True
    assert res["deleted"] == 1
    assert any("BEGIN IMMEDIATE" in sql.upper() for sql in traced)
    assert any("AND is_verified = 0 AND COALESCE(hit_count, 0) = 0" in sql for sql in traced)
    assert any("AND is_verified = 0 AND COALESCE(fail_count, 0) >= " in sql for sql in traced)

    remaining = [r[0] for r in conn.execute("SELECT original_selector FROM repairs ORDER BY rowid")]
    assert remaining == ["#v", "#h"]

    # 异常回滚测试：构造高失效分支在 DELETE 后抛错（通过触发器），确认整事务回滚
    conn.execute(
        "INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url,"
        " hit_count, is_verified, created_at, fail_count)"
        " VALUES ('#ok', '#ok2', 'heuristic', 0.9, 'u', 0, 0, '2020-01-01T00:00:00+00:00', 0)"
    )
    conn.execute(
        "INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url,"
        " hit_count, is_verified, created_at, fail_count)"
        " VALUES ('#boom', '#b2', 'heuristic', 0.9, 'u', 0, 0, '2026-12-01T00:00:00+00:00', 5)"
    )
    conn.execute(
        "CREATE TRIGGER abort_boom BEFORE DELETE ON repairs WHEN OLD.original_selector = '#boom'"
        " BEGIN SELECT RAISE(ABORT, 'injected failure'); END;"
    )
    conn.commit()
    monkeypatch.setattr(ka, "_select_prune_candidates", lambda _c, _cut: [4])
    monkeypatch.setattr(ka, "_select_high_fail_candidates", lambda _c, _m: [5])
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        ka.prune_stale(conn, older_than_days=30, apply=True, min_fail_count=2)
    assert conn.in_transaction is False
    # rowid=4 (#ok) 必须因 ROLLBACK 保持未被删除
    selectors_after = {r[0] for r in conn.execute("SELECT original_selector FROM repairs")}
    assert {"#ok", "#boom"} <= selectors_after
    conn.close()


def test_p0_5_dedupe_apply_runs_find_and_delete_inside_begin_immediate(tmp_path):
    """dedupe(apply=True) 在同一 BEGIN IMMEDIATE 事务内完成查重与删除。"""
    db = tmp_path / "dup.db"
    _make_repairs_db(db)
    conn = sqlite3.connect(db)
    for _ in range(2):
        conn.execute(
            "INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url)"
            " VALUES ('#a', '#b', 'heuristic', 0.9, 'u')"
        )
    conn.commit()
    traced: list[str] = []
    conn.set_trace_callback(traced.append)
    try:
        res = ka.dedupe(conn, apply=True)
    finally:
        conn.set_trace_callback(None)
        conn.close()

    assert res == {"groups": 1, "removable": 1, "applied": True}
    begin_idx = next(i for i, s in enumerate(traced) if "BEGIN IMMEDIATE" in s.upper())
    select_idx = next(i for i, s in enumerate(traced) if "HAVING COUNT(*) > 1" in s)
    delete_idx = next(i for i, s in enumerate(traced) if "DELETE FROM repairs" in s)
    commit_idx = next(i for i, s in enumerate(traced) if s.strip().upper() == "COMMIT")
    assert begin_idx < select_idx < delete_idx < commit_idx


def test_p0_5_reindex_dry_run_is_strictly_readonly_and_never_migrates(tmp_path, monkeypatch):
    """reindex_embeddings(apply=False) 走只读探测，绝不调用 SqliteKnowledgeStore 建库或升级 schema。"""
    db = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE repairs (
            original_selector TEXT NOT NULL,
            new_selector TEXT NOT NULL,
            semantic_text TEXT
        )
        """
    )
    conn.execute("INSERT INTO repairs VALUES ('#a', '#b', '确认支付')")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    def _forbid_store(*_a, **_kw):
        raise AssertionError("dry-run 不得实例化 SqliteKnowledgeStore")

    monkeypatch.setattr(ka, "SqliteKnowledgeStore", _forbid_store)
    emb = NgramEmbedding(dim=32)
    res = ka.reindex_embeddings(db, emb, apply=False)
    assert res["applied"] is False
    assert res["candidates"] == 1
    assert res["by_old_version"] == {"(none)": 1}

    # 确认库未被迁移、未建 WAL 文件
    chk = sqlite3.connect(db)
    try:
        assert chk.execute("PRAGMA user_version").fetchone()[0] == 1
        assert str(chk.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal"
    finally:
        chk.close()
    assert not (tmp_path / "legacy_v1.db-wal").exists()


def test_p0_5_export_creates_parents_and_health_maintenance_cli(tmp_path, capsys):
    """--export 自动建父目录原子写盘；--integrity-check 只读；--vacuum 遵守 dry-run / --apply。"""
    db = tmp_path / "health.db"
    _make_repairs_db(db)
    conn = sqlite3.connect(db)
    for i in range(40):
        conn.execute(
            "INSERT INTO repairs (original_selector, new_selector, strategy, confidence, page_url)"
            " VALUES (?, ?, 'heuristic', 0.9, 'u')",
            (f"#old-{i}", f"#new-{i}" * 40),
        )
    conn.commit()
    conn.execute("DELETE FROM repairs WHERE rowid > 1")
    conn.commit()
    conn.close()

    out_json = tmp_path / "nested" / "sub" / "cases.json"
    assert ka.main(["--db", str(db), "--export", str(out_json)]) == 0
    assert len(json.loads(out_json.read_text(encoding="utf-8"))) == 1
    assert not list(out_json.parent.glob("*.tmp"))

    assert ka.main(["--db", str(db), "--integrity-check"]) == 0
    assert "完整性校验通过" in capsys.readouterr().out

    assert ka.main(["--db", str(db), "--vacuum"]) == 0
    preview_out = capsys.readouterr().out
    assert "将执行 VACUUM" in preview_out and "--apply" in preview_out

    assert ka.main(["--db", str(db), "--vacuum", "--apply"]) == 0
    assert "已完成 VACUUM" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# P0-6 & P1-5: scripts/propose_pr.py
# ---------------------------------------------------------------------------


def test_p0_6_propose_pr_has_zero_top_level_selfheal_imports():
    """默认纯 Markdown 模式下 propose_pr.py 顶层零 selfheal 依赖。"""
    tree = ast.parse((ROOT / "scripts" / "propose_pr.py").read_text(encoding="utf-8"))
    top_mods: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_mods.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            top_mods.append(node.module or "")
    assert not any(m == "selfheal" or m.startswith("selfheal.") for m in top_mods)


def test_p0_6_commit_and_push_patches_branch_isolation_and_only_commit(tmp_path, monkeypatch):
    """验证 fetch 容错、拒绝无关暂存、拒绝意外分支、主干切独立分支与 git commit --only。"""
    calls: list[list[str]] = []

    def _fake_run(cmd, **kw):
        assert kw.get("encoding") == "utf-8"
        assert kw.get("errors") == "replace"
        assert kw.get("check") is False
        calls.append(cmd)
        if cmd[:2] == ["git", "fetch"]:
            return subprocess.CompletedProcess(cmd, 128, "", "couldn't find remote ref")
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return subprocess.CompletedProcess(cmd, 0, "main\n", "")
        if cmd[:3] == ["git", "diff", "--cached"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(propose_pr.subprocess, "run", _fake_run)
    ok = propose_pr._commit_and_push_patches(
        tmp_path, ("tests/pom.py",), "selfheal/proposals", run_url="https://ci/1"
    )
    assert ok is True
    assert ["git", "fetch", "origin", "selfheal/proposals"] in calls
    assert ["git", "checkout", "-B", "selfheal/proposals"] in calls
    commit_cmd = next(c for c in calls if c[:2] == ["git", "commit"])
    assert "--only" in commit_cmd and commit_cmd[-2:] == ["--", "tests/pom.py"]

    # 1) 拒绝向 main/master 推送
    assert propose_pr._commit_and_push_patches(tmp_path, ("tests/pom.py",), "main") is False

    # 2) 暂存区存在无关文件 → 拒绝提交
    def _fake_dirty_stage(cmd, **kw):
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return subprocess.CompletedProcess(cmd, 0, "selfheal/proposals\n", "")
        if cmd[:3] == ["git", "diff", "--cached"]:
            return subprocess.CompletedProcess(cmd, 0, "unrelated.py\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(propose_pr.subprocess, "run", _fake_dirty_stage)
    assert (
        propose_pr._commit_and_push_patches(tmp_path, ("tests/pom.py",), "selfheal/proposals")
        is False
    )

    # 3) 位于非提案功能分支（feat/work）→ 拒绝提交
    def _fake_feature_branch(cmd, **kw):
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return subprocess.CompletedProcess(cmd, 0, "feat/work\n", "")
        if cmd[:3] == ["git", "diff", "--cached"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(propose_pr.subprocess, "run", _fake_feature_branch)
    assert (
        propose_pr._commit_and_push_patches(tmp_path, ("tests/pom.py",), "selfheal/proposals")
        is False
    )


def test_p1_5_create_draft_pr_uses_body_file_stdin_and_truncates_over_60k(monkeypatch):
    """create_draft_pr 走 --body-file - 传 stdin，超过 60,000 字符截断 diff 并附提示。"""
    captured: dict = {}

    def _fake_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["input"] = kw.get("input")
        assert kw.get("encoding") == "utf-8"
        assert kw.get("errors") == "replace"
        assert kw.get("check") is False
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(propose_pr.subprocess, "run", _fake_run)
    huge_diff = "\n".join(f"+line_{i}_" + ("x" * 100) for i in range(800))
    patch_report = SimpleNamespace(
        libcst_available=True,
        applied=[
            SimpleNamespace(
                target_file="tests/p.py",
                target_line=10,
                action="inline_update",
                original_selector="#old`1",
                new_selector="#new|2",
                diff_preview=f"```python\n{huge_diff}\n```",
            )
        ],
        skipped=[],
        multi_ref_items=[],
    )
    body = propose_pr.build_pr_body(
        [
            {
                "created_at": "2026-12-28|T01\n00",
                "original_selector": "#a`b|c",
                "new_selector": "`#d`",
                "strategy": "heuristic|v2\nx",
                "confidence": "not-a-float",
                "verified": True,
            }
        ],
        patch_report=patch_report,
    )
    assert len(body) <= propose_pr.PR_BODY_MAX_CHARS
    assert "Diff 预览过长，已截断" in body
    assert "````diff" in body  # diff 内含 ```，外层自动升级 4 反引号围栏
    assert "2026-12-28\\|T01 00" in body
    assert "heuristic\\|v2 x" in body
    assert "``#a`b\\|c``" in body
    assert "`` `#d` ``" in body
    assert "| 0.00 |" in body

    assert propose_pr.create_draft_pr("selfheal/proposals", "title", body, "selfheal-proposal")
    assert "--body-file" in captured["cmd"] and "-" in captured["cmd"]
    assert "--body" not in captured["cmd"]
    assert captured["input"] == body


# ---------------------------------------------------------------------------
# P0-7 & P1-8: scripts/notify.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_url", "expected", "secret_token"),
    [
        (
            "https://hooks.slack.com/services/T0001/B0002/SECRET_SLACK_TOKEN",
            "https://hooks.slack.com/services/***",
            "SECRET_SLACK_TOKEN",
        ),
        (
            "https://discord.com/api/webhooks/123456789/DISCORD_SECRET_XYZ",
            "https://discord.com/api/webhooks/***",
            "DISCORD_SECRET_XYZ",
        ),
        (
            "https://open.feishu.cn/open-apis/bot/v2/hook/9f8e7d6c-1234-5678-90ab-cdef12345678",
            "https://open.feishu.cn/open-apis/bot/v2/hook/***",
            "9f8e7d6c",
        ),
        (
            "https://oapi.dingtalk.com/robot/send?access_token=DING_SECRET_999",
            "https://oapi.dingtalk.com/robot/send",
            "DING_SECRET_999",
        ),
        (
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=WECOM_KEY_777",
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send",
            "WECOM_KEY_777",
        ),
    ],
)
def test_p0_7_notify_sanitize_url_redacts_path_and_query_secrets(raw_url, expected, secret_token):
    sanitized = notify._sanitize_url(raw_url)
    assert sanitized == expected
    assert secret_token not in sanitized


def test_p0_7_notify_send_caps_response_read_and_signs_dingtalk(monkeypatch, caplog):
    """验证响应读取 64KiB 上限、Slack 报错路径脱敏、钉钉 HMAC-SHA256 加签。"""
    seen_limit: list[int | None] = []
    seen_urls: list[str] = []

    class _SizedResp:
        def read(self, n: int = -1) -> bytes:
            seen_limit.append(n)
            return b'{"errcode": 0, "errmsg": "ok"}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _fake_urlopen(req, timeout):
        seen_urls.append(req.full_url)
        return _SizedResp()

    monkeypatch.setattr(notify.urllib.request, "urlopen", _fake_urlopen)
    signed = notify._sign_dingtalk_url(
        "https://oapi.dingtalk.com/robot/send?access_token=tok",
        "SECtestsecret",
        timestamp_ms=1700000000000,
    )
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(signed).query)
    expected_digest = hmac.new(
        b"SECtestsecret", b"1700000000000\nSECtestsecret", digestmod=hashlib.sha256
    ).digest()
    assert qs["timestamp"] == ["1700000000000"]
    assert qs["sign"] == [base64.b64encode(expected_digest).decode("utf-8")]
    assert qs["access_token"] == ["tok"]

    assert (
        notify.send(
            "https://oapi.dingtalk.com/robot/send?access_token=tok",
            {"msgtype": "markdown"},
            provider="dingtalk",
            secret="SECtestsecret",
        )
        is True
    )
    assert seen_limit == [65536]
    assert "timestamp=" in seen_urls[0] and "sign=" in seen_urls[0]

    # Slack URL 报错不得泄露路径段凭据
    slack_url = "https://hooks.slack.com/services/T111/B222/TOP_SECRET_SLACK"

    def _boom(req, timeout):
        raise urllib.error.HTTPError(slack_url, 500, "err", hdrs=None, fp=None)

    monkeypatch.setattr(notify.urllib.request, "urlopen", _boom)
    with caplog.at_level(logging.WARNING, logger="selfheal.notify"):
        assert notify.send(slack_url, {"text": "hi"}, provider="slack") is False
    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "TOP_SECRET_SLACK" not in msg and "T111" not in msg
    assert "https://hooks.slack.com/services/***" in msg


def test_p0_7_notify_malformed_records_missing_verified_dry_run_and_never_nonzero(
    monkeypatch, tmp_path, capsys
):
    """缺 verified 按 True 对齐；不可哈希 strategy/非数值 cost/内部异常永不非 0；--dry-run 零外呼。"""
    s = notify.build_summary(
        [
            {"strategy": ["heuristic"], "success": True},  # 缺 verified → True；list 策略不崩
            {"strategy": {"k": "v"}, "success": False},
            "not-a-dict",  # type: ignore[list-item]
        ],
        cost={"llm_calls": "bad", "vlm_calls": None, "total_cost": "NaN"},
    )
    assert s["healing_total"] == 2
    assert s["healing_verified"] == 1
    payload = notify.build_payload("dingtalk", s)
    assert "LLM 0 次 / VLM 0 次，约 ¥0.0000" in payload["markdown"]["text"]

    # --dry-run 即使没配 WEBHOOK_URL 也可本地预览且不发请求
    monkeypatch.delenv("WEBHOOK_URL", raising=False)
    bad_summary = tmp_path / "dirty.json"
    bad_summary.write_text(
        json.dumps(
            {
                "records": [{"strategy": ["x"], "success": True}],
                "cost": {"llm_calls": "abc", "total_cost": "oops"},
            }
        ),
        encoding="utf-8",
    )
    assert notify.main(["--dry-run", "--summary-file", str(bad_summary)]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["msgtype"] == "markdown"

    # 顶层容错：即使 build_payload 抛未预期异常，main() 仍退出 0 并输出 ::warning::
    monkeypatch.setenv("WEBHOOK_URL", "https://hook.example/x")
    monkeypatch.setattr(
        notify, "build_payload", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert notify.main(["--summary-file", str(bad_summary)]) == 0
    assert "::warning::" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# P1-6: .github/workflows/ci.yml
# ---------------------------------------------------------------------------


def test_p1_6_ci_propose_pr_guards_unknown_pr_check_and_avoids_uploaded_marker():
    """ci.yml 查重不吞失败（置 unknown 跳过强推），且提交阶段清理 .uploaded 只加 *.json。"""
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["propose-pr"]["steps"]

    pr_check = next(s for s in steps if s.get("id") == "pr-check")
    check_run = str(pr_check["run"])
    assert "|| echo 0" not in check_run
    assert "has_open_pr=unknown" in check_run
    assert "::warning::" in check_run
    assert "^[0-9]+$" in check_run

    commit_step = next(s for s in steps if "Commit proposals" in s.get("name", ""))
    create_step = next(s for s in steps if "Create draft PR" in s.get("name", ""))
    assert "steps.pr-check.outputs.has_open_pr == 'false'" in str(commit_step["if"])
    assert "steps.pr-check.outputs.has_open_pr == 'false'" in str(create_step["if"])

    commit_run = str(commit_step["run"])
    assert "rm -f reports/fix-proposals/.uploaded" in commit_run
    assert "git add -f reports/fix-proposals/*.json" in commit_run


# ---------------------------------------------------------------------------
# P1-7 & P1-8: 其余运维脚本加固
# ---------------------------------------------------------------------------


def test_p1_7_ab_compare_collect_guard_manual_b_fingerprint_and_safe_parse(
    tmp_path, monkeypatch, capsys
):
    """ab_compare：collect_count 非 0/5 报 stderr；need_manual_b 仅计真实失败；三元组指纹；脏数值容错。"""
    monkeypatch.setattr(
        ab_compare.subprocess,
        "run",
        lambda cmd, **kw: (
            assert_utf8_no_check(kw)
            or subprocess.CompletedProcess(cmd, 2, "", "SyntaxError in test file")
        ),
    )
    assert ab_compare.collect_count("healing") == 0
    assert "SyntaxError" in capsys.readouterr().err

    # need_manual_b 仅统计 failed/xfail，不把 skipped/未运行算作需人工修复
    rows, summary = ab_compare.build_rows(
        {
            "test_ab_s1[disabled]": {"result": "failed", "time": "bad"},
            "test_ab_s2[disabled]": {"result": "failed", "time": 1.0},
            "test_ab_s3[disabled]": {"result": "failed", "time": 1.0},
        },
        {
            "test_ab_s1[healing]": {"result": "passed", "time": 0.5},
            "test_ab_s2[healing]": {"result": "skipped", "time": 0.0},
            # s3 缺失 → 未运行
        },
    )
    md = ab_compare.render_markdown(
        rows,
        summary,
        {"llm_calls": "bad", "vlm_calls": None, "total_cost": "NaN"},
    )
    assert "| 需人工修复的失效 | **3** | **0** |" in md
    assert "¥0.0000" in md

    # (mtime_ns, st_size, sha256) 指纹：即使 mtime_ns 与文件长度完全相同，内容改动仍可检出
    rec_file = tmp_path / "healing-records.json"
    rec_file.write_text('{"records": [1]}', encoding="utf-8")
    st0 = rec_file.stat()
    fp1 = ab_compare._file_fingerprint(rec_file)
    rec_file.write_text('{"records": [2]}', encoding="utf-8")
    os.utime(rec_file, ns=(st0.st_atime_ns, st0.st_mtime_ns))
    fp2 = ab_compare._file_fingerprint(rec_file)
    assert fp1 is not None and fp2 is not None
    assert fp1[:2] == fp2[:2] and fp1 != fp2


def assert_utf8_no_check(kw: dict) -> None:
    assert kw.get("encoding") == "utf-8"
    assert kw.get("errors") == "replace"
    assert kw.get("check") is False


def test_p1_7_heal_brief_escaping_dirty_fields_escalated_and_extra_cols(tmp_path):
    """heal_brief：Markdown 转义、脏数据容错、escalated 对齐 not success、展示 frame_chain 与 calibration_key。"""
    out = heal_brief.render_brief(
        [
            "not-a-dict",  # type: ignore[list-item]
            {
                "original_selector": "#a|b`c\nd",
                "new_selector": "`#x|y`",
                "strategy": "semantic|l25",
                "calibration_key": "semantic_l25",
                "frame_chain": ["#outer", "#inner"],
                "confidence": "bad-conf",
                "round": "bad-round",
                "root_cause": "not_found|x\ny",
                "success": True,
                "verified": True,
                "escalate": True,  # success=True 不应计入 escalated
            },
        ],
        cost={"llm_calls": "x", "vlm_calls": 2, "total_cost": "inf"},
    )
    assert "| 达轮次上限转人工 | 0 |" in out
    assert "``#a\\|b`c d``" in out
    assert "`` `#x\\|y` ``" in out
    assert "校准桶 `semantic_l25`" in out
    assert "| 帧链（iframe） | `#outer > #inner` |" in out
    assert "LLM 0 次 / VLM 2 次 / ¥0.0000" in out

    bad_root = tmp_path / "list_root.json"
    bad_root.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="顶层应为 JSON 对象"):
        heal_brief.load_records(bad_root)


def test_p1_7_verify_case_guards_empty_db_limit_and_no_args(tmp_path, capsys):
    """verify_case：无参不建库、--limit <= 0 拒绝、空库无 repairs 表安全处理。"""
    absent = tmp_path / "should_not_create.db"
    assert verify_case.main(["--db", str(absent)]) == 1
    assert not absent.exists()

    empty_db = tmp_path / "empty.db"
    sqlite3.connect(empty_db).close()
    assert verify_case.main(["--db", str(empty_db), "--list", "--limit", "0"]) == 1
    assert "--limit 必须 >= 1" in capsys.readouterr().out

    assert verify_case.main(["--db", str(empty_db), "--list"]) == 0
    assert "暂无修复案例" in capsys.readouterr().out

    assert verify_case.main(["--db", str(empty_db), "--repair-key", "rk-x"]) == 1
    # 确认没有在空库上意外建出 repairs 表
    conn = sqlite3.connect(empty_db)
    try:
        assert verify_case._table_exists(conn, "repairs") is False
    finally:
        conn.close()


def test_p1_8_calibrate_confidence_skips_missing_raw_confidence_and_reports_lineno(
    tmp_path, capsys
):
    """raw_confidence 缺失/None 计入 skipped_non_finite（非 0.0）；坏 JSON 报行号并友好退出 1。"""
    rows = [
        {"sample_id": "s1", "strategy": "heuristic", "human_label": True, "raw_confidence": None},
        {"sample_id": "s2", "strategy": "heuristic", "human_label": False},
        {"sample_id": "s3", "strategy": "heuristic", "human_label": True, "raw_confidence": 0.85},
        {"sample_id": "s4", "strategy": "heuristic", "human_label": None, "raw_confidence": 0.5},
    ]
    results, meta = calibrate_confidence.calibrate_dataset(rows)
    assert meta["total_rows"] == 4
    assert meta["labeled_rows"] == 1
    assert meta["skipped_unlabeled"] == 1
    assert meta["skipped_non_finite"] == 2
    assert (
        meta["labeled_rows"]
        + meta["skipped_unlabeled"]
        + meta["skipped_missing_vector_version"]
        + meta["skipped_non_finite"]
        == meta["total_rows"]
    )
    assert results[0].sample_count == 1
    report = calibrate_confidence.render_calibration_report(results, meta)
    assert "skipped_non_finite" in report and "`2`" in report

    bad_jsonl = tmp_path / "bad.jsonl"
    bad_jsonl.write_text('{"ok": 1}\n{broken json\n', encoding="utf-8")
    assert calibrate_confidence.main(["--labels", str(bad_jsonl)]) == 1
    err = capsys.readouterr().err
    assert ":2 " in err and "JSON 解析失败" in err


def test_p1_8_offline_eval_missing_files_zero_hit_warning_and_atomic_write(
    tmp_path, caplog, capsys
):
    """offline_eval：缺失数据友好退出 1；apply_mutations 0 命中记 warning；输出原子落盘无残留 .tmp。"""
    assert (
        offline_eval.main(
            [
                "--dataset",
                str(tmp_path / "nope.jsonl"),
                "--snapshots-dir",
                str(tmp_path / "nope-dir"),
            ]
        )
        == 1
    )
    assert "失败" in capsys.readouterr().err

    with caplog.at_level(logging.WARNING, logger="offline_eval"):
        mutated = offline_eval.apply_mutations(
            [{"tag": "button", "attrs": {"id": "ok"}, "text": "提交"}],
            [{"op": "set_text", "target_selector": "#nonexistent", "value": "x"}],
        )
    assert mutated[0]["text"] == "提交"
    assert any("未命中任何快照元素" in r.getMessage() for r in caplog.records)

    out_dir = tmp_path / "out"
    archive = tmp_path / "arch" / "baseline.md"
    snapshots = offline_eval.load_snapshots(offline_eval.DEFAULT_SNAPSHOTS_DIR)
    cases = offline_eval.load_cases(offline_eval.DEFAULT_DATASET_PATH)[:2]
    stats, preds = offline_eval.evaluate_offline_dataset(cases, snapshots)
    offline_eval.write_outputs(stats, preds, out_dir=out_dir, archive=archive)
    assert archive.exists()
    assert not list(out_dir.glob("*.tmp"))
    assert not list(archive.parent.glob("*.tmp"))


def test_p1_8_benchmark_probe_and_resilience_demo_hardening(tmp_path, monkeypatch):
    """benchmark_probe subprocess 统一 UTF-8/check=False；resilience_demo 含 sys.path 兜底并可正常生成报告。"""
    monkeypatch.setattr(
        benchmark_probe.subprocess,
        "run",
        lambda cmd, **kw: (
            assert_utf8_no_check(kw) or subprocess.CompletedProcess(cmd, 0, "1 passed", "")
        ),
    )
    elapsed = benchmark_probe.run_once(probe_enabled=True)
    assert elapsed >= 0.0

    demo_out = tmp_path / "resilience.md"
    assert resilience_demo.main(["--calls", "4", "--latency", "0.0", "--out", str(demo_out)]) == 0
    assert "韧性演示" in demo_out.read_text(encoding="utf-8")


def test_file_encoding_git_paths_checks_exit_code(monkeypatch):
    """test_file_encoding._git_paths 传 check=True，git 失败时直接抛 CalledProcessError 杜绝静默绿灯。"""
    from tests.unit import test_file_encoding as tfe

    def _fail_git(cmd, **kw):
        assert kw.get("check") is True
        raise subprocess.CalledProcessError(128, cmd)

    monkeypatch.setattr(tfe.subprocess, "run", _fail_git)
    with pytest.raises(subprocess.CalledProcessError):
        tfe._git_paths("ls-files")
