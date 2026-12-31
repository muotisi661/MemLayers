"""Embedding 接口层：默认 BAAI/bge-small-zh-v1.5 经 FastEmbed（ONNX CPU，无 PyTorch）。

接口抽象不写死模型：索引层只依赖 Embedder 协议的 model_name / dim / embed，
换模型须重建索引（模型名与维度落索引元数据表）。
"""

from __future__ import annotations

from typing import Protocol, Sequence

DEFAULT_MODEL_NAME = "BAAI/bge-small-zh-v1.5"
DEFAULT_DIM = 512


class Embedder(Protocol):
    """embedding 提供方协议（测试可注入确定性假实现）。"""

    model_name: str
    dim: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class FastEmbedder:
    """FastEmbed ONNX CPU 实现；模型惰性加载，首次调用才下载/载入模型。"""

    def __init__(self, model_name: str = DEFAULT_MODEL_NAME, dim: int = DEFAULT_DIM) -> None:
        self.model_name = model_name
        self.dim = dim
        self._model = None

    def _ensure_model(self):
        if self._model is None:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name=self.model_name)
        return self._model

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        items = list(texts)
        if not items:
            return []
        model = self._ensure_model()
        vectors: list[list[float]] = []
        for vec in model.embed(items):
            row = [float(x) for x in vec]
            if len(row) != self.dim:
                raise ValueError(f"向量维度不符：{self.model_name} 期望 {self.dim}，实际 {len(row)}")
            vectors.append(row)
        return vectors


_DEFAULT_EMBEDDER: Embedder | None = None


def make_embedder() -> Embedder:
    """默认 embedder（进程内单例，避免每次请求重载 ONNX 模型）；测试可覆盖本函数。"""
    global _DEFAULT_EMBEDDER
    if _DEFAULT_EMBEDDER is None:
        _DEFAULT_EMBEDDER = FastEmbedder()
    return _DEFAULT_EMBEDDER
