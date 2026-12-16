# -*- coding: utf-8 -*-
# 本项目统一使用 UTF-8（无 BOM）编码。
"""本地确定性 Embedding（知识库语义化的向量来源）。

v1 = 字符 n-gram 哈希 TF 向量：本地、零网络、零 API 费用、<10ms、确定性。
**绝不在热路径调用 API text-embedding**（延迟 500ms–1.5s + Token 成本失控）。
升级路径：v2 = fastembed 本地模型（如 bge-small-zh）。

确定性关键：特征哈希用 hashlib.md5，**不用内置 hash()**（PYTHONHASHSEED 随机化会跨进程失效，
导致同一文本不同进程向量/repair_key 不同）。

**不可比较契约**——向量能否参与余弦比较是有前提的，本模块把前提显式化：

- 归一化向量（‖v‖=1）才有定义良好的余弦；文本无有效词元（空串 / 纯空白 / 纯标点符号 /
  纯 emoji）时取不到任何 n-gram → 向量恒为零向量，余弦分母为 0 → 相似度是 ``nan``，
  排序结果无意义（既非命中亦非未命中，属**静默错误**）。
- 因此约定：**不可比较的 embedding 一律返回空 bytes（长度为 0）**，作为"不可比较"标记；
  它天然不可能等于维度字节数（``dim * 4 > 0``），故知识库侧既有的"长度不符即跳过"
  防御（`knowledge/store.py` / `sqlite_store.py` 的 ``len(embedding) == len(query_vec)``）
  会直接过滤，不会被写进向量索引，也不会污染检索。
- **调用方义务**：在把 query 向量交给 `find_semantic` 等余弦检索前，先用
  `EmbeddingClient.is_comparable()` 判定；返回 False 时应**短路该检索**（记 debug 后
  走下一层策略），而不是把空向量喂给知识库。需要"不可比较即显式失败"的场景用
  `EmbeddingClient.embed_vector()`（抛 ``ValueError``，避免静默降级）。

调用点现状：`agent/strategies/semantic.py::_knowledge_semantic` 与
`agent/persistence.py::_persist` 仍直接调用 `embed()`（本模块不越层修改 agent 层）。
`embed()` 保持宽容返回（空标记）以保证既有调用方继续可用：查询侧因长度不符自然无命中
（不误采纳），写入侧落零长度 BLOB（SQLite 存为 ``x''``，被 ``len(embedding)`` 长度校验
拦下；语义 NULL 为 None 时走 ``IS NOT NULL``）——**两种存储形态下该案例都不参与向量检索**，
与修复前"存了全零向量但余弦为 nan"相比，差别只是失败方式从静默 ``nan`` 变为明确跳过。
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import threading
from collections import Counter
from collections.abc import Sequence
from typing import Any

import numpy as np

from selfheal.config import Settings

logger = logging.getLogger(__name__)

# 词元：连续 ASCII 字母数字词 或 **单个**中文字符（CJK）。
# 注意：与 agent/strategies/heuristic.py 的 _TOKEN_RE（连续中文片段）粒度不同是有意的——
# 本模块做 n-gram 序列向量，单字才能形成"提交/订单"等中文二元组；意图词元重叠用片段更语义化。
# 调整任一处分词时需评估另一处（两处重复定义，改动需同步）。
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[一-鿿]")

# 向量存储契约：float32 小端（<f4）、一维（BLOB 直存，numpy 零拷贝还原，跨端字节序一致）。
VECTOR_DTYPE = np.dtype("<f4")
ITEM_SIZE = VECTOR_DTYPE.itemsize  # 单个分量的字节数（float32 为 4 字节）

# 进程级 FastEmbed 模型缓存：(TextEmbedding 类, model_name, cache_dir) -> (model, dim)
# 避免每个用例重复冷加载百 MB ONNX 模型；包含 TextEmbedding 类对象可天然隔离单测 monkeypatch。
_FASTEMBED_MODELS: dict[tuple[Any, str, str], tuple[Any, int]] = {}
_FASTEMBED_LOCK = threading.Lock()


def reset_embedding_cache() -> None:
    """清空进程级 FastEmbed 模型缓存（供单测隔离或运维手动释放内存）。"""
    with _FASTEMBED_LOCK:
        _FASTEMBED_MODELS.clear()


# "不可比较"标记：长度 0 的 bytes（见模块 docstring 的"不可比较契约"）。
# 用空 bytes 而非全零向量：① 零向量仍会被误算余弦（nan）；② 空值天然被知识库的长度校验过滤。
UNCOMPARABLE = b""

# numpy 向量类型别名（对外签名可读；等价于 np.ndarray）。
Vector = np.ndarray


class EmbeddingClient:
    """文本向量化抽象。embed() 返回 float32 bytes（供 BLOB 存储与 numpy 余弦）。

    子类契约：
    - `dim`：向量维度（分量个数），`to_vector()` 据此校验；
    - `embed()`：**仅当返回值的 `is_comparable()` 为 True 时才可参与余弦检索**；
    - `embed_vector()`：严格版入口，不可比较输入直接抛 ``ValueError``。
    """

    embedding_version = "base"
    # 是否为真实语义向量后端（L2.5 零样本打分硬性绑定此标记，默认 ngram=False 零回归）
    is_semantic: bool = False

    @property
    def dim(self) -> int:
        """向量维度（分量个数）。子类必须给出真实维度，用于存储数据的维度校验。"""
        raise NotImplementedError

    def embed(self, text: str) -> bytes:
        """将文本编码为确定性 float32 向量（bytes）。

        **不可比较约定**：文本无有效词元（空串 / 纯空白 / 纯标点 / 纯 emoji）时
        返回 `UNCOMPARABLE`（空 bytes），**不返回全零向量**——全零向量参与余弦会得到
        ``nan``，是静默错误。调用方在送入余弦检索前必须先 `is_comparable()` 判定并短路。
        """
        raise NotImplementedError

    def embed_many(self, texts: Sequence[str]) -> list[bytes]:
        """批量将文本编码为 float32 bytes（默认逐条调用 embed，ONNX 子类覆写为单次批推理）。"""
        return [self.embed(t) for t in texts]

    def embed_vector(self, text: str) -> Vector:
        """严格版：把文本编码为可比较的归一化向量；不可比较时抛 ``ValueError``。

        供"宁可不检索也不静默降级"的调用方使用（失败要么恢复、要么明确抛出）。
        返回的 ndarray 为只读视图语义之外的新数组，形状 ``(dim,)``、dtype ``float32``。
        """
        data = self.embed(text)
        if not self.is_comparable(data):
            raise ValueError(
                f"文本无有效词元，向量不可比较（无 n-gram 特征，余弦无定义）: {text!r}"
            )
        return self.to_vector(data).copy()

    def is_comparable(self, data: bytes | None) -> bool:
        """判定存储的向量能否参与余弦比较：非空、float32 对齐、维度匹配（若已知）且非全零/非有限。

        False 表示"不可比较"（空文本标记 / 空值 / 全零 / NaN / 脏数据），调用方应短路余弦检索
        （如 `find_semantic`）。
        """
        if not data or len(data) % ITEM_SIZE != 0:
            return False
        try:
            expected = self.dim * ITEM_SIZE
        except NotImplementedError:
            expected = None
        if expected is not None and len(data) != expected:
            return False
        vec = np.frombuffer(data, dtype=VECTOR_DTYPE)
        return bool(np.isfinite(vec).all() and np.any(vec != 0.0))

    def to_vector(self, data: bytes) -> Vector:
        """把存储的 bytes 还原为 numpy 向量（BLOB 快速载入，避免 JSON 反序列化）。

        校验：空值 / 长度不是 `dim` 个 float32 / 未按 float32 对齐，全部抛
        ``ValueError`` 并说明期望字节数——此前直接 `np.frombuffer` 会让维度不符的脏数据
        一路流到 `matrix @ qv`，在那里炸成难以定位的 ``ValueError``（或静默给出错向量）。
        """
        if not data:
            raise ValueError("向量为空（不可比较标记或空值），无法还原为 numpy 向量")
        expected = self.dim * ITEM_SIZE
        if len(data) != expected:
            raise ValueError(
                f"向量字节数不符：期望 {expected}（dim={self.dim} × float32 {ITEM_SIZE} 字节），"
                f"实际 {len(data)}"
            )
        return np.frombuffer(data, dtype=VECTOR_DTYPE)


class NgramEmbedding(EmbeddingClient):
    """v1：字符 n-gram 哈希 TF 向量（确定性、本地、零费用）。"""

    is_semantic: bool = False
    # 向量语义版本。**改变向量输入文本的口径时必须改它**：
    # 知识库按 (page_fingerprint, embedding_version) 分桶，版本一致就默认可比。
    # 早期向量输入是「元素文本 + 兄弟 + 标签路径」，会让同页不同元素余弦相似度 0.93+
    # （结构信号主导），L3 因此会误采纳别的元素的修复。改为「只用元素自身语义字段」后
    # 旧向量与新查询向量**不可比**，故版本号变更，让旧条目自然退出 L3 分桶
    # （L1 repair_key 不受影响，历史案例仍可精确命中）。
    SEMANTIC_TEXT_EPOCH = "sem2"

    def __init__(self, dim: int = 512, ngram_max: int = 2):
        if isinstance(dim, bool) or not isinstance(dim, int) or dim < 1:
            raise ValueError(f"NgramEmbedding.dim 必须为正整数: {dim!r}")
        if isinstance(ngram_max, bool) or not isinstance(ngram_max, int) or ngram_max < 1:
            raise ValueError(f"NgramEmbedding.ngram_max 必须为正整数: {ngram_max!r}")
        self._dim = dim
        self._ngram_max = ngram_max
        # 版本号含 dim：库中向量按 (page_fingerprint, embedding_version) 分桶，
        # 若版本不含 dim，用户调整 dim 后新旧向量同版本不同维度，find_semantic 的
        # numpy 矩阵乘法会直接 ValueError 崩溃。
        # 含 SEMANTIC_TEXT_EPOCH：向量输入口径变化时旧向量不得与新查询混算（见类注释）。
        self.embedding_version = f"v1-ngram-{dim}-{self.SEMANTIC_TEXT_EPOCH}"

    @property
    def dim(self) -> int:
        """向量维度（分量个数）；与 embedding_version 中记录的 dim 同源。"""
        return self._dim

    def embed(self, text: str) -> bytes:
        """n-gram 哈希 TF 向量（L2 范数归一化）；无有效词元或范数非法时返回 `UNCOMPARABLE` 空标记。

        不可比较标记而非零向量：`""` / `"   "` / `"！！"` 这类文本零 n-gram，
        返回零向量会让下游余弦得到 ``nan``（见模块 docstring 的"不可比较契约"）。
        """
        tokens = _TOKEN_RE.findall(text or "")
        if not tokens:
            return UNCOMPARABLE
        # 用 Counter 聚合重复 gram，避免长文本对相同特征重复计算 md5
        counts: Counter[str] = Counter()
        token_len = len(tokens)
        for n in range(1, min(self._ngram_max, token_len) + 1):
            for i in range(token_len - n + 1):
                counts["".join(tokens[i : i + n])] += 1
        if not counts:
            return UNCOMPARABLE
        vec = np.zeros(self._dim, dtype=VECTOR_DTYPE)
        for gram, freq in counts.items():
            idx = (
                int.from_bytes(hashlib.md5(gram.encode("utf-8")).digest()[:4], "little") % self._dim
            )
            vec[idx] += float(freq)
        norm = float(np.linalg.norm(vec))
        if not math.isfinite(norm) or norm <= 0.0:
            return UNCOMPARABLE
        normalized = (vec / norm).astype(VECTOR_DTYPE, copy=False)
        if not np.isfinite(normalized).all():
            return UNCOMPARABLE
        return normalized.tobytes()


def _model_slug(model_name: str) -> str:
    """将模型名归一为稳定版本片段（例：BAAI/bge-small-zh-v1.5 → bge-small-zh-v1.5）。"""
    tail = (model_name or "").strip().rsplit("/", 1)[-1]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", tail).strip("-").lower()
    return slug or "model"


class FastEmbedClient(EmbeddingClient):
    """v2：基于 fastembed 本地 ONNX 模型的语义向量客户端（默认 BAAI/bge-small-zh-v1.5）。

    采用 fastembed 原生两段初始化（不手写缓存目录探测）：
    1. 先尝试 `local_files_only=True`（本地命中则零网络秒开）；
    2. 未命中且配置允许联网（`local_files_only=False`）时再试 `local_files_only=False` 下载；
    3. 任一步失败抛明确异常，由 `get_embedding_for_settings(..., allow_fallback=True)` 安全降级回 ngram。
    """

    DEFAULT_MODEL = "BAAI/bge-small-zh-v1.5"
    is_semantic: bool = True

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        *,
        cache_dir: str | None = None,
        local_files_only: bool = False,
    ):
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise ImportError(
                '未安装 fastembed 语义向量依赖，请执行 pip install -e ".[semantic]"'
            ) from exc

        self._model_name = model_name
        self._cache_dir = cache_dir
        self._local_files_only = bool(local_files_only)
        cache_key = (TextEmbedding, model_name, cache_dir or "")

        with _FASTEMBED_LOCK:
            cached = _FASTEMBED_MODELS.get(cache_key)
            if cached is None:
                base_kwargs: dict[str, Any] = {"model_name": model_name}
                if cache_dir:
                    base_kwargs["cache_dir"] = cache_dir

                try:
                    model = TextEmbedding(**base_kwargs, local_files_only=True)
                except Exception as local_exc:  # noqa: BLE001 - 本地未缓存时按配置决定是否联网下载
                    if self._local_files_only:
                        raise RuntimeError(
                            f"fastembed 本地缓存未命中且 local_files_only=True（model={model_name!r}）: {local_exc}"
                        ) from local_exc
                    try:
                        model = TextEmbedding(**base_kwargs, local_files_only=False)
                    except Exception as download_exc:  # noqa: BLE001
                        raise RuntimeError(
                            f"fastembed 模型加载/下载失败（model={model_name!r}）: {download_exc}"
                        ) from download_exc

                probe = list(model.embed(["probe"]))
                if not probe:
                    raise RuntimeError(f"fastembed 模型探针未返回向量（model={model_name!r}）")
                probe_arr = np.asarray(probe[0], dtype=VECTOR_DTYPE).reshape(-1)
                if probe_arr.size == 0:
                    raise RuntimeError(f"fastembed 模型返回空维度向量（model={model_name!r}）")
                cached = (model, int(probe_arr.size))
                _FASTEMBED_MODELS[cache_key] = cached

        self._model, self._dim = cached
        self.embedding_version = (
            f"v2-fastembed-{_model_slug(model_name)}-{NgramEmbedding.SEMANTIC_TEXT_EPOCH}"
        )

    @property
    def dim(self) -> int:
        return self._dim

    def embed_many(self, texts: Sequence[str]) -> list[bytes]:
        """单次 ONNX 批量推理并 L2 归一化为 float32 bytes；纯空白输入返回 UNCOMPARABLE。"""
        results: list[bytes] = [UNCOMPARABLE] * len(texts)
        non_empty_indices: list[int] = []
        non_empty_texts: list[str] = []
        for idx, raw in enumerate(texts):
            cleaned = (raw or "").strip()
            if cleaned:
                non_empty_indices.append(idx)
                non_empty_texts.append(cleaned)
        if not non_empty_texts:
            return results

        vectors = list(self._model.embed(non_empty_texts))
        if len(vectors) != len(non_empty_texts):
            raise RuntimeError(
                f"fastembed 返回向量数量与输入不一致: expected={len(non_empty_texts)}, "
                f"actual={len(vectors)}"
            )
        for idx, raw_vec in zip(non_empty_indices, vectors, strict=True):
            vec = np.asarray(raw_vec, dtype=VECTOR_DTYPE).reshape(-1)
            if vec.size != self._dim or not np.isfinite(vec).all():
                results[idx] = UNCOMPARABLE
                continue
            norm = float(np.linalg.norm(vec))
            if not math.isfinite(norm) or norm <= 0.0:
                results[idx] = UNCOMPARABLE
                continue
            normalized = (vec / norm).astype(VECTOR_DTYPE, copy=False)
            if not np.isfinite(normalized).all():
                results[idx] = UNCOMPARABLE
                continue
            results[idx] = normalized.tobytes()
        return results

    def embed(self, text: str) -> bytes:
        return self.embed_many([text])[0]


def comparable_embedding(
    embedding: Any, text: str, *, log: logging.Logger | None = None
) -> bytes | None:
    """把文本向量化为「可比较」的 bytes；不可比较 → None（供检索与沉淀共用，防两处漂移）。"""
    if not (text or "").strip():
        return None
    data = embedding.embed(text)
    if not data:
        return None
    checker = getattr(embedding, "is_comparable", None)
    if callable(checker):
        try:
            return data if checker(data) else None
        except TypeError:  # 期望 is_comparable(bytes) -> bool；不符则退化为本地判据（不静默）
            (log or logger).debug(
                "is_comparable() 签名不符（期望 is_comparable(bytes)->bool），退化本地判据"
            )
    if len(data) % ITEM_SIZE != 0:
        return None
    vec = np.frombuffer(data, dtype=VECTOR_DTYPE)
    return data if bool(np.isfinite(vec).all() and np.any(vec != 0.0)) else None


def get_embedding_for_settings(
    settings: Settings, *, allow_fallback: bool = True
) -> EmbeddingClient | None:
    """按配置构建可用 EmbeddingClient；`fastembed` 不可用时按 `allow_fallback` 降级或中止。

    - `allow_fallback=True`（运行时默认）：缺包 / 无本地缓存断网 / 加载失败记 warning 后
      安全降级回 `NgramEmbedding(dim=cfg.dim)`，绝不阻断业务测试；
    - `allow_fallback=False`（离线基准 `--embedding fastembed` 与 `--reindex`）：直接抛
      `RuntimeError`，严禁拿 `ngram` 冒充 `fastembed`。
    """
    cfg = settings.embedding
    if not cfg.enabled:
        return None
    try:
        import numpy  # noqa: F401 - 需 numpy 才支持向量运算
    except ImportError:
        return None
    if cfg.method == "ngram":
        return NgramEmbedding(dim=cfg.dim)
    if cfg.method == "fastembed":
        try:
            return FastEmbedClient(
                model_name=cfg.model_name,
                cache_dir=cfg.cache_dir,
                local_files_only=cfg.local_files_only,
            )
        except Exception as exc:  # noqa: BLE001 - 缺包/断网/损坏统一受 allow_fallback 控制
            if allow_fallback:
                logger.warning(
                    "fastembed 初始化失败（%s），运行时自动降级回 NgramEmbedding(dim=%d)",
                    exc,
                    cfg.dim,
                )
                return NgramEmbedding(dim=cfg.dim)
            raise RuntimeError(
                f'fastembed 不可用（allow_fallback=False）：{exc}；请先执行 pip install -e ".[semantic]"'
            ) from exc
    return None  # pragma: no cover - 受 Literal + 加载期校验保护，防御性兜底
