# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""LLM / VLM 确定性录制与回放缓存（阶段 2）。

纯标准库实现（零 Pillow 依赖、零跨层依赖），核心契约：
- **双模式精确录放键**：
  - `snapshot`：离线固定快照键（`provider` + `model` + `canonical_messages` + VLM 图像 SHA-256）；
  - `scenario`：在线 E2E 基准键（`provider` + `model` + `canonical_messages` + `scenario_id`）；
    `scenario_id` 统一经 `replay_scenario_scope()` ContextVar 注入，缺失或为空直接抛 `ValueError`。
- **跨平台路径归一 + 文本脱敏**：写盘与算键前先将 `PROJECT_ROOT.as_uri()` 及正/反斜杠绝对路径
  归一为 `<REPO_ROOT>`，再按可配置正则表脱敏手机号、邮箱、`ORD-*`、Bearer/Token 凭据。
- **`response` PII 扫描**：录制写盘前扫描响应正文，命中敏感正则仅打 warning（不破坏性改写选择器）。
- **并发与离线安全**：`overwrite=False` 在写侧检查存在性防 xdist 后写覆盖前写；`mode="replay"` 无需
  API Key 与 `openai` SDK，缓存未命中直接抛 `UnavailableError`。
- **边界声明**：回放仅保证模型调用输出的可复现性，不代表真值或正确性标签（`human_label`）。
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
from collections.abc import Iterator, Sequence
from datetime import datetime, timezone
from pathlib import Path, PurePath
from typing import Any, Literal
from uuid import uuid4

from selfheal.config import DEFAULT_REPLAY_REDACT_PATTERNS, PROJECT_ROOT, ReplayConfig
from selfheal.llm._exceptions import UnavailableError
from selfheal.llm.base import ChatMessage, LLMClient, VisionClient

logger = logging.getLogger(__name__)

REPLAY_DISCLAIMER = "回放仅保证模型调用输出的可复现性，不代表真值或正确性标签（human_label）。"

_VALID_MODES = frozenset({"off", "record", "replay"})
_VALID_KEY_MODES = frozenset({"snapshot", "scenario"})

# 4 条内置默认脱敏正则对应的稳定占位符；自定义正则统一用 [REDACTED]
_DEFAULT_PLACEHOLDERS: dict[str, str] = {
    DEFAULT_REPLAY_REDACT_PATTERNS[0]: "[REDACTED_PHONE]",
    DEFAULT_REPLAY_REDACT_PATTERNS[1]: "[REDACTED_EMAIL]",
    DEFAULT_REPLAY_REDACT_PATTERNS[2]: "[REDACTED_ORDER]",
    DEFAULT_REPLAY_REDACT_PATTERNS[3]: "[REDACTED_TOKEN]",
}

_SCENARIO_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "selfheal_replay_scenario_id", default=None
)

_REPO_REL_PATH_RE = re.compile(r"<REPO_ROOT>([^\s\"'<>`]+)")


def current_replay_scenario() -> str | None:
    """读取当前上下文绑定的 scenario_id（未绑定返回 None）。"""
    return _SCENARIO_ID.get()


@contextlib.contextmanager
def replay_scenario_scope(scenario_id: str) -> Iterator[None]:
    """在当前执行上下文绑定在线 E2E 录放 scenario_id（退出自动还原）。"""
    cleaned = (scenario_id or "").strip()
    if not cleaned:
        raise ValueError("replay_scenario_scope 的 scenario_id 不能为空")
    token = _SCENARIO_ID.set(cleaned)
    try:
        yield
    finally:
        _SCENARIO_ID.reset(token)


def resolve_replay_config(cfg: ReplayConfig) -> ReplayConfig:
    """合并环境变量覆写，返回生效的 ReplayConfig（非法值直接抛 ValueError）。"""
    updates: dict[str, Any] = {}
    env_mode = os.getenv("SELFHEAL_LLM_REPLAY_MODE", "").strip().lower()
    if env_mode:
        if env_mode not in _VALID_MODES:
            raise ValueError(
                f"SELFHEAL_LLM_REPLAY_MODE 非法: {env_mode!r}（仅支持 {sorted(_VALID_MODES)}）"
            )
        updates["mode"] = env_mode
    env_dir = os.getenv("SELFHEAL_LLM_REPLAY_DIR", "").strip()
    if env_dir:
        updates["cache_dir"] = env_dir
    env_key_mode = os.getenv("SELFHEAL_LLM_REPLAY_KEY_MODE", "").strip().lower()
    if env_key_mode:
        if env_key_mode not in _VALID_KEY_MODES:
            raise ValueError(
                f"SELFHEAL_LLM_REPLAY_KEY_MODE 非法: {env_key_mode!r}（仅支持 {sorted(_VALID_KEY_MODES)}）"
            )
        updates["key_mode"] = env_key_mode
    if not updates:
        return cfg
    return cfg.model_copy(update=updates)


