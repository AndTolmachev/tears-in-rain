"""Проверка локальной поставки на снимке одного продукта."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from cards import histories, read_card, worktrees
from project import PACKAGE, Project, environment, git, journal, load, locked, replace

if TYPE_CHECKING:
    from .coordinator import read_queue
else:
    from coordinator import read_queue


def read_state(project: Project) -> str:
    trees = worktrees(project)
    history = histories(project)
    cards: list[dict[str, object]] = []
    for path in sorted((project.board / "tickets").glob("*.md")):
        card = read_card(path, trees, history.get(path.stem))
        for key in ("version", "mtime"):
            card.pop(key)
        cards.append(card)
    gates = list(journal(project.board / "gates.jsonl"))
    flow = list(journal(project.board / "flow.jsonl"))
    data = json.dumps([cards, gates, flow, read_queue(project).encode()], sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


def verify(install: Path, root: Path, expected: str) -> None:
    revision = json.loads((root / "board/project.json").read_text())["revision"].lower()
    if git(install, "rev-parse", "HEAD") != revision or git(
        install, "status", "--porcelain", "--ignored"
    ):
        raise ValueError("Изменилась проверяемая установка")
    result = subprocess.run(
        [sys.executable, "-B", install / "portable_board/update.py", root],
        env=environment(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode or result.stdout.strip() != expected:
        raise ValueError(f"версия несовместима: {result.stderr.strip()}")


def snapshot(project: Project, target: str, copy: Path | None = None) -> str:
    root = project.board.parent
    digest = hashlib.sha256()
    paths = [
        root / ".git/queue.json",
        *sorted(project.common.glob("*-requirements.json")),
        project.board / "board.json",
        project.board / "project.json",
        project.board / "flow.jsonl",
        project.board / "gates.jsonl",
    ]
    for folder in ("board/tickets", "docs/epics", ".runs/results"):
        paths.extend(sorted((root / folder).rglob("*")))
    for path in paths:
        if path.resolve() != path:
            raise ValueError(f"Недопустимый путь {path}")
        if not path.is_file():
            continue
        data = path.read_bytes()
        if path == project.board / "project.json":
            data = json.dumps(json.loads(data) | dict(revision=target), sort_keys=True).encode()
        rel = path.relative_to(root)
        digest.update(bytes(rel) + b"\0" + hashlib.sha256(data).digest())
        if copy:
            dest = copy / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    return digest.hexdigest()


def trial(project: Project, install: Path, target: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        git(root, "init")
        with locked(project):
            stamp = snapshot(project, target, root)
        sample = Project(
            root / ".git", project.name, project.prefix, project.gate, project.stage, target
        )
        verify(install, root, read_state(sample))
        return stamp


def reply(
    project: Project, target: str, install: Path, status: str, waiting: list[str] | None = None
) -> None:
    print(
        json.dumps(
            dict(
                product=project.name,
                active=target if status == "updated" else project.revision,
                target=target,
                install=str(install),
                status=status,
                waiting=waiting or [],
            ),
            ensure_ascii=False,
        ),
        flush=True,
    )


def outstanding(project: Project) -> list[str]:
    state = read_queue(project)
    pending: set[str] = set()
    for _, event in journal(project.board / "flow.jsonl"):
        run = event.get("run_id")
        if not run:
            continue
        if event["event"] == "start":
            pending.add(run)
        elif event["event"] in ("done", "stop", "failed", "interrupted", "wait"):
            pending.discard(run)
    for intent in state.active.values():
        if intent.completed is None and not intent.reason and not intent.retry_ready:
            pending.add(intent.assignment["run_id"])
    if state.merge:
        pending.add(state.merge["run"])
    if state.pending_push.get("phase") == "start":
        pending.add(state.pending_push["run"])
    return sorted(pending)


def continue_update(project: Project) -> None:
    record = project.common / "update.json"
    with locked(project):
        if not record.exists():
            return
        state = json.loads(record.read_text())
        if state["phase"] != "waiting":
            return
        target = state["target"]
        install = Path(state["install"])
        waiting = outstanding(project)
        if waiting != state["waiting"]:
            replace(record, json.dumps(state | dict(waiting=waiting)))
        if waiting:
            reply(project, target, PACKAGE.parent, "waiting", waiting)
            return
    try:
        switch(project, target, install)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        with locked(project):
            if record.exists():
                current = json.loads(record.read_text())
                if current["phase"] == "waiting" and current["install"] == str(install):
                    record.unlink()
                    shutil.rmtree(install)
        raise ValueError(
            f"{project.name}: {project.revision} → {target}: версия несовместима: {exc}"
        ) from exc


def switch(project: Project, target: str, install: Path) -> None:
    record = project.common / "update.json"
    profile = project.board / "project.json"
    while True:
        stamp = trial(project, install, target)
        with locked(project):
            if not record.exists() or json.loads(record.read_text())["install"] != str(install):
                raise ValueError("Запрос обновления изменился")
            if waiting := outstanding(project):
                reply(project, target, PACKAGE.parent, "waiting", waiting)
                return
            if snapshot(project, target) != stamp:
                continue
            original = profile.read_text()
            if json.loads(original)["revision"].lower() != project.revision:
                raise ValueError("Профиль изменён")
            expected = read_state(project)
            state = dict(
                phase="checking",
                previous=project.revision,
                old=str(PACKAGE.parent),
                target=target,
                install=str(install),
                stamp=stamp,
                expected=expected,
                original=original,
            )
            reply(project, target, PACKAGE.parent, "ready")
            replace(record, json.dumps(state))
            replace(
                profile,
                json.dumps(
                    json.loads(original) | dict(revision=target), ensure_ascii=False, indent=2
                )
                + "\n",
            )
            try:
                verify(install, project.board.parent, expected)
            except (ValueError, OSError, subprocess.TimeoutExpired):
                if snapshot(project, target) == stamp:
                    replace(profile, original)
                    verify(PACKAGE.parent, project.board.parent, expected)
                    replace(
                        record, json.dumps(state | dict(phase="confirmed", active=project.revision))
                    )
                raise
            replace(record, json.dumps(state | dict(phase="confirmed")))
            break
    resume(project, install, target)


def resume(project: Project, install: Path, target: str, *, replay: bool = False) -> None:
    if replay or project.autonomous:
        args = sys.argv[1:] if replay else ["--project", str(project.board.parent), "queue"]
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                install / "portable_board",
                *args,
            ],
            env=environment(),
            timeout=3600,
        )
        if result.returncode:
            raise SystemExit(result.returncode)
    reply(project, target, install, "updated")


def recover(common: Path, *, queue: bool) -> None:
    """До чтения профиля выяснить, какая установка может его читать."""
    record = common / "update.json"
    if not record.exists():
        return
    if common.name != ".git" or record.is_symlink():
        raise ValueError("Недопустимый путь состояния доски")
    root = common.parent
    profile = root / "board/project.json"
    if profile.resolve() != profile:
        raise ValueError("Недопустимый путь профиля")
    with (common / "portable-board.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not record.exists():
            return
        state = json.loads(record.read_text())
        if state["phase"] == "waiting":
            return
        install = Path(state["install"])
        old = Path(state["old"])
        target = state["target"]
        if (
            install.parent != common
            or install.resolve() != install
            or not install.name.startswith("portable-install-")
        ):
            raise ValueError("Неверная установка обновления")
        config = json.loads(profile.read_text())
        active = config["revision"].lower()
        if state["phase"] == "confirmed":
            if active == target and PACKAGE.parent == old and old != install:
                if git(install, "rev-parse", "HEAD") != target or git(
                    install, "status", "--porcelain", "--ignored"
                ):
                    raise ValueError("Изменилась установка обновления")
                os.execv(
                    sys.executable,
                    [sys.executable, "-B", str(install / "portable_board"), *sys.argv[1:]],
                )
            return
        if active not in (target, state["previous"]) or state["phase"] != "checking":
            raise ValueError("Неизвестная версия при восстановлении")
        project = Project(
            common,
            config["name"],
            config["prefix"],
            (),
            (),
            active,
            config.get("autonomous") is True,
        )
        unchanged = snapshot(project, target) == state["stamp"]
        expected = state["expected"] if unchanged else read_state(project)
        if active == target:
            try:
                verify(install, root, expected)
            except (ValueError, OSError, subprocess.TimeoutExpired):
                if not unchanged:
                    raise
                replace(profile, state["original"])
                active = state["previous"]
        if active == state["previous"]:
            verify(old, root, expected)
            install = old
        # Даже после отката старой очереди без Intent нужна сверка журнала.
        replace(record, json.dumps(state | dict(phase="confirmed", active=active)))
    if not queue:
        os.execv(
            sys.executable, [sys.executable, "-B", str(install / "portable_board"), *sys.argv[1:]]
        )
    resume(project, install, active, replay=True)
    raise SystemExit(0)


def update(project: Project, source: str, target: str) -> None:
    label = f"{project.name}: {project.revision} → {target}"
    if not source.strip() or not re.fullmatch("[a-f0-9]{40}", target):
        raise ValueError(f"{label}: версия недоступна")
    if target == project.revision:
        with locked(project):
            reply(project, target, PACKAGE.parent, "unchanged")
        return
    install = Path(tempfile.mkdtemp(dir=project.common, prefix="portable-install-"))
    try:
        local = Path(source).resolve(strict=True)
        git(install, "init")
        git(
            install,
            "-c",
            "protocol.allow=never",
            "-c",
            "protocol.file.allow=always",
            "fetch",
            str(local),
            target,
        )
        git(install, "checkout", "--detach", target)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        shutil.rmtree(install)
        raise ValueError(f"{label}: версия недоступна: {exc}") from exc
    record = project.common / "update.json"
    with locked(project):
        if record.exists() and json.loads(record.read_text())["phase"] != "confirmed":
            shutil.rmtree(install)
            raise ValueError(f"{label}: обновление уже запрошено")
        replace(
            record,
            json.dumps(
                dict(
                    phase="waiting",
                    previous=project.revision,
                    old=str(PACKAGE.parent),
                    target=target,
                    install=str(install),
                    waiting=outstanding(project),
                )
            ),
        )
    continue_update(project)


if __name__ == "__main__":
    print(read_state(load(Path(sys.argv[1]))))
