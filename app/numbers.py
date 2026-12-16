"""Check that numbers in an AI answer come from tool results (directly or as a simple derivation)."""
from __future__ import annotations

import bisect
import re

_NUM = re.compile(r"(?<![\w.,])[-−]?\$?\d{1,3}(?:[   ]\d{3})+(?:[.,]\d+)?%?|(?<![\w.,])[-−]?\$?\d+(?:[.,]\d+)?%?")
_DATE = re.compile(r"\b\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}:\d{2}\b")
_CODE = re.compile(r"<code>.*?</code>", re.S)


def _collect(obj, out: list[float]) -> None:
    if isinstance(obj, bool):
        return
    if isinstance(obj, (int, float)):
        out.append(float(obj))
    elif isinstance(obj, str):
        s = obj.strip()
        if len(s) <= 24 and re.fullmatch(r"-?\d+(?:\.\d+)?", s):
            out.append(float(s))
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _collect(v, out)


def known_numbers(tool_results: list) -> list[float]:
    vals: list[float] = []
    for r in tool_results:
        _collect(r, vals)
    uniq = sorted({round(v, 6) for v in vals})
    return uniq


def _parse(tok: str) -> tuple[float, bool] | None:
    t = tok.replace(" ", "").replace(" ", "").replace(" ", "").replace("$", "").replace("−", "-")
    pct = t.endswith("%")
    t = t.rstrip("%").replace(",", ".")
    try:
        return float(t), pct
    except ValueError:
        return None


def unverified(text: str, tool_results: list, question: str = "") -> list[str]:
    """Numbers in `text` that cannot be traced to tool results. Small integers, dates and times are ignored."""
    if not text:
        return []
    known = known_numbers(tool_results)
    if not known:
        known = []
    derived = set()
    ks = [k for k in known if abs(k) >= 1e-9]
    if len(ks) > 260:   # keep derivations cheap: prefer the larger (more meaningful) values
        ks = sorted(ks, key=abs)[-260:]
    for i, a in enumerate(ks):
        for b in ks[i + 1:]:
            derived.add(round(abs(a - b), 4))
            if b:
                derived.add(round(a / b * 100, 2))
                derived.add(round((a - b) / abs(b) * 100, 2))
                derived.add(round(a / b, 3))
            if a:
                derived.add(round(b / a * 100, 2))
                derived.add(round((b - a) / abs(a) * 100, 2))
                derived.add(round(b / a, 3))
    pool = sorted({abs(x) for x in (set(known) | derived | {round(k * 100, 4) for k in known if abs(k) <= 1})})
    q_nums = {p[0] for p in (_parse(t) for t in _NUM.findall(question or "")) if p}
    body = _CODE.sub(" ", _DATE.sub(" ", text))
    body = re.sub(r"https?://\S+", " ", body)
    bad = []
    for tok in _NUM.findall(body):
        p = _parse(tok)
        if not p:
            continue
        v, _pct = p
        if abs(v) <= 31 and float(v).is_integer():
            continue
        if 1900 <= v <= 2100 and float(v).is_integer():
            continue
        if v in q_nums:
            continue
        if _in_pool(abs(v), pool):
            continue
        bad.append(tok.strip())
    return bad


def _in_pool(v: float, pool: list[float]) -> bool:
    tol = max(v * 0.012, 0.051 if abs(v - round(v)) > 1e-9 or v < 10 else 0.51)
    i = bisect.bisect_left(pool, v - tol)
    return i < len(pool) and pool[i] <= v + tol
