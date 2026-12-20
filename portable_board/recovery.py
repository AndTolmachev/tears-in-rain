"""Приём плана и восстановление перехода до выдачи следующего задания."""

import fcntl
import json
import re
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import attempts, coordinator, workflow
else:
    import attempts
    import coordinator
    import workflow
from cards import fields
from project import Project, content, git, is_object, locked, publish, replace


@dataclass
class Completion:
    answer: dict[str, Any]
    result: dict[str, str]
    original: str
    target: str
    flow: str
    events: str
    applied: bool = False
    documents: dict[str, str] = field(default_factory=dict[str, str])
    parent: str = ""

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        replace(path, json.dumps(asdict(self), ensure_ascii=False))


def record(project: Project, ticket: str, run: str) -> Path:
    if not project.valid_id(ticket) or not run or Path(run).name != run or run == "..":
        raise ValueError(f"{ticket}: неверная попытка {run}")
    return project.common / "completions" / ticket / f"{run}.json"


def same(left: object, right: object) -> bool:
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def accept(project: Project, ticket: str, run: str, answer: str) -> dict[str, str]:
    with locked(project):
        try:
            path = record(project, ticket, run)
            data = json.loads(answer)
            saved = content(path)
            if saved is not None:
                previous = Completion(**json.loads(saved))
                if not same(previous.answer, data):
                    raise ValueError("другой ответ")
                if previous.applied:
                    return previous.result
            active = coordinator.current_intent(project, ticket)
            if (
                active.assignment["id"] != ticket
                or active.assignment["run_id"] != run
                or active.assignment["step"] != "plan"
            ):
                raise ValueError("нет активного назначения плана")
            return confirm(project, active, answer).result
        except (ValueError, OSError) as exc:
            raise ValueError(f"{run}: {exc}") from exc


def saved_answer(project: Project, ticket: str, run: str) -> str | None:
    saved = content(record(project, ticket, run))
    if saved is not None:
        return json.dumps(json.loads(saved)["answer"])
    return content(project.board.parent / ".runs/results" / f"{run}.txt")


def confirm(project: Project, active: "coordinator.Intent", answer: str) -> Completion:
    """Под замком. Сначала проверить все версии, затем дописать только недостающее."""
    job = active.assignment
    ticket, run = job["id"], job["run_id"]
    path = record(project, ticket, run)
    result_file = project.board.parent / ".runs/results" / f"{run}.txt"
    data = json.loads(answer)
    saved = content(path)
    previous = Completion(**json.loads(saved)) if saved is not None else None
    if previous and not same(previous.answer, data):
        raise ValueError("ответ отличается от принятого")
    report = content(result_file)
    if report is not None and not same(json.loads(report), data):
        raise ValueError("другой сохранённый ответ")
    card = workflow.ticket_path(project, ticket)
    flow = project.board / "flow.jsonl"
    before = content(card)
    current = content(flow)
    issued = active.flow + active.events
    initial = previous.flow if previous else current
    if initial is None or not coordinator.compatible_flow(initial, issued, ticket):
        raise ValueError("журнал изменился")
    if before != active.target and (not previous or before != previous.target):
        raise ValueError("карточка изменилась")
    if current != initial and (
        not previous
        or current is None
        or not coordinator.compatible_flow(current, initial + previous.events, ticket)
    ):
        raise ValueError("журнал изменился")
    if not active.dispatched or active.completed is not None:
        raise ValueError("нет выданного плана")
    last = json.loads(issued.splitlines()[-1])
    if not is_object(last) or any(
        last.get(k) != v
        for k, v in dict(ticket=ticket, run_id=run, step="plan", event="codex").items()
    ):
        raise ValueError("журнал не подтверждает вызов")
    meta, _ = fields(card)
    rel = str(attempts.artifacts(meta)["plan"])
    result = dict(id=ticket, run_id=run, step="plan", status="done")
    if (
        not is_object(data)
        or set(data) != set(result) | {"reason", "sha", "paths", "plan"}
        or any(data[k] != v for k, v in result.items())
        or data["paths"] != [rel]
        or not all(isinstance(data[k], str) and data[k].strip() for k in ("reason", "sha", "plan"))
        or not attempts.planned_tests(data["plan"])
    ):
        raise ValueError("неверный ответ плана")
    result["sha"] = sha = data["sha"]
    approved = workflow.check_approval(project, ticket, meta)
    coordinator.check_source(project, meta, approved)
    tree = attempts.workspace(project, ticket, create=False, approved=approved)
    if str(tree) != job["tree"] or git(tree, "rev-parse", "HEAD") != sha:
        raise ValueError("дерево или SHA плана изменились")
    plan = tree / rel
    if (
        not plan.is_relative_to(tree)
        or content(plan) != data["plan"]
        or git(tree, "log", "-1", "--format=%P") != active.sha
        or git(
            tree,
            "-c",
            "core.quotePath=false",
            "diff",
            "--name-only",
            "--no-renames",
            active.sha,
            sha,
        )
        != rel
        or git(tree, "rev-parse", f"HEAD:{rel}")
        != git(tree, "hash-object", "--no-filters", "--", rel)
        or coordinator.changed(tree)
    ):
        raise ValueError("план расходится с коммитом SHA")
    meta.pop("plan", None)
    meta.update(step="plan")
    brief, prompt = attempts.document(
        project, ticket, meta, run, tree, autonomous=True, reservations=active.reservations
    )
    if (
        job["revision"] != project.revision
        or job["project"] != project.name
        or str(brief) != job["brief"]
        or prompt != active.prompt
        or content(brief) != prompt
        or meta.get("run_id") != run
        or workflow.card_text(card, meta) != active.target
    ):
        raise ValueError("изменились назначение, карточка или бриф")
    status, step = workflow.following(workflow.STORY, meta)
    meta.update(status=status, step=step, plan=rel)
    target = workflow.card_text(card, meta)
    event = dict(ticket=ticket, step="plan", run_id=run, event="done", sha=sha, path=rel)
    if previous:
        try:
            recorded = json.loads(previous.events)
        except (ValueError, TypeError) as exc:
            raise ValueError("журнал содержит неверное событие") from exc
        if (
            previous.original != active.target
            or previous.target != target
            or previous.flow != initial
            or previous.result != result
            or not is_object(recorded)
            or len(previous.events.splitlines()) != 1
            or not previous.events.endswith("\n")
            or not event.items() <= recorded.items()
        ):
            raise ValueError("карточка или журнал расходятся с намерением")
        completion = previous
    else:
        completion = Completion(
            data, result, active.target, target, initial, attempts.line(**event)
        )
    if report is None:
        result_file.parent.mkdir(parents=True, exist_ok=True)
        publish(result_file, answer)
    if not previous:
        completion.save(path)
    if current == initial:
        replace(flow, initial + completion.events)
    if before != target:
        replace(card, target)
    if git(project.board.parent, "status", "--porcelain", "--", str(card)):
        workflow.commit_card(card, meta)
    if not completion.applied:
        completion.applied = True
        completion.save(path)
    return completion


