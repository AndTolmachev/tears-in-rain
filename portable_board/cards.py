"""Чтение Markdown и связей в пределах одного проекта."""

import json
import re
from pathlib import Path
from typing import Any

from access import repository_results
from project import Project, git, journal

LINKS = (
    "readme",
    "ui",
    "map",
    "acceptance",
    "arch",
    "arch_review",
    "story",
    "tests",
    "tests_review",
    "plan",
    "run",
    "review",
    "demo",
)


def worktrees(project: Project) -> dict[str, Path]:
    trees: dict[str, Path] = {}
    listing = git(project.board.parent, "worktree", "list", "--porcelain", "-z")
    for record in listing.split("\0\0"):
        fields = {
            key: value for line in record.split("\0") for key, _, value in [line.partition(" ")]
        }
        branch = fields.get("branch", "")
        if branch.startswith("refs/heads/task/"):
            trees[branch.removeprefix("refs/heads/task/")] = Path(fields["worktree"]).resolve()
    return trees


def linked_file(main: Path, trees: dict[str, Path], ticket: str, rel: str) -> Path | None:
    def safe(root: Path) -> Path | None:
        path = (root / rel).resolve()
        return path if path.is_relative_to(root) and path.is_file() else None

    if rel.startswith(".runs/results/"):
        path = main / rel
        return path if path.resolve() == path and path.is_file() else None
    if ticket in trees and (own := safe(trees[ticket])):
        return own
    if found := safe(main):
        return found
    others = (path for root in trees.values() if (path := safe(root)))
    return max(others, key=lambda p: p.stat().st_mtime, default=None)


def fields(path: Path) -> tuple[dict[str, str], str]:
    text = path.read_text(encoding="utf-8")
    header, separator, body = text.removeprefix("---\n").partition("\n---")
    if not text.startswith("---\n") or not separator:
        raise ValueError(f"{path}: нет шапки ---")
    meta = dict(line.split(":", 1) for line in header.splitlines() if ":" in line)
    meta = {key.strip(): value.strip() for key, value in meta.items()}
    return meta, body.lstrip("\n")


def is_story(meta: dict[str, str]) -> bool:
    return meta.get("kind") == "story" or (
        not meta.get("kind") and bool(meta.get("parent") and meta.get("story_id"))
    )


def histories(project: Project) -> dict[str, list[str]]:
    labels = {
        ("gate", "stop"): "Гейт не пройден",
        ("gate", "done"): "Гейт пройден",
        ("merge", "done"): "Слияние в main",
        ("push", "done"): "Отправлено в origin/main",
        ("stage", "wait"): "Стейдж ожидается",
        ("stage", "done"): "Стейдж подтверждён",
    }
    rows: dict[str, list[str]] = {}
    for _, entry in journal(project.board / "flow.jsonl"):
        label = labels.get((entry["step"], entry["event"]))
        if label and entry.get("run") and entry.get("sha"):
            rows.setdefault(entry["ticket"], []).append(f"- {entry['at']} {label} {entry['sha']}")
    return rows


