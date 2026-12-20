"""Проверка точек входа Veasy и подключение остановленной копии."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import flow
import reconcile
from cards import worktrees
from project import PACKAGE, Project, git, is_object, load, publish

if TYPE_CHECKING:
    from scripts import attempts
else:
    import veasy_attempts as attempts


def diagnose(tree: Path) -> dict[str, object]:
    root = Path(git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    branch = git(tree, "branch", "--show-current")
    match = re.fullmatch(r"task/(VE-[0-9]+)", branch)
    return dict(
        root=str(root),
        ticket=match[1] if match else None,
        revision=git(PACKAGE, "rev-parse", "HEAD"),
    )


def check_pilot(path: Path, revision: str) -> None:
    proof = json.loads(path.read_bytes())
    if not (
        is_object(proof)
        and proof.get("scenario") == "UC-01"
        and proof.get("ok") is True
        and proof.get("revision") == revision
    ):
        raise ValueError(f"{path}: нет свидетельства пилота UC-01 для {revision}")


def check_entries(main: Path, revision: str, report: dict[str, object]) -> None:
    listing = git(main, "worktree", "list", "--porcelain", "-z")
    checks: list[dict[str, object]] = []
    report["checks"] = checks
    errors: list[str] = []
    for record in listing.split("\0\0"):
        if not record:
            continue
        fields = dict(line.split(" ", 1) for line in record.split("\0") if " " in line)
        tree = Path(fields["worktree"])
        match = re.fullmatch(r"refs/heads/task/(VE-[0-9]+)", fields.get("branch", ""))
        expected = dict(root=str(main), ticket=match[1] if match else None, revision=revision)
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "scripts/step.py",
                    "diagnose",
                    "--install",
                    str(PACKAGE.parent),
                ],
                cwd=tree,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode:
                raise ValueError(result.stderr or result.stdout or f"код {result.returncode}")
            actual = json.loads(result.stdout)
            if actual != expected:
                raise ValueError(f"получено {actual}, ожидалось {expected}")
            checks.append(dict(path=str(tree), **expected))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            errors.append(f"{tree}: {exc}")
    if errors or not checks:
        raise ValueError("; ".join(errors) or "нет деревьев Git")


def validate_permit(path: Path, identity: dict[str, str]) -> None:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{path}: нужен обычный файл допуска")
    data = json.loads(path.read_bytes())
    if not is_object(data):
        raise ValueError(f"{path}: неверный допуск")
    snapshot = data.get("snapshot_id")
    if (
        not isinstance(snapshot, str)
        or not re.fullmatch("[0-9a-f]{64}", snapshot)
        or data != {"snapshot_id": snapshot, **identity}
    ):
        raise ValueError(f"{path}: неверный допуск")


def wait(project: Project, tree: Path, ticket: str, step: str, note: str) -> None:
    main = project.common.parent
    if not project.valid_id(ticket) or worktrees(project).get(ticket) != tree.resolve():
        raise ValueError(f"{tree}: нужно дерево task/{ticket}")
    if not step or attempts.card_place(main, ticket)[1] != step:
        raise ValueError(f"{ticket}: карточка не на шаге {step}")
    current = attempts.current(attempts.read_events(main), ticket, step)
    if not current or not current.run_id:
        raise ValueError(f"{ticket}: нет открытой попытки с номером на шаге {step}")
    if not flow.record(
        "wait", ticket=ticket, step=step, why="machine", note=note, run_id=current.run_id, cwd=main
    ):
        raise ValueError(f"{ticket}: не удалось записать ожидание в {project.board / 'flow.jsonl'}")
    print(f"{ticket} ждёт machine: {step}")


def run(args: argparse.Namespace) -> None:
    tree: Path = args.project
    report: dict[str, object] = {}
    for key in list(os.environ):
        if key.startswith("GIT_") or key == "VEASY_FLOW_LOG":
            del os.environ[key]
    try:
        if not tree.is_absolute():
            raise ValueError("нужен абсолютный путь проекта")
        if args.command == "diagnose":
            print(json.dumps(diagnose(tree)))
            return
        main = Path(git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
        with flow.claim(main):
            project = load(tree)
            revision = git(PACKAGE, "rev-parse", "HEAD")
            report["revision"] = revision
            permit = project.common / "portable-board-veasy.json"
            identity = dict(root=str(main), install=str(PACKAGE.parent), revision=revision)
            if args.command == "wait":
                if not permit.exists():
                    check_entries(main, revision, report)
                    raise ValueError(f"{permit}: подключение не подтверждено")
                validate_permit(permit, identity)
                wait(project, tree, args.ticket, args.step, args.note)
                return
            if tree.resolve() != main or not args.writers_stopped:
                raise ValueError(f"нужна основная копия {main} и --writers-stopped")
            if not args.run.is_absolute() or not args.pilot.is_absolute():
                raise ValueError("нужны абсолютные пути снимка и свидетельства")
            check_pilot(args.pilot, revision)
            check_entries(main, revision, report)
            verification = reconcile.verify(main, args.run, args.snapshot)
            report["verification"] = verification
            if not verification["ok"]:
                raise ValueError(f"{args.run}: данные расходятся со снимком")
            identity["snapshot_id"] = args.snapshot
            if os.path.lexists(permit):
                validate_permit(permit, identity)
            else:
                publish(permit, json.dumps(identity))
            print(json.dumps(dict(report, ok=True), ensure_ascii=False))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps(dict(report, ok=False, error=f"{tree}: {exc}"), ensure_ascii=False))
        raise SystemExit(2) from exc