def _normalize_repo_paths(text: str, repo_root: PurePath) -> str:
    """把仓库根路径（file:// URI、POSIX/Windows 绝对路径）统一归一为 <REPO_ROOT>。"""
    resolved = repo_root.resolve() if isinstance(repo_root, Path) else repo_root
    candidates = sorted(
        {
            resolved.as_uri().rstrip("/"),
            resolved.as_posix().rstrip("/"),
            str(resolved).rstrip("\\/"),
        },
        key=len,
        reverse=True,
    )
    out = text
    for prefix in candidates:
        if prefix:
            out = re.sub(re.escape(prefix), "<REPO_ROOT>", out, flags=re.IGNORECASE)
    return _REPO_REL_PATH_RE.sub(lambda m: "<REPO_ROOT>" + m.group(1).replace("\\", "/"), out)


def sanitize_text(
    text: str,
    redact_patterns: Sequence[str] = DEFAULT_REPLAY_REDACT_PATTERNS,
    *,
    repo_root: PurePath | None = None,
) -> str:
    """跨平台路径归一 + 行尾归一 + 正则 PII 脱敏（确定性纯函数）。"""
    out = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    out = _normalize_repo_paths(out, repo_root or PROJECT_ROOT)
    for pattern in redact_patterns:
        placeholder = _DEFAULT_PLACEHOLDERS.get(pattern, "[REDACTED]")
        out = re.sub(pattern, placeholder, out)
    return out


def scan_response_pii(
    response: str, redact_patterns: Sequence[str] = DEFAULT_REPLAY_REDACT_PATTERNS
) -> list[int]:
    """扫描模型响应正文是否命中敏感正则，返回命中的规则索引列表（只检不改）。"""
    if not response:
        return []
    hits: list[int] = []
    for idx, pattern in enumerate(redact_patterns):
        if re.search(pattern, response) is not None:
            hits.append(idx)
    return hits


def canonicalize_messages(
    messages: Sequence[ChatMessage],
    redact_patterns: Sequence[str] = DEFAULT_REPLAY_REDACT_PATTERNS,
    *,
    repo_root: PurePath | None = None,
) -> list[dict[str, str]]:
    """将对话消息转为脱敏、规范化的 JSON 友好结构。"""
    return [
        {
            "role": m.role,
            "content": sanitize_text(m.content, redact_patterns, repo_root=repo_root),
        }
        for m in messages
    ]


def build_replay_key(
    kind: Literal["llm", "vlm"],
    *,
    key_mode: Literal["snapshot", "scenario"],
    provider: str,
    model: str,
    canonical_messages: list[dict[str, str]],
    image_bytes: bytes | None = None,
    scenario_id: str | None = None,
) -> tuple[str, str | None]:
    """构造双模式确定性 SHA-256 录放键；返回 `(key, image_sha256)`。

    - `snapshot`：固定快照键，VLM 纳入 `image_sha256 = sha256(image_bytes)`；
    - `scenario`：在线 E2E 场景键，`scenario_id` 缺失或为空直接抛 `ValueError`（fail-fast）。
    """
    image_sha = hashlib.sha256(image_bytes).hexdigest() if image_bytes is not None else None
    payload: dict[str, Any] = {
        "v": 1,
        "kind": kind,
        "key_mode": key_mode,
        "provider": provider,
        "model": model,
        "messages": canonical_messages,
    }
    if key_mode == "scenario":
        cleaned_id = (scenario_id or "").strip()
        if not cleaned_id:
            raise ValueError(
                "replay.key_mode='scenario' 要求通过 replay_scenario_scope() 提供非空 scenario_id"
            )
        payload["scenario_id"] = cleaned_id
    elif kind == "vlm":
        payload["image_sha256"] = image_sha or ""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest(), image_sha


