from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, Tuple


@dataclass(frozen=True)
class Check:
    id: str
    title: str
    category: str
    scope: str  # "regional" or "global"
    permissions: Tuple[str, ...]
    fn: Callable


REGISTRY: Dict[str, Check] = {}


def check(id: str, title: str, category: str, scope: str = "regional", permissions: Tuple[str, ...] = ()):
    def deco(fn):
        REGISTRY[id] = Check(id=id, title=title, category=category, scope=scope, permissions=permissions, fn=fn)
        return fn

    return deco