def read_card(
    path: Path, trees: dict[str, Path], history: list[str] | None, project: Project | None = None
) -> dict[str, Any]:
    meta, body = fields(path)
    if is_story(meta) and history:
        body += "\n\n## Журнал\n\n" + "\n".join(history)
    linked: list[dict[str, str]] = []
    missing: list[dict[str, str]] = []
    main = path.parents[2]
    for field in LINKS:
        if not (rel := meta.get(field)):
            continue
        found = linked_file(main, trees, path.stem, rel)
        where = ""
        if found is None:
            missing.append(dict(field=field, path=rel))
            content = f"[файл не найден: {rel}]"
        else:
            content = found.read_text(encoding="utf-8")
            where = next((root.name for root in trees.values() if found.is_relative_to(root)), "")
        linked.append(dict(field=field, path=rel, text=content, where=where, summary=""))
    if is_story(meta) and (results := repository_results(main, path.stem)):
        linked.append(dict(field="Репозитории", path="", text=results, where="", summary=""))
    extra: dict[str, Any] = {}
    if project and project.repository_count and is_story(meta):
        queue = project.common / "queue.json"
        record: dict[str, Any] = (
            json.loads(queue.read_text()).get("distributed", {}).get(path.stem, {})
            if queue.exists()
            else {}
        )
        rows: list[dict[str, Any]] = record.get(
            "rows", json.loads(meta.get("repository_results", "[]"))
        )
        if not rows and record:
            for work in record["plan"]["works"].values():
                job = record["jobs"].get(work["id"], {})
                for name in work["checks"]:
                    row = {
                        key: work[key]
                        for key in ("repository", "component", "role", "reason", "mode")
                    }
                    rows.append(
                        dict(
                            row,
                            check_name=name,
                            check_status="running"
                            if record.get("phase") == "checking"
                            else "pending",
                            candidate_sha=job.get("candidate_sha", ""),
                            next_actor="исполнитель " + work["component"],
                        )
                    )
        extra.update(
            repository_story=True, repositories=rows, stage=meta.get("stage", "Ожидается поставка")
        )
        if rows:
            repos = {row["repository"] for row in rows}
            pending = {row["repository"] for row in rows if row["check_status"] != "passed"}
            extra["repository_progress"] = dict(total=len(repos), confirmed=len(repos - pending))
    version = (
        hash((body, json.dumps(extra), meta.get("step"), *(item["text"] for item in linked)))
        & 0xFFFFFFFFFFFF
    )
    order = meta.get("order", "")
    return {
        **{
            key: meta.get(key, "")
            for key in (
                "kind",
                "parent",
                "route",
                "readme",
                "story",
                "risk",
                "waiting",
                "train",
                "paused_from",
                "paused_why",
                "closed_why",
            )
        },
        **extra,
        "id": path.stem,
        "title": meta.get("title", path.stem).strip('"'),
        "status": meta.get("status", "backlog"),
        "epic": meta.get("epic", ""),
        "step": meta.get("step", ""),
        "order": float(order) if re.fullmatch(r"-?\d+(\.\d+)?", order) else 0,
        "body": body,
        "linked": linked,
        "missing": missing,
        "version": f"{version:012x}",
        "mtime": path.stat().st_mtime,
    }


def board_view(project: Project, config: dict[str, Any], done: int) -> dict[str, Any]:
    cards: list[dict[str, Any]] = []
    trees = worktrees(project)
    logs = histories(project)
    for path in (project.board / "tickets").glob(f"{project.prefix}-*.md"):
        if not project.valid_id(path.stem) or path.is_symlink() or not path.is_file():
            continue
        card = read_card(path, trees, logs.get(path.stem), project)
        summary = {k: v for k, v in card.items() if k not in ("body", "linked", "repositories")}
        if project.autonomous and card["parent"] and card["kind"] in ("", "story"):
            meta, _ = fields(path)
            if card["status"] in ("done", "merge", "stage-live"):
                summary["body"] = card["body"]
            if meta.get("approved_sha"):
                from workflow import admission

                _, summary["waiting"] = admission(project, path.stem, meta)
            reports = [item for item in card["linked"] if item["field"] in ("run", "review")]
            if reports:
                summary["linked"] = reports
        cards.append(summary)
    cards.sort(key=lambda t: (t["order"], t["id"]))
    by_id = {card["id"]: card for card in cards}
    for child in cards:
        owner = by_id.get(child["parent"])
        if (
            owner
            and owner["kind"] == "epic"
            and child["epic"]
            and child["epic"] == owner["epic"]
            and child["kind"] in ("", "story")
        ):
            child["in_epic"] = owner["status"] in ("requirements", "review-requirements")
            owner.setdefault("epic_stories", []).append(
                {k: child[k] for k in ("id", "title", "story")}
            )
    active = [t for t in cards if t["status"] != "done"]
    finished = sorted((t for t in cards if t["status"] == "done"), key=lambda t: -t["mtime"])
    return dict(config=config, tickets=active + finished[:done], done_total=len(finished))