class ReplayStore:
    """本地 JSON 录放缓存仓库（按 `<cache_dir>/<kind>/<key[:2]>/<key>.json` 分桶）。"""

    def __init__(self, cache_dir: str | Path):
        self._root = Path(cache_dir)

    @property
    def root(self) -> Path:
        return self._root

    def entry_path(self, kind: Literal["llm", "vlm"], key: str) -> Path:
        return self._root / kind / key[:2] / f"{key}.json"

    def load(self, kind: Literal["llm", "vlm"], key: str) -> dict[str, Any] | None:
        path = self.entry_path(kind, key)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - 损坏文件视作不可用缓存
            logger.warning("录放缓存文件读取失败（%s）：%s", path, exc)
            return None
        return data if isinstance(data, dict) else None

    def save(
        self,
        kind: Literal["llm", "vlm"],
        key: str,
        payload: dict[str, Any],
        *,
        overwrite: bool = False,
    ) -> bool:
        """原子写盘；`overwrite=False` 通过 O_CREAT|O_EXCL 消除 TOCTOU 覆写，临时文件带随机后缀防线程碰撞。"""
        target = self.entry_path(kind, key)
        if not overwrite and target.exists():
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        serialized = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if not overwrite:
            try:
                fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                return False
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(serialized)
                return True
            except Exception:
                with contextlib.suppress(OSError):
                    target.unlink(missing_ok=True)
                raise
        tmp = target.with_name(f"{key}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(serialized)
            os.replace(tmp, target)
            return True
        except Exception:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise


class ReplayLLMClient(LLMClient):
    """LLM 录放包装客户端（`replay` 模式可零密钥离线运行）。"""

    def __init__(
        self,
        inner: LLMClient | None,
        *,
        mode: Literal["record", "replay"],
        store: ReplayStore,
        provider: str,
        model: str,
        key_mode: Literal["snapshot", "scenario"] = "snapshot",
        redact_patterns: Sequence[str] = DEFAULT_REPLAY_REDACT_PATTERNS,
        overwrite: bool = False,
        repo_root: Path | None = None,
    ):
        self._inner = inner
        self._mode = mode
        self._store = store
        self._provider = provider
        self._model = model
        self._key_mode = key_mode
        self._redact_patterns = tuple(redact_patterns)
        self._overwrite = overwrite
        self._repo_root = repo_root

    def chat(self, messages: list[ChatMessage], **kwargs: Any) -> str:
        canonical = canonicalize_messages(
            messages, self._redact_patterns, repo_root=self._repo_root
        )
        scenario_id = current_replay_scenario() if self._key_mode == "scenario" else None
        key, _ = build_replay_key(
            "llm",
            key_mode=self._key_mode,
            provider=self._provider,
            model=self._model,
            canonical_messages=canonical,
            scenario_id=scenario_id,
        )
        if self._mode == "replay":
            entry = self._store.load("llm", key)
            if entry is None or not isinstance(entry.get("response"), str):
                raise UnavailableError(
                    f"LLM replay 缓存未命中: key={key[:12]} provider={self._provider!r} "
                    f"model={self._model!r} key_mode={self._key_mode!r}"
                )
            return entry["response"]

        if not self._overwrite:
            cached = self._store.load("llm", key)
            if cached is not None and isinstance(cached.get("response"), str):
                return cached["response"]
        if self._inner is None:
            raise UnavailableError("LLM record 模式缺少底层真实客户端")
        response = self._inner.chat(messages, **kwargs)
        pii_hits = scan_response_pii(response, self._redact_patterns)
        if pii_hits:
            logger.warning(
                "LLM 录制响应命中敏感正则索引 %s（key=%s，已保留原响应以免破坏回放语义，请注意脱敏检查）",
                pii_hits,
                key[:12],
            )
        entry = {
            "schema_version": 1,
            "disclaimer": REPLAY_DISCLAIMER,
            "kind": "llm",
            "key_mode": self._key_mode,
            "key": key,
            "provider": self._provider,
            "model": self._model,
            "scenario_id": scenario_id,
            "sanitized_messages": canonical,
            "response": response,
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._store.save("llm", key, entry, overwrite=self._overwrite)
        return response

    def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if callable(close):
            close()


class ReplayVisionClient(VisionClient):
    """VLM 录放包装客户端（`replay` 模式可零密钥离线运行；绝不落盘原始图片字节）。"""

    def __init__(
        self,
        inner: VisionClient | None,
        *,
        mode: Literal["record", "replay"],
        store: ReplayStore,
        provider: str,
        model: str,
        key_mode: Literal["snapshot", "scenario"] = "snapshot",
        redact_patterns: Sequence[str] = DEFAULT_REPLAY_REDACT_PATTERNS,
        overwrite: bool = False,
        repo_root: Path | None = None,
    ):
        self._inner = inner
        self._mode = mode
        self._store = store
        self._provider = provider
        self._model = model
        self._key_mode = key_mode
        self._redact_patterns = tuple(redact_patterns)
        self._overwrite = overwrite
        self._repo_root = repo_root

    def analyze_image(self, image: bytes, prompt: str, **kwargs: Any) -> str:
        canonical = canonicalize_messages(
            [ChatMessage("user", prompt)],
            self._redact_patterns,
            repo_root=self._repo_root,
        )
        scenario_id = current_replay_scenario() if self._key_mode == "scenario" else None
        key, image_sha = build_replay_key(
            "vlm",
            key_mode=self._key_mode,
            provider=self._provider,
            model=self._model,
            canonical_messages=canonical,
            image_bytes=image,
            scenario_id=scenario_id,
        )
        if self._mode == "replay":
            entry = self._store.load("vlm", key)
            if entry is None or not isinstance(entry.get("response"), str):
                raise UnavailableError(
                    f"VLM replay 缓存未命中: key={key[:12]} provider={self._provider!r} "
                    f"model={self._model!r} key_mode={self._key_mode!r}"
                )
            return entry["response"]

        if not self._overwrite:
            cached = self._store.load("vlm", key)
            if cached is not None and isinstance(cached.get("response"), str):
                return cached["response"]
        if self._inner is None:
            raise UnavailableError("VLM record 模式缺少底层真实客户端")
        response = self._inner.analyze_image(image, prompt, **kwargs)
        pii_hits = scan_response_pii(response, self._redact_patterns)
        if pii_hits:
            logger.warning(
                "VLM 录制响应命中敏感正则索引 %s（key=%s，已保留原响应以免破坏回放语义，请注意脱敏检查）",
                pii_hits,
                key[:12],
            )
        entry = {
            "schema_version": 1,
            "disclaimer": REPLAY_DISCLAIMER,
            "kind": "vlm",
            "key_mode": self._key_mode,
            "key": key,
            "provider": self._provider,
            "model": self._model,
            "scenario_id": scenario_id,
            "sanitized_messages": canonical,
            "image_sha256": image_sha,
            "response": response,
            "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._store.save("vlm", key, entry, overwrite=self._overwrite)
        return response

    def close(self) -> None:
        close = getattr(self._inner, "close", None)
        if callable(close):
            close()


def wrap_replay_llm(
    client: LLMClient | None,
    *,
    provider: str,
    model: str,
    cfg: ReplayConfig,
) -> ReplayLLMClient:
    """按配置构造 ReplayLLMClient（mode 须为 record 或 replay）。"""
    if cfg.mode == "off":
        raise ValueError("wrap_replay_llm 不应在 mode='off' 时调用")
    return ReplayLLMClient(
        client,
        mode=cfg.mode,
        store=ReplayStore(cfg.cache_dir),
        provider=provider,
        model=model,
        key_mode=cfg.key_mode,
        redact_patterns=cfg.redact_patterns,
        overwrite=cfg.overwrite,
    )


def wrap_replay_vision(
    client: VisionClient | None,
    *,
    provider: str,
    model: str,
    cfg: ReplayConfig,
) -> ReplayVisionClient:
    """按配置构造 ReplayVisionClient（mode 须为 record 或 replay）。"""
    if cfg.mode == "off":
        raise ValueError("wrap_replay_vision 不应在 mode='off' 时调用")
    return ReplayVisionClient(
        client,
        mode=cfg.mode,
        store=ReplayStore(cfg.cache_dir),
        provider=provider,
        model=model,
        key_mode=cfg.key_mode,
        redact_patterns=cfg.redact_patterns,
        overwrite=cfg.overwrite,
    )
