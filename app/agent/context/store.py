"""外部存储：卸载内容的保存与按引用恢复。内存兜底，可插拔。"""
from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field
from typing import Protocol


class ExternalStore(Protocol):
    """外部存储协议——后续可接文件 / 向量库。"""

    def put(self, content: str, meta: dict | None = None) -> str: ...
    def get(self, ref: str) -> str | None: ...
    def exists(self, ref: str) -> bool: ...


@dataclass
class MemoryStore:
    """内存存储兜底（规范 §五B：无外部存储实现时使用）。"""

    _data: dict[str, str] = field(default_factory=dict)
    _meta: dict[str, dict] = field(default_factory=dict)
    _seq: itertools.count = field(default_factory=lambda: itertools.count(1))

    def put(self, content: str, meta: dict | None = None) -> str:
        ref = f"mem://{int(time.time() * 1000)}/{next(self._seq)}"
        self._data[ref] = content
        if meta:
            self._meta[ref] = meta
        return ref

    def get(self, ref: str) -> str | None:
        return self._data.get(ref)

    def exists(self, ref: str) -> bool:
        return ref in self._data

    def meta(self, ref: str) -> dict:
        return self._meta.get(ref, {})


_STORES: dict[str, ExternalStore] = {}


def get_store(kind: str = "memory") -> ExternalStore:
    """按配置取存储实现；未知类型回落内存兜底。"""
    if kind == "memory":
        if "memory" not in _STORES:
            _STORES["memory"] = MemoryStore()
        return _STORES["memory"]
    # 其他需注入依赖的实现由调用方 register_store 注册
    return _STORES.get(kind) or _STORES.setdefault("memory", MemoryStore())


def register_store(kind: str, store: ExternalStore) -> None:
    _STORES[kind] = store
