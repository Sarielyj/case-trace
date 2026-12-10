from __future__ import annotations

from .base import Adapter


class AdapterRegistry:
    def __init__(self) -> None:
        self._adapters: dict[str, Adapter] = {}

    def register(self, family: str, adapter: Adapter) -> None:
        if family in self._adapters:
            raise ValueError(f"适配器已注册：{family}")
        self._adapters[family] = adapter

    def get(self, family: str) -> Adapter | None:
        return self._adapters.get(family)

    @property
    def families(self) -> tuple[str, ...]:
        return tuple(self._adapters)
