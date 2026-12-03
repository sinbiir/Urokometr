"""Грубое сопоставление русских фраз: «помыл посуду» ~ «помыть посуду»."""

from __future__ import annotations

import re

_STOP = {"сделал", "сделала", "сделано", "готово", "готова", "готов", "уже", "купил", "купила", "куплено"}


def stems(text: str) -> set[str]:
    words = re.findall(r"[a-zа-я0-9]+", text.lower().replace("ё", "е"))
    return {w[:4] if len(w) >= 5 else w for w in words if len(w) >= 3 and w not in _STOP}


def score(query: str, candidate: str) -> float:
    """Доля слов кандидата, которые встретились в запросе."""
    cand = stems(candidate)
    if not cand:
        return 0.0
    return len(cand & stems(query)) / len(cand)


def best_matches(query: str, candidates: list[tuple[int, str]], threshold: float = 0.5) -> list[int]:
    """Возвращает id лучших кандидатов; несколько id означают неоднозначность."""
    scored = [(score(query, text), key) for key, text in candidates]
    scored = [(s, key) for s, key in scored if s >= threshold]
    if not scored:
        return []
    top = max(s for s, _ in scored)
    return [key for s, key in scored if s == top]