def confirm_code(project: Project, active: "coordinator.Intent", answer: str) -> None:
    """Сначала сохранить снимок, после коммита опубликовать итог без выдачи green."""
    job = active.assignment
    ticket, run = job["id"], job["run_id"]
    path = record(project, ticket, run)
    card = workflow.ticket_path(project, ticket)
    flow = project.board / "flow.jsonl"
    current = coordinator.required_content(flow)
    meta = fields(card)[0]
    tree = Path(job["tree"])
    data = json.loads(answer, object_pairs_hook=workflow.unique_fields)
    files, _ = workflow.accepted(job, meta, answer, active.example)
    result_file = project.board.parent / ".runs/results" / f"{run}.txt"
    report = content(result_file)
    if report is not None and not same(json.loads(report), data):
        raise ValueError("Другой результат кода")
    approved = workflow.check_approval(project, ticket, meta)
    coordinator.check_source(project, meta, approved)
    if attempts.workspace(project, ticket, create=False, approved=approved) != tree:
        raise ValueError("Изменилось дерево кода")
    documents = {name: coordinator.required_content(tree / name) for name in files}
    if not all(text.strip() for text in documents.values()):
        raise ValueError("Пустой файл реализации")
    coordinator.check_reservation(project, active, files)
    saved = content(path)
    if saved is None:
        coordinator.check_assignment(project, active)
        if coordinator.branch_tip(project, ticket) != active.sha or coordinator.changed(
            tree
        ) != set(files):
            raise ValueError("Изменения вне задания")
        done = Completion(
            data, {}, active.target, "", current, "", documents=documents, parent=active.sha
        )
        done.save(path)
    else:
        done = Completion(**json.loads(saved))
    if (
        done.parent != active.sha
        or done.original != active.target
        or not same(done.answer, data)
        or documents != done.documents
        or content(card) not in (active.target, done.target)
        or not coordinator.compatible_flow(done.flow, active.flow + active.events, ticket)
        or content(Path(job["brief"])) != active.prompt
    ):
        raise ValueError("Назначение или результат кода изменились")
    published = bool(done.events) and coordinator.compatible_flow(
        current, done.flow + done.events, ticket
    )
    if not published and not coordinator.compatible_flow(current, done.flow, ticket):
        raise ValueError("Изменился журнал кода")
    coordinator.commit_documents(project, active, tree, documents)
    sha = git(tree, "rev-parse", "HEAD")
    result = dict(id=ticket, step="code", run_id=run, sha=sha, status="done")
    meta.update(step="green", code_sha=sha)
    target = workflow.card_text(card, meta)
    event = dict(ticket=ticket, step="code", run_id=run, event="done", sha=sha)
    if done.events:
        if (
            done.result != result
            or done.target != target
            or len(done.events.splitlines()) != 1
            or not done.events.endswith("\n")
            or not is_object(recorded := json.loads(done.events))
            or not event.items() <= recorded.items()
        ):
            raise ValueError("Итог кода расходится с намерением")
    else:
        done.result = result
        done.target = target
        done.events = attempts.line(**event)
        done.save(path)
    if not published and current != done.flow:
        done.flow = current
        done.save(path)
    if report is None:
        result_file.parent.mkdir(parents=True, exist_ok=True)
        publish(result_file, answer)
    if not published:
        current += done.events
        replace(flow, current)
    if content(card) != target:
        replace(card, target)
    if git(project.board.parent, "status", "--porcelain", "--", str(card)):
        workflow.commit_card(card, meta)
    done.applied = True
    done.save(path)
    active.flow = current
    active.target = target
    active.accepted_sha = sha
    active.completed = documents
    active.save(project)


