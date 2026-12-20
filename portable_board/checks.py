"""Полная проверка и допуск по ревизии истории."""

import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from .attempts import workspace
else:
    from attempts import workspace
from cards import fields, is_story
from project import Project, environment, git, is_object, journal, locked, replace
from workflow import ticket_path, unique_fields


def record(path: Path, **data: str) -> None:
    previous = path.read_text(encoding="utf-8")
    if previous and not previous.endswith("\n"):
        previous += "\n"
    entry = dict(data, at=datetime.now().astimezone().isoformat())
    replace(path, previous + json.dumps(entry, ensure_ascii=False) + "\n")


def story(project: Project, ticket: str) -> Path:
    path = ticket_path(project, ticket)
    if not path.is_file() or not is_story(fields(path)[0]):
        raise ValueError(f"{path}: нужна карточка истории")
    return path


def revision(project: Project, ticket: str) -> tuple[Path, str]:
    tree = workspace(project, ticket, create=False, approved=None)
    if git(tree, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError(f"{tree}: есть незакоммиченные изменения")
    return tree, git(tree, "rev-parse", "HEAD")


def gate(project: Project, ticket: str) -> int:
    if project.autonomous:
        raise ValueError("Используйте queue")
    with locked(project):
        story(project, ticket)
        if not project.gate:
            raise ValueError(f"{project.board}/project.json: нужна команда gate")
        tree, sha = revision(project, ticket)
        flow = project.board / "flow.jsonl"
        run = uuid4().hex
        attempt = dict(ticket=ticket, step="gate", mode="full", run=run, sha=sha)
        record(flow, **attempt, event="start")
        return full(project, tree, attempt)


def full(project: Project, tree: Path, attempt: dict[str, str]) -> int:
    ticket, run, sha = attempt["ticket"], attempt["run"], attempt["sha"]
    flow = project.board / "flow.jsonl"
    try:
        result = subprocess.run(
            [*project.gate, "full"],
            cwd=tree,
            env=environment(),
        )
        if revision(project, ticket) != (tree, sha):
            raise ValueError("дерево или HEAD изменились во время проверки, нужно ревью")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        record(flow, **attempt, event="stop", why=str(exc))
        raise ValueError(f"{tree}: {ticket} {run} {sha} stop: {exc}") from exc
    if result.returncode:
        record(flow, **attempt, event="stop", why=f"код {result.returncode}")
        print(ticket, run, sha, "stop")
        return 1
    record(flow, **attempt, event="done")
    print(ticket, run, sha, "done")
    return 0


def has_transition(transitions: Path, ticket: str, run: str, target: str) -> bool:
    return any(
        e.get("run") == run and e["ticket"] == ticket and e["to"] == target
        for _, e in journal(transitions)
    )


def transition(path: Path, run: str, source: str, target: str, waiting: str | None = None) -> None:
    text = path.read_text(encoding="utf-8")
    header, body = text.split("\n---", 1)
    header = re.sub(r"^[ \t]*status[ \t]*:.*$", f"status: {target}", header, flags=re.MULTILINE)
    if waiting is not None:
        header = re.sub(r"\n[ \t]*waiting[ \t]*:.*", "", header)
        if waiting:
            header += f"\nwaiting: {waiting}"
    updated = header + "\n---" + body
    if updated != text:
        replace(path, updated)
    record_transition(path, run, source, target)


def record_transition(path: Path, run: str, source: str, target: str) -> None:
    transitions = path.parent.parent / "gates.jsonl"
    if not has_transition(transitions, path.stem, run, target):
        record(transitions, ticket=path.stem, run=run, to=target, **{"from": source})


def merged_head(main: Path, attempt: dict[str, Any]) -> str:
    if not attempt.get("stage") and not attempt.get("operation"):
        return git(main, "rev-parse", "main")
    base = attempt["first_parent"] if attempt.get("operation") else attempt["base_sha"]
    commits = git(main, "rev-list", "--parents", "--first-parent", f"{base}..main")
    matches = [
        head
        for line in commits.splitlines()
        for head, *parents in [line.split()]
        if parents == [base, attempt["sha"]]
        and (
            not attempt.get("operation")
            or git(main, "log", "-1", "--format=%s", head) == attempt["operation"]
        )
    ]
    if len(matches) != 1:
        raise ValueError(f"{main}: нужен один merge-коммит с родителями {base} и {attempt['sha']}")
    return matches[0]


def confirmed(project: Project, head: str) -> bool:
    try:
        result = subprocess.run(
            [*project.stage, head],
            cwd=project.board.parent,
            env=environment(),
            capture_output=True,
            timeout=30,
        )
        if not result.returncode:
            return result.stdout.strip() == head.encode()
        print(f"Стейдж недоступен: код {result.returncode}", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Стейдж недоступен: {exc}", file=sys.stderr)
    return False


def finish(project: Project, path: Path, attempt: dict[str, Any], stage: str = "") -> None:
    main = project.board.parent
    sha, run = attempt["sha"], attempt["run"]
    flow = project.board / "flow.jsonl"
    if attempt["event"] == "start":
        head = merged_head(main, attempt)
        record(flow, **(attempt | {"event": "done", "main_sha": head}))
    else:
        head = attempt["main_sha"]
    if not attempt.get("stage"):
        transition(path, run, attempt["source"], "done")
        if not attempt.get("operation"):
            print(path.stem, run, sha, head)
        return
    if stage == "done":
        record_transition(path, run, attempt["source"], "stage-live")
    else:
        if not project.stage:
            raise ValueError(f"{project.board}/project.json: нужна команда stage")
        event = dict(ticket=path.stem, run=run, step="stage", sha=head)
        if not stage:
            git(main, "push", "origin", f"{head}:refs/heads/main")
            record(flow, **event, event="wait")
        transition(path, run, attempt["source"], "stage-live", head)
        if not confirmed(project, head):
            print(path.stem, run, sha, head, "waiting")
            return
        record(flow, **event, event="done")
    transition(path, run, "stage-live", "done", "")
    print(path.stem, run, sha, head, "done")


def merge(project: Project, ticket: str) -> None:
    if project.autonomous:
        raise ValueError("Используйте queue")
    with locked(project):
        merge_locked(project, ticket)


def merge_locked(project: Project, ticket: str, operation: str = "") -> None:
    path = story(project, ticket)
    main = project.board.parent
    main_tip(main)
    flow = project.board / "flow.jsonl"
    last: dict[str, Any] = {}
    previous: dict[str, Any] = {}
    stage = ""
    for _, entry in journal(flow):
        if entry["ticket"] != ticket:
            continue
        if entry["step"] == "gate" and entry.get("mode") == "full":
            last = entry
        if entry["step"] == "merge" and entry.get("gate_run"):
            previous = entry
            stage = ""
        if entry["step"] == "stage" and entry.get("run") == previous.get("run"):
            stage = entry["event"]
    status = fields(path)[0].get("status")
    # После записи перехода повторно открытая история требует нового допуска.
    if (
        previous
        and (
            status == "done"
            or previous["event"] == "start"
            or not has_transition(project.board / "gates.jsonl", ticket, previous["run"], "done")
        )
        and (stage or git(main, "merge-base", previous["sha"], "main") == previous["sha"])
    ):
        finish(project, path, previous, stage)
        return
    if status not in ("ready-merge", "merge"):
        raise ValueError(f"{path}: история не прошла ревью")
    tree, sha = revision(project, ticket)
    if last.get("event") != "done" or not last.get("run") or last.get("sha") != sha:
        raise ValueError(f"{tree}: нужен полный гейт для {sha}, попытка: {last.get('sha', 'нет')}")
    attempt = dict(
        ticket=ticket,
        step="merge",
        event="start",
        run=uuid4().hex,
        sha=sha,
        gate_run=last["run"],
        source=status,
    )
    if project.stage:
        attempt.update(stage="required", base_sha=git(main, "rev-parse", "main"))
    if operation:
        if project.stage:
            raise ValueError("Требуется локальный профиль")
        attempt.update(operation=operation, first_parent=git(main, "rev-parse", "main"))
    record(flow, **attempt)
    options = ["-m", operation] if operation else ["--no-edit"]
    git(main, "merge", "--no-ff", *options, sha)
    finish(project, path, attempt)


def red(project: Project, tree: Path, run: str, sha: str, example: str) -> tuple[str, str]:
    """Вернуть причину остановки и проверяемые факты без вывода процесса."""
    expected = json.loads(example)
    context = (
        f"Тест {expected['test']}, проверка {expected['check']}, ожидалось {expected['expected']}"
    )
    failure = ("Ошибка проверки", context)
    try:
        process = subprocess.run(
            [*project.gate, "red"],
            cwd=tree,
            env=environment(),
            input=json.dumps(dict(run_id=run, sha=sha, example=expected)),
            text=True,
            capture_output=True,
            timeout=180,
        )
        data = json.loads(process.stdout, object_pairs_hook=unique_fields)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return failure
    if process.returncode == 0 and data == {"result": "passed"}:
        return "Отсутствие функции не подтверждено", context
    if process.returncode == 2 and data == {"result": "error", "error": "ModuleNotFoundError"}:
        return "Ошибка загрузки", context + " — ModuleNotFoundError"
    if (
        process.returncode != 1
        or not is_object(data)
        or data.pop("result", None) != "failed"
        or data.keys() != expected.keys()
        or data["actual"] == data["expected"]
        or not all(isinstance(data[k], str) and data[k].strip() for k in ("input", "test", "check"))
    ):
        return failure
    facts = (
        f"Тест {data['test']}, проверка {data['check']}, вход {data['input']}, "
        f"ожидалось {data['expected']}, найдено {data['actual']}"
    )
    if json.dumps(data, sort_keys=True) != json.dumps(expected, sort_keys=True):
        return "Постороннее падение", facts
    return "", facts


def fast(project: Project, tree: Path, run: str, sha: str) -> tuple[str, str]:
    """Причина остановки и проверенные факты для отчёта."""
    invalid = ("Нет достоверного отчёта fast", "")
    try:
        process = subprocess.run(
            [*project.gate, "fast"],
            cwd=tree,
            env=environment(),
            input=json.dumps(dict(run_id=run, sha=sha)),
            text=True,
            capture_output=True,
            timeout=180,
        )
        data = json.loads(process.stdout, object_pairs_hook=unique_fields)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return invalid
    fields = {"run_id", "sha", "passed", "total", "result"}
    if (
        not is_object(data)
        or set(data) not in (fields, fields | {"expected", "actual"})
        or data["run_id"] != run
        or data["sha"] != sha
    ):
        return invalid
    passed, total = data["passed"], data["total"]
    if type(passed) is not int or type(total) is not int or not 0 <= passed <= total or not total:
        return invalid
    facts = f"Пройдено {passed} из {total}"
    if (
        set(data) == fields
        and process.returncode == 0
        and data["result"] == "passed"
        and passed == total
    ):
        return "", facts
    if process.returncode == 1 and data["result"] == "failed" and passed < total:
        if "expected" in data:
            expected, actual = data["expected"], data["actual"]
            if type(expected) is not int or type(actual) is not int or expected == actual:
                return invalid
            return f"{actual} вместо {expected}", facts
        return f"Тесты не прошли. {facts}", facts
    return invalid


def queued_full(project: Project, tree: Path) -> tuple[str, str]:
    """Сохраняем только сводку протокола full, без лога запуска."""
    try:
        result = subprocess.run(
            [*project.gate, "full"], cwd=tree, env=environment(), capture_output=True
        )
    except OSError as exc:
        return f"Не удалось запустить полный гейт (errno {exc.errno})", ""
    lines = result.stdout.decode(errors="replace").splitlines()
    facts = "\n".join(
        line
        for line in lines
        if re.fullmatch(r"[\w.-]{1,80} (?:passed|failed)|[0-9]+/[0-9]+", line)
    )
    reason = f"Полный гейт завершился с кодом {result.returncode}" if result.returncode else ""
    return reason, facts


def main_tip(main: Path) -> str:
    if git(main, "branch", "--show-current") != "main":
        raise ValueError(f"{main}: нужна ветка main")
    if git(main, "diff", "--cached", "--name-only"):
        raise ValueError(f"{main}: индекс не пуст")
    return git(main, "rev-parse", "main")


def synchronize(tree: Path, base: str) -> str:
    if git(tree, "merge-base", base, "HEAD") != base:
        try:
            git(tree, "merge", "--no-edit", base)
        except (ValueError, subprocess.TimeoutExpired):
            conflicts = git(
                tree, "-c", "core.quotePath=false", "diff", "--name-only", "--diff-filter=U"
            )
            if conflicts:
                paths = ", ".join(conflicts.splitlines())
                return (
                    f"Конфликт в {paths}. Ревью пройдено. "
                    "Разрешите конфликт, сделайте коммит и повторите ревью"
                )
            return "Проверьте результат синхронизации и повторите ревью"
    return ""


def merge_result(main: Path, operation: dict[str, str]) -> str:
    base, sha, run = operation["base_sha"], operation["sha"], operation["run"]
    log = git(main, "log", "--first-parent", "--format=%H%x00%P%x00%s", f"{base}..main")
    matches = [
        (head, parents)
        for line in log.splitlines()
        for head, parents, label in [line.split("\0", 2)]
        if label == f"Portable-Board-Run: {run}"
    ]
    if len(matches) != 1 or matches[0][1] != f"{base} {sha}":
        raise ValueError(f"Проверьте метку и родителей слияния {run} в main")
    return matches[0][0]


def stage_result(project: Project, head: str) -> tuple[str, str]:
    """Автономная очередь принимает прежний SHA и структурированный ответ."""
    if not project.stage:
        return "", "unavailable"
    try:
        proc = subprocess.run(
            [*project.stage, head],
            cwd=project.board.parent,
            env=environment(),
            capture_output=True,
            timeout=30,
        )
        if not proc.returncode:
            raw = proc.stdout.decode().strip()
            pattern = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
            if re.fullmatch(pattern, raw):
                return raw, "green"
            data = json.loads(raw, object_pairs_hook=unique_fields)
            if is_object(data):
                sha, result = data.get("sha"), data.get("result")
                if (
                    isinstance(sha, str)
                    and re.fullmatch(pattern, sha)
                    and result in ("green", "red", "pending")
                ):
                    return sha, result
    except (OSError, ValueError, subprocess.TimeoutExpired, RecursionError):
        pass
    return "", "unavailable"
