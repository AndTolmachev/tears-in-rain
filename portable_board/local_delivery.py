"""Git единственного локального участника. Переходами управляет координатор."""

import json
import re
import subprocess
from hashlib import sha256
from pathlib import Path
from typing import Any

from bootstrap import repository, separate
from project import PACKAGE, Project, content, environment, git, is_object


def binding(project: Project, *, write: bool = False) -> tuple[Path, dict[str, Any]]:
    profile = json.loads(content(project.board / "project.json") or "{}")
    key = sha256(profile["product"].encode()).hexdigest()
    owner = Path.home().resolve() / ".portable-board"
    saved = json.loads(content(owner / f"{key}.json") or "{}")
    if saved.get("confirmed") is not True:
        raise ValueError("Нет подтверждённой привязки продукта")
    plan = saved["plan"]
    if write and plan.get("code") != "write":
        raise ValueError("Нет разрешения на изменение кода участника")
    (participant,) = profile["participants"]
    (allowed,) = plan["participants"]
    root = Path(saved["root"])
    control = project.board.parent
    if (
        root.resolve() != root
        or saved["installation"] != str(PACKAGE.parent)
        or saved["management_common"] != str(project.common)
        or plan["management_root"] != str(control)
        or plan["product"] != profile["product"]
        or plan.get("generation", 1) != profile.get("generation")
        or allowed["id"] != participant["id"]
        or allowed["root"] != str(root)
        or participant["branch"] != "main"
    ):
        raise ValueError("Привязка продукта изменилась")
    separate(root, control)
    common = repository(root)
    separate(common, control)
    if str(common) != saved["common"] or repository(control) != project.common:
        raise ValueError("Изменился репозиторий продукта")
    return root, profile


def admission(
    project: Project, root: Path, ticket: str, meta: dict[str, str], approved: bytes
) -> dict[str, Any]:
    bound, profile = binding(project)
    participant = profile["participants"][0]
    if (
        root != bound
        or project.storage != "local"
        or project.stage
        or participant.get("push") != "local"
        or participant.get("stage") != "disabled"
        or profile.get("common_stage", "disabled") != "disabled"
    ):
        raise ValueError("Локальное завершение недоступно")
    record = json.loads(meta["local_admission"])
    rules = content(root / ".board/checks.json")
    expected = dict(
        product=profile["product"],
        generation=profile["generation"],
        ticket=ticket,
        participant=participant["id"],
        full="green",
        push="local",
        stage="disabled",
        common_stage="disabled",
        requirements=sha256(approved).hexdigest(),
        rules=sha256((rules or "").encode()).hexdigest(),
        sha=meta.get("approved_sha"),
    )
    if (
        not rules
        or not is_object(record)
        or set(record) != set(expected) | {"tree", "base_sha", "run"}
        or any(record.get(k) != v for k, v in expected.items())
        or not isinstance(record["run"], str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]+", record["run"])
        or not all(
            isinstance(record[k], str) and re.fullmatch("[0-9a-f]{40}", record[k])
            for k in ("sha", "base_sha", "tree")
        )
    ):
        raise ValueError("Недействительный локальный допуск")
    sha, base = record["sha"], record["base_sha"]
    if (
        git(root, "rev-parse", f"refs/heads/task/{ticket}") != sha
        or git(root, "rev-parse", f"{sha}^{{tree}}") != record["tree"]
        or git(root, "merge-base", base, sha) != base
    ):
        raise ValueError("Изменился кандидат слияния")
    return record


def divergence(root: Path, head: str, sha: str) -> str:
    result = subprocess.run(
        ["git", "merge-tree", "--write-tree", head, sha],
        cwd=root,
        env=environment(),
        capture_output=True,
        timeout=30,
    )
    if result.returncode not in (0, 1):
        raise ValueError("Не удалось проверить объединение с main")
    return "conflict" if result.returncode else "recheck"


def merge(root: Path, record: dict[str, Any]) -> str:
    """Сдвигаем main только с проверенной базы. Чужие изменения не сбрасываем."""
    base, sha = record["base_sha"], record["sha"]
    if git(root, "status", "--porcelain"):
        raise ValueError("Основная копия участника содержит изменения")
    commit = git(
        root,
        "commit-tree",
        record["tree"],
        "-p",
        base,
        "-p",
        sha,
        "-m",
        f"Portable-Board-Run: {record['run']}",
    )
    try:
        git(root, "update-ref", "refs/heads/main", commit, base)
    except ValueError:
        if git(root, "rev-parse", "main") == base:
            raise
        return ""
    git(root, "read-tree", "-u", "-m", base, commit)
    return commit
