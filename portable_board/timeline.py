"""Шкала карточки по журналам переходов и шагов проекта."""

import time
from pathlib import Path
from typing import Any

from project import Project, journal


def events(path: Path, ticket: str) -> list[tuple[float, dict[str, Any]]]:
    return [(at, event) for at, event in journal(path) if event["ticket"] == ticket]


def timeline(project: Project, card: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    ticket = card["id"]
    flow = events(project.board / "flow.jsonl", ticket)
    gates = events(project.board / "gates.jsonl", ticket)
    titles = {c["id"]: c["title"] for c in config["columns"]}
    start = min([card["mtime"], *(at for at, _ in flow + gates)])
    end = time.time()
    changes = [
        (at, e) for at, e in flow if e["event"] in ("start", "resume", "wait", "done", "stop")
    ]
    columns: list[dict[str, Any]] = []
    total_work = 0.0
    waits: dict[str, float] = {}
    left = start
    for right, gate in [*gates, (end, {"from": card["status"]})]:
        rows: dict[str, dict[str, Any]] = {}
        work = 0.0
        waited: dict[str, float] = {}
        for i, (at, event) in enumerate(changes):
            a = max(left, at)
            b = min(right, changes[i + 1][0] if i + 1 < len(changes) else end)
            if b <= a or event["event"] in ("done", "stop"):
                continue
            step = event["step"]
            row = rows.setdefault(step, dict(id=step, title=step, spans=[], work=0, waits={}))
            kind = (event.get("why") or "unknown") if event["event"] == "wait" else "work"
            row["spans"].append({"from": a, "to": b, "kind": kind, "note": event.get("note", "")})
            if kind == "work":
                row["work"] += b - a
                work += b - a
            else:
                for counts in (row["waits"], waited, waits):
                    counts[kind] = counts.get(kind, 0) + b - a
        key = gate["from"]
        columns.append(
            {
                "id": key,
                "title": titles.get(key, key),
                "from": left,
                "to": right,
                "steps": list(rows.values()),
                "work": work,
                "waits": waited,
            }
        )
        left = right
        total_work += work
    return {
        "id": ticket,
        "title": card["title"],
        "from": start,
        "to": end,
        "total": end - start,
        "work": total_work,
        "spent": total_work,
        "waits": waits,
        "columns": columns,
        "decisions": [{k: gate[k] for k in ("at", "from", "to")} for _, gate in gates],
        "events": [{k: entry[k] for k in ("at", "step", "event")} for _, entry in flow],
        "journal": bool(flow),
    }
