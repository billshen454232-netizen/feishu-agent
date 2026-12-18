"""Source attribution helpers shared by the Gateway and the nightly audit runner."""
from collections import Counter
from typing import Any, Iterable


def summarize_askers(events: Iterable[dict[str, Any]]) -> str:
    counts: Counter[str] = Counter()
    latest: dict[str, int] = {}
    names: dict[str, tuple[int, str]] = {}
    for event in events:
        name = event.get("asker") or ""
        user_id = event.get("asker_id") or ""
        key = user_id or name
        if not key:
            continue
        timestamp = int(event.get("timestamp") or 0)
        counts[key] += 1
        latest[key] = max(timestamp, latest.get(key, 0))
        if name and name != user_id and (key not in names or timestamp >= names[key][0]):
            names[key] = (timestamp, name)
    ranked = sorted(counts, key=lambda key: (-counts[key], -latest[key], key))
    display = list(dict.fromkeys(names[key][1] if key in names else key for key in ranked))
    result = "、".join(display[:3])
    return f"{result}等{len(display)}人" if len(display) > 3 else result