def restore(root: Path, data: dict[str, Any], serve: "Callable[...,None]") -> None:
    import storage
    from bootstrap import reply

    target = storage.identity(data["url"])
    if (
        data["storage"] != "remote"
        or target["private"] is not True
        or target["branch"] != "main"
        or type(data["repository_id"]) is not int
        or target["id"] != data["repository_id"]
    ):
        raise ValueError
    with tempfile.TemporaryDirectory() as folder:
        repo = Path(folder).resolve()
        sha = storage.extract(repo, target["url"])
        board = repo / "board"
        profile = json.loads((board / "project.json").read_text())
        if (
            profile.get("format", 1) != 1
            or profile["product"] != data["product"]
            or profile["storage"] != "remote"
            or not re.fullmatch("[A-Za-z0-9]+", profile["prefix"])
        ):
            raise ValueError
        project = Project(
            repo / ".git", profile["name"], profile["prefix"], (), (), profile["revision"]
        )
        path = board / "recovery.json"
        facts = (
            json.loads(path.read_text())
            if path.exists()
            else dict(saved_at=None, attempts=[], released=False)
        )
        if path.exists() and (
            facts["version"] != 1 or any(facts[k] != profile[k] for k in ("product", "generation"))
        ):
            raise ValueError
        info = describe(facts, sha)
        key = sha256(
            json.dumps([target["host"], target["id"], profile["product"]]).encode()
        ).hexdigest()
        registry = root / (".view-" + key)
        if registry.is_symlink():
            raise ValueError
        with registry.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if (root / ".git").exists():
                try:
                    local = git(root, "rev-parse", "HEAD")
                    conflict = git(repo, "merge-base", local, sha) != local or bool(
                        git(root, "status", "--porcelain", "-uno")
                    )
                except ValueError:
                    conflict = True
                if conflict:
                    info["reason"] = "Версии управления разошлись. Сверьте изменения"

            if data["action"] == "continue" and not info["reason"]:
                if (
                    data.get("confirm") is not True
                    or data.get("expected_sha") != sha
                    or info["missing"]
                ):
                    info["reason"] = "Сверьте снимок и подтвердите передачу"
                else:
                    try:
                        first = coordinator.takeover(
                            root / (".transfer-" + key), project, data, profile, facts, target, sha
                        )
                    except storage.ERRORS:
                        info["reason"] = "Не удалось подтвердить передачу. Сверьте права и версии"
                    else:
                        reply("resumed", root, "Проверьте первую операцию", first=first)
                        return

            def answer(port: int) -> None:
                reply("view", root, "Откройте доску", link=f"http://127.0.0.1:{port}/", **info)

            lock.seek(0)
            previous = lock.read()
            if previous.isdecimal() and live(int(previous), sha):
                answer(int(previous))
                return

            def ready(link: str) -> None:
                port = int(link.rstrip("/").split(":")[-1])
                lock.truncate(0)
                lock.write(str(port))
                lock.close()
                answer(port)

            serve(project, 0, False, info, ready)


def live(port: int, sha: str) -> bool:
    if not 0 < port < 65536:
        return False
    client = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        client.request("GET", "/api/board")
        snapshot = json.loads(client.getresponse().read())["config"]["recovery"]
        return snapshot["read_only"] is True and snapshot["sha"] == sha
    except (OSError, ValueError, TypeError, KeyError, HTTPException):
        return False
    finally:
        client.close()


def describe(facts: dict[str, Any], sha: str) -> dict[str, Any]:
    kinds = {"worktree": "Рабочее дерево", "draft": "Черновик", "report": "Отчёт"}
    missing: list[str] = []
    pushes: dict[str, str] = {}
    reason = "" if facts["released"] is True else "Не подтверждена остановка ведущего"
    for attempt in facts["attempts"]:
        for item in attempt["materials"]:
            if item["status"] != "removed":
                owner = item["participant"] or attempt["ticket"]
                missing.append(f"{kinds[item['kind']]} · {owner} · {item['id']}")
        for row in attempt["participants"]:
            pushes[row["id"]] = row.get("push", "unknown")
            if "unknown" in (pushes[row["id"]], row.get("merge", "unknown")):
                reason = "Неизвестен исход операции. Сверьте получателя"
    return dict(
        read_only=True,
        sha=sha,
        saved_at=facts["saved_at"],
        missing=missing,
        push=pushes,
        reason=reason,
    )
