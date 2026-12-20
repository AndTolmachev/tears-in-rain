"""Очередь попыток. Внешние команды выполняются за пределами замка."""

import dataclasses
import fcntl
import json
import os
import secrets
import shutil
import subprocess
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from enum import Enum
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from . import (
        attempts,
        checks,
        delivery,
        local_delivery,
        participants,
        recovery,
        requirements,
        workflow,
    )
else:
    import attempts
    import checks
    import delivery
    import local_delivery
    import participants
    import recovery
    import requirements
    import workflow
from cards import fields, is_story, linked_file, worktrees
from project import (
    Project,
    change,
    content,
    git,
    is_object,
    journal,
    load,
    locked,
    publish,
    push_target,
    replace,
    updating,
)


@dataclass
class Intent:
    assignment: dict[str, str]
    original: str
    target: str
    prompt: str = ""
    flow: str = ""
    events: str = ""
    dispatched: bool = False
    sha: str = ""
    base: str = ""
    author: str = ""
    green: str = ""
    example: str = ""
    completed: dict[str, str] | None = None
    reason: str = ""
    plan_result: dict[str, str] | None = None
    live: dict[str, int] | None = None
    preparation_failed: bool = False
    reservations: bool = False
    retry: str = ""
    previous: str = ""
    failures: list[str] = field(default_factory=list[str])
    refusal: str = ""
    retry_ready: bool = False
    accepted_sha: str = ""
    correction: str = ""
    note: dict[str, str] = field(default_factory=dict[str, str])
    review_note: dict[str, str] = field(default_factory=dict[str, str])
    inherited: dict[str, str] = field(default_factory=dict[str, str])

    def feedback(self, project: Project) -> str:
        return attempts.feedback(project, self.review_note) + attempts.feedback(project, self.note)

    def save(self, project: Project) -> None:
        replace(project.common / "queue.json", snapshot(project, self))


def required_content(path: Path) -> str:
    """Снимок обязательного файла без преобразования переводов строк."""
    text = content(path)
    if text is None:
        raise ValueError(f"Отсутствует файл {path}")
    return text


def check_source(project: Project, meta: dict[str, str], approved: tuple[str, bytes]) -> None:
    rel, content = approved
    source = linked_file(project.board.parent, worktrees(project), meta["parent"], rel)
    if source is None or source.read_bytes() != content:
        raise ValueError(f"{rel}: требования изменились после одобрения")


class ApprovalChanged(ValueError):
    def __init__(self, reason: str, parent: str, owner: dict[str, str]) -> None:
        super().__init__(reason)
        self.waiting = dict(
            state="waiting",
            reason=reason,
            id=parent,
            step=workflow.REVIEW,
            run_id=owner.get("run_id", ""),
            document=owner.get("map", owner.get("readme", "")),
        )


def available(
    project: Project, blocked: list[dict[str, str]] | None = None
) -> list[tuple[Path, dict[str, str]]]:
    candidates: list[tuple[Path, dict[str, str]]] = []
    for path in (project.board / "tickets").glob("*.md"):
        meta, _ = fields(workflow.ticket_path(project, path.stem))
        if is_story(meta) and not meta.get("distribution") and meta["status"] == "todo":
            try:
                workflow.check_approval(project, path.stem, meta)
            except (OSError, ValueError) as exc:
                parent = meta.get("parent", "")
                owner: dict[str, str] = {}
                try:
                    owner, _ = fields(workflow.ticket_path(project, parent))
                except (OSError, ValueError):
                    pass  # Сохраняем исходную причину отказа при недоступной карточке.
                reason = f"{path.stem}: требуется новое одобрение. {exc}"
                changed = ApprovalChanged(reason, parent, owner)
                if blocked is None:
                    raise changed from exc
                blocked.append(changed.waiting)
                continue
            candidates.append((path, meta))
    return candidates


@dataclass
class Selection:
    ready: list[tuple[Path, dict[str, str]]] = field(
        default_factory=list[tuple[Path, dict[str, str]]]
    )
    waiting: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    cycles: list[list[str]] = field(default_factory=list[list[str]])


def order(item: tuple[Path, dict[str, str]]) -> tuple[int, int, str]:
    path, meta = item
    return int(meta.get("priority", "0")), int(path.stem.split("-")[1]), path.stem


def dependencies(project: Project, meta: dict[str, str]) -> list[str]:
    ids = [part.strip() for part in meta["depends"].split(",")] if meta.get("depends") else []
    if not all(project.valid_id(i) for i in ids):
        raise ValueError("Неверный номер основы")
    return ids


def confirmed_base(project: Project, ticket: str, tree: Path) -> bool:
    card = workflow.ticket_path(project, ticket)
    if not card.exists():
        return False
    meta, _ = fields(card)
    if meta["status"] != "done":
        return False
    if "set_delivery" in meta or "set_admission" in meta:
        if TYPE_CHECKING:
            from . import set_delivery
        else:
            import set_delivery
        try:
            record = set_delivery.admission(project, ticket, meta)
            raw = meta["set_delivery"]
            state = set_delivery.snapshot(record, raw)
            set_delivery.prepare_stages(state, set_delivery.binding(project, record), raw)
            rows = state["participants"]
            if any(row["status"] not in ("confirmed", "checked") for row in rows):
                return False
            revisions = {row["id"]: row["main_sha"] for row in rows}
            transitions = [
                entry
                for _, entry in journal(project.board / "gates.jsonl")
                if entry["ticket"] == ticket and entry["to"] == "done"
            ]
            return (
                len(transitions) == 1
                and transitions[0]["from"] == "ready-merge"
                and transitions[0].get("run") == record["run"]
                and transitions[0].get("revisions") == revisions
            )
        except set_delivery.ERRORS:
            return False
    last = attempts.latest(project, ticket)
    sha = last.get("main_sha")
    if (
        last.get("step") not in ("merge", "push")
        or last.get("event") != "done"
        or not isinstance(sha, str)
        or len(sha) != 40
    ):
        return False
    root = project.board.parent
    if project.repository_count:
        record = json.loads(fields(card)[0].get("local_merge", "{}"))
        participant, profile = local_delivery.binding(project)
        if (
            record.get("phase") != "done"
            or record.get("main_sha") != sha
            or record.get("participant") != profile["participants"][0]["id"]
            or record.get("product") != profile["product"]
        ):
            return False
        # До создания ветки зависимой работы снимком кода служит main участника.
        snapshot = "main"
        if tree != root:
            snapshot = (
                git(participant, "branch", "--list", "--format=%(objectname)", f"task/{tree.name}")
                or "main"
            )
        return (
            git(participant, "merge-base", sha, "main") == sha
            and git(participant, "merge-base", sha, snapshot) == sha
        )
    return (
        git(root, "merge-base", sha, "main") == sha and git(tree, "merge-base", sha, "HEAD") == sha
    )


def select(project: Project, blocked: list[dict[str, str]] | None = None) -> Selection:
    candidates = sorted(available(project, blocked), key=order)
    graph = {p.stem: dependencies(project, m) for p, m in candidates}
    reachable: dict[str, set[str]] = {}
    for ticket, edges in graph.items():
        seen: set[str] = set()
        pending = edges.copy()
        while pending:
            node = pending.pop()
            if node not in seen:
                seen.add(node)
                pending.extend(graph.get(node, []))
        reachable[ticket] = seen
    result = Selection()
    cyclic: set[str] = set()
    for path, meta in candidates:
        ticket = path.stem
        if ticket in reachable[ticket]:
            if ticket not in cyclic:
                group = sorted(i for i in reachable[ticket] if ticket in reachable.get(i, set()))
                cyclic.update(group)
                result.cycles.append(group)
            result.waiting.append(dict(id=ticket, reason="cycle"))
            continue
        for base in graph[ticket]:
            if not confirmed_base(project, base, project.board.parent):
                result.waiting.append(dict(id=ticket, reason="dependency", blocker=base))
                break
        else:
            result.ready.append((path, meta))
    return result


def next_story_step(
    project: Project, ticket: str, meta: dict[str, str]
) -> tuple[str, bytes] | None:
    # В карте продукта todo может уже называть первый шаг до выдачи попытки.
    if project.repository_count and meta["status"] == "todo" and meta.get("step") == "test-cases":
        meta["step"] = ""
    return workflow.next_step(project, ticket, meta)


def assignment(
    project: Project, card: Path, meta: dict[str, str]
) -> tuple[Intent, tuple[str, bytes]]:
    root = project.board.parent
    ticket = card.stem
    approved = next_story_step(project, ticket, meta)
    if not approved or meta["step"] != "test-cases" or attempts.latest(project, ticket):
        raise ValueError(f"{ticket}: нужна первая попытка")
    check_source(project, meta, approved)
    if ticket in worktrees(project):
        raise ValueError(f"{ticket}: дерево уже существует")
    run = secrets.token_hex(6)
    meta["run_id"] = run
    assignment = dict(
        project=project.name,
        revision=project.revision,
        id=ticket,
        step=meta["step"],
        run_id=run,
        tree=str(root / ".claude/worktrees" / ticket),
        brief=str(root / ".runs/brief" / f"{ticket}-{meta['step']}-{run}.md"),
    )
    return Intent(
        assignment, required_content(card), workflow.card_text(card, meta), reservations=True
    ), approved


def verify(project: Project, intent: Intent) -> tuple[Path, str]:
    job = intent.assignment
    ticket = job["id"]
    card = workflow.ticket_path(project, ticket)
    meta, _ = fields(card)
    approved = next_story_step(project, ticket, meta)
    if not approved:
        raise ValueError("Нет одобренной истории")
    check_source(project, meta, approved)
    meta["run_id"] = job["run_id"]
    if intent.note and not intent.dispatched and job["step"] in ("test-cases", "autotests", "code"):
        meta["waiting"] = ""
    tree = attempts.workspace(project, ticket, create=False, approved=approved)
    path, text = attempts.document(
        project,
        ticket,
        meta,
        job["run_id"],
        tree,
        autonomous=True,
        reservations=intent.reservations,
    )
    if intent.retry:
        meta["waiting"] = intent.retry
    if job["step"] == "code-review":
        text += attempts.review_materials(project, tree, intent.base, intent.sha, intent.green)
    text += intent.retry + intent.feedback(project)
    if (
        str(tree) != job["tree"]
        or str(path) != job["brief"]
        or job["revision"] != project.revision
        or job["project"] != project.name
        or workflow.card_text(card, meta) != intent.target
        or (intent.prompt and text != intent.prompt)
    ):
        raise ValueError(f"{ticket}: назначение изменилось")
    return path, text


def apply(project: Project, intent: Intent) -> None:
    """Сверить все версии до первой правки, включая случай обрыва перед commit."""
    job = intent.assignment
    card = workflow.ticket_path(project, job["id"])
    flow = project.board / "flow.jsonl"
    before = required_content(card)
    current = required_content(flow)
    target = intent.flow + intent.events
    if before not in (intent.original, intent.target) or current not in (intent.flow, target):
        raise ValueError("Карточка или журнал изменились во время выдачи")
    if (
        intent.note
        and not intent.retry
        and checks.revision(project, job["id"]) != (Path(job["tree"]), intent.sha)
    ):
        raise ValueError("Изменилось дерево после выдачи замечания")
    path, text = verify(project, intent)
    if intent.plan_result and branch_tip(project, job["id"]) != intent.plan_result["sha"]:
        raise ValueError(f"{job['run_id']}: изменился SHA плана")
    path.parent.mkdir(parents=True, exist_ok=True)
    publish(path, text)
    if required_content(path) != text:
        raise ValueError(f"{path}: бриф изменён")
    if before != intent.target:
        replace(card, intent.target)
    if git(project.board.parent, "status", "--porcelain", "--", str(card)):
        workflow.commit_card(card, fields(card)[0])
    if current != target:
        replace(flow, target)
    if job["step"] == "green":
        intent.base = git(project.board.parent, "rev-parse", "main")
    intent.dispatched = True
    intent.save(project)


@dataclass
class QueueState:
    active: dict[str, Intent] = field(default_factory=dict[str, Intent])
    held: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    requested: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    merge: dict[str, str] = field(default_factory=dict[str, str])
    pending_push: dict[str, str] = field(default_factory=dict[str, str])
    outcome: dict[str, object] = field(default_factory=dict[str, object])

    distributed: dict[str, participants.Data] = field(default_factory=dict[str, participants.Data])
    paused: bool = False
    transfer: participants.Data = field(default_factory=dict[str, object])

    def encode(self) -> str:
        if len(self.active) == 1 and not (
            any(self.held.values())
            or self.requested
            or self.merge
            or self.pending_push
            or self.outcome
            or self.distributed
            or self.paused
            or self.transfer
        ):
            return json.dumps(asdict(next(iter(self.active.values()))), ensure_ascii=False)
        return json.dumps(asdict(self), ensure_ascii=False)

    def save(self, project: Project) -> None:
        replace(project.common / "queue.json", self.encode())

    def remove(self, ticket: str) -> None:
        self.active.pop(ticket, None)
        self.held.pop(ticket, None)
        self.requested.pop(ticket, None)

    def conflict(self, project: Project, ticket: str, paths: list[str]) -> dict[str, str]:
        # Проверяем том проекта даже для путей, которых пока нет в деревьях.
        alias = project.board / "PROJECT.JSON"
        insensitive = alias.exists() and alias.samefile(project.board / "project.json")

        def key(name: str) -> str:
            return unicodedata.normalize("NFD", name.casefold()) if insensitive else name

        requested = {key(path) for path in paths}
        for other, held in self.held.items():
            common = [path for path in held if key(path) in requested]
            if ticket != other and common:
                return dict(blocker=other, path=min(common))
        return {}


def read_queue(project: Project) -> QueueState:
    text = content(project.common / "queue.json")
    if text is None:
        return QueueState()
    data = json.loads(text)
    if "assignment" in data:
        old = Intent(**data)
        return QueueState({old.assignment["id"]: old})
    return QueueState(active={k: Intent(**v) for k, v in data.pop("active").items()}, **data)


def snapshot(project: Project, intent: Intent) -> str:
    state = read_queue(project)
    state.active[intent.assignment["id"]] = intent
    return state.encode()


def current_intent(project: Project, ticket: str) -> Intent:
    active = reconcile(project).active.get(ticket)
    if not active:
        raise ValueError(f"{ticket}: нет назначения")
    return active


def paths_for(project: Project, value: str, tree: Path) -> list[str]:
    names = json.loads(value)
    if not isinstance(names, list):
        raise ValueError("Нужен массив файлов")
    result: set[str] = set()
    entries = cast(list[object], names)
    for name in entries:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Нужно имя файла")
        rel = Path(name)
        if not rel.parts or rel.is_absolute() or ".." in rel.parts:
            raise ValueError("Недопустимый путь")
        for root in (project.board.parent, tree):
            if (root / rel).resolve() != root / rel:
                raise ValueError("Ссылка в пути")
        result.add(str(rel))
    return sorted(result)


def check_assignment(project: Project, intent: Intent) -> None:
    job = intent.assignment
    run = job["run_id"]
    last = attempts.latest(project, job["id"])
    card = workflow.ticket_path(project, job["id"])
    if required_content(card) != intent.target:
        raise ValueError(f"{run}: карточка изменилась")
    if (
        intent.note or job["step"] in ("code", "green", "code-review", "test-cases-review")
    ) and not compatible_flow(
        required_content(project.board / "flow.jsonl"), intent.flow + intent.events, job["id"]
    ):
        raise ValueError(f"{run}: изменился журнал")
    path, text = verify(project, intent)
    if (
        required_content(path) != text
        or last.get("step") != job["step"]
        or last.get("run_id") != run
        or last.get("event") != ("start" if job["step"] in ("red", "green") else "codex")
    ):
        raise ValueError(f"{run}: попытка изменилась")


def branch_tip(project: Project, ticket: str) -> str:
    return git(project.board.parent, "branch", "--list", "--format=%(objectname)", f"task/{ticket}")


def code_snapshot(project: Project, active: Intent) -> dict[str, str]:
    job = active.assignment
    ticket = job["id"]
    tree = attempts.workspace(project, ticket, create=False, approved=None)
    if tree != Path(job["tree"]) or branch_tip(project, ticket) != active.sha:
        raise ValueError("Изменилось дерево или SHA попытки")
    files = sorted(changed(tree))
    if files:
        meta = fields(workflow.ticket_path(project, ticket))[0]
        workflow.implementation_files(tree, attempts.artifacts(meta)["plan"], files)
        check_reservation(project, active, files)
    return {name: sha256((tree / name).read_bytes()).hexdigest() for name in files}


def unchanged_code(project: Project, active: Intent) -> bool:
    if active.inherited:
        return code_snapshot(project, active) == active.inherited
    job = active.assignment
    return checks.revision(project, job["id"]) == (Path(job["tree"]), active.sha)


def resume_active(project: Project, active: Intent) -> tuple[Intent, bool]:
    job = active.assignment
    if active.correction:
        return start_correction(project, active)
    if active.retry_ready:
        ticket = job["id"]
        card = workflow.ticket_path(project, ticket)
        meta = fields(card)[0]
        if (
            required_content(card) != active.target
            or not compatible_flow(
                required_content(project.board / "flow.jsonl"), active.flow, ticket
            )
            or not unchanged_code(project, active)
        ):
            raise ValueError("Изменились условия повтора")
        return issue(project, active, Path(job["tree"]), card, meta)
    if job["step"] == "code" and active.dispatched and active.completed is None:
        check_assignment(project, active)
        if interrupted(project, active):
            card = workflow.ticket_path(project, job["id"])
            tree = Path(job["tree"])
            meta = fields(card)[0]
            active.inherited = code_snapshot(project, active)
            note = (
                f"Обрыв code {job['run_id']} на {active.sha}. "
                f"Повтор, сохранены файлы: {', '.join(active.inherited)}"
            )
            meta["waiting"] = note
            return issue(project, active, tree, card, meta, retry=note)
        return active, False
    if active.preparation_failed:
        raise ValueError(f"{job['id']}: проверьте дерево после ошибки подготовки")
    if active.reason:
        if required_content(workflow.ticket_path(project, job["id"])) != active.target:
            raise ValueError("Карточка изменилась")
    elif active.completed is not None and job["step"] == "green":
        return start_review(project, active)
    elif active.completed is not None and job["step"] == "code-review":
        return active, False
    elif active.completed is not None:
        return advance(project, active)
    elif active.dispatched:
        if job["step"] == "plan":
            run = job["run_id"]
            try:
                answer = recovery.saved_answer(project, job["id"], run)
                if answer is not None:
                    return resume_plan(project, active, answer)
            except (ValueError, OSError) as exc:
                raise ValueError(f"{run}: {exc}") from exc
        check_assignment(project, active)
    return active, False


def reconcile(project: Project) -> QueueState:
    if load(project.board.parent, queue=True) != project:
        raise ValueError("Профиль проекта изменён")
    state = read_queue(project)
    for ticket, active in list(state.active.items()):
        if confirmed_base(project, ticket, project.board.parent):
            state.remove(ticket)
            state.save(project)
        elif active.prompt and not active.dispatched:
            apply(project, active)
    return state


def prepare_tree(project: Project, intent: Intent, approved: tuple[str, bytes], tip: str) -> None:
    job = intent.assignment
    ticket = job["id"]
    try:
        attempts.workspace(project, ticket, create=True, approved=approved)
    except ValueError:
        # Только явный отказ до публикации. При тайм-ауте исход Git неизвестен.
        with locked(project):
            if current_intent(project, intent.assignment["id"]) == intent:
                if (
                    ticket not in worktrees(project)
                    and not Path(job["tree"]).exists()
                    and branch_tip(project, ticket) == tip
                    and required_content(workflow.ticket_path(project, ticket)) == intent.original
                    and not attempts.latest(project, ticket)
                ):
                    state = read_queue(project)
                    state.remove(ticket)
                    state.save(project)
                else:
                    intent.preparation_failed = True
                    intent.save(project)
        raise
    with locked(project):
        if current_intent(project, intent.assignment["id"]) != intent:
            raise ValueError("Изменился резерв очереди")
        card = workflow.ticket_path(project, job["id"])
        if required_content(card) != intent.original or attempts.latest(project, job["id"]):
            raise ValueError("История изменилась во время подготовки")
        for base in dependencies(project, fields(card)[0]):
            if not confirmed_base(project, base, Path(job["tree"])):
                raise ValueError(f"{ticket}: нет слияния {base} в дереве")
        intent.sha = branch_tip(project, ticket)
        _, intent.prompt = verify(project, intent)
        intent.flow = required_content(project.board / "flow.jsonl")
        intent.events = "".join(
            attempts.event_line(job["id"], job["step"], job["run_id"], e)
            for e in ("start", "codex")
        )
        intent.save(project)
        apply(project, intent)


def changed(tree: Path) -> set[str]:
    return set(
        git(
            tree, "-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", "HEAD"
        ).splitlines()
    ) | set(
        git(
            tree, "-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard"
        ).splitlines()
    )


def finish_step(project: Project, intent: Intent, answer: str) -> None:
    job = intent.assignment
    ticket, step, run = job["id"], job["step"], job["run_id"]
    tree = Path(job["tree"])
    card = workflow.ticket_path(project, ticket)
    meta, _ = fields(card)
    files, example = workflow.accepted(job, meta, answer, intent.example)
    if branch_tip(project, ticket) != intent.sha or changed(tree) != set(files):
        raise ValueError("Изменения вне задания")
    documents = {}
    for name in files:
        text = content(tree / name)
        if not text or not text.strip():
            raise ValueError(f"Пустой файл {name}")
        documents[name] = text
    if example:
        intent.example = example
    result = project.board.parent / ".runs/results" / f"{run}.txt"
    if content(result) not in (None, answer):
        raise ValueError(f"{run}: другой результат")
    status, following = workflow.following(workflow.AUTONOMOUS, meta)
    meta.update(status=status, step=following)
    link = {"test-cases": "tests", "test-cases-review": "tests_review", "plan": "plan"}.get(step)
    if link:
        meta[link] = files[0]
    intent.completed = documents
    intent.target = workflow.card_text(card, meta)
    flow = project.board / "flow.jsonl"
    intent.flow = required_content(flow) + attempts.event_line(ticket, step, run, "done")
    change(
        project,
        {
            result: answer,
            card: intent.target,
            flow: intent.flow,
            project.common / "queue.json": snapshot(project, intent),
        },
        f"{ticket} {step}",
    )


def compatible_flow(current: str, previous: str, ticket: str) -> bool:
    """После публикации соседняя история может дописать только свои события."""
    if not current.startswith(previous):
        return False
    for line in current[len(previous) :].splitlines():
        event = json.loads(line)
        if not is_object(event) or event.get("ticket") in (None, ticket):
            return False
    return True


def advance(project: Project, prev: Intent) -> tuple[Intent, bool]:
    """Завершить фиксацию документов после обрыва, не повторяя исполнителя."""
    job = prev.assignment
    ticket = job["id"]
    card = workflow.ticket_path(project, ticket)
    if required_content(card) != prev.target or not compatible_flow(
        required_content(project.board / "flow.jsonl"), prev.flow, ticket
    ):
        raise ValueError("Карточка или журнал изменены")
    meta, _ = fields(card)
    approved = workflow.next_step(project, ticket, meta)
    if not approved:
        raise ValueError("Нет одобрения")
    check_source(project, meta, approved)
    tree = attempts.workspace(project, ticket, create=False, approved=approved)
    documents = prev.completed or {}
    if str(tree) != job["tree"] or any(
        content(tree / name) != text for name, text in documents.items()
    ):
        raise ValueError("Документы изменены")
    if prev.accepted_sha:
        if branch_tip(project, ticket) != prev.accepted_sha:
            raise ValueError("Изменился SHA принятого кода")
    else:
        commit_documents(project, prev, tree, documents)
    return issue(project, prev, tree, card, meta)


def commit_documents(project: Project, prev: Intent, tree: Path, documents: dict[str, str]) -> None:
    job = prev.assignment
    ticket = job["id"]
    message = f"{ticket} {job['step']} {job['run_id']}"
    if branch_tip(project, ticket) == prev.sha:
        if changed(tree) != set(documents):
            raise ValueError("Изменения вне задания")
        git(tree, "add", "--", *documents)
        git(tree, "commit", "-m", message, "--", *documents)
    if (
        git(tree, "log", "-1", "--format=%P %s") != f"{prev.sha} {message}"
        or set(
            git(
                tree,
                "-c",
                "core.quotePath=false",
                "diff",
                "--name-only",
                "--no-renames",
                prev.sha,
                "HEAD",
            ).splitlines()
        )
        != set(documents)
        or changed(tree)
    ):
        raise ValueError("Изменилась ревизия истории")


def resume_plan(project: Project, active: Intent, answer: str) -> tuple[Intent, bool]:
    done = recovery.confirm(project, active, answer)
    card = workflow.ticket_path(project, active.assignment["id"])
    active.target = done.target
    active.flow = done.flow + done.events
    active.plan_result = done.result
    return issue(project, active, Path(active.assignment["tree"]), card, fields(card)[0])


def issue(
    project: Project, prev: Intent, tree: Path, card: Path, meta: dict[str, str], *, retry: str = ""
) -> tuple[Intent, bool]:
    job = prev.assignment
    ticket = job["id"]
    step = meta["step"]
    if read_queue(project).paused or updating(project):
        return prev, False
    run = secrets.token_hex(6)
    meta["run_id"] = run
    path, prompt = attempts.document(
        project, ticket, meta, run, tree, autonomous=True, reservations=True
    )
    job = job | dict(revision=project.revision, step=step, run_id=run, brief=str(path))
    sha = branch_tip(project, ticket)
    if step in ("red", "green", "code-review") and checks.revision(project, ticket) != (tree, sha):
        raise ValueError("Изменилось дерево проверки")
    if step in ("green", "code-review"):
        actions = ("start",) if step == "green" else ("start", "codex")
        events = "".join(
            attempts.line(ticket=ticket, step=step, run_id=run, event=e, sha=sha) for e in actions
        )
        if step == "code-review":
            prompt += attempts.review_materials(
                project, tree, prev.base, sha, prev.assignment["run_id"]
            )
    elif step == "red":
        events = attempts.line(
            ticket=ticket,
            step=step,
            run_id=run,
            event="start",
            sha=sha,
            report=str(attempts.artifacts(meta)["red"]),
        )
    else:
        events = "".join(attempts.event_line(ticket, step, run, e) for e in ("start", "codex"))
    if retry:
        events = (
            attempts.line(
                ticket=ticket,
                step=step,
                run_id=prev.assignment["run_id"],
                event="interrupted",
                sha=sha,
                why=retry,
            )
            + events
        )
    elif prev.retry_ready and prev.inherited:
        retry = prev.retry
        meta["waiting"] = retry
    note = prev.note if step != "plan" else {}
    intent = Intent(
        job,
        prev.target,
        workflow.card_text(card, meta),
        prompt,
        required_content(project.board / "flow.jsonl"),
        events,
        sha=sha,
        retry=retry,
        note=note,
        review_note=prev.review_note if note else {},
        inherited=prev.inherited if retry else {},
        previous=prev.assignment["run_id"] if retry or prev.retry_ready else "",
        failures=prev.failures if prev.retry_ready else [],
        refusal=prev.refusal if prev.retry_ready else "",
        example=prev.example,
        base=prev.base,
        author=prev.assignment["run_id"] if step == "green" else prev.author,
        green=prev.assignment["run_id"] if step == "code-review" else "",
        reservations=True,
        plan_result=prev.plan_result if step == "autotests" else None,
    )
    intent.prompt += retry + intent.feedback(project)
    intent.save(project)
    apply(project, intent)
    return intent, True


def finish_red(project: Project, intent: Intent, reason: str, facts: str) -> None:
    job = intent.assignment
    ticket, run = job["id"], job["run_id"]
    tree = Path(job["tree"])
    if current_intent(project, intent.assignment["id"]) != intent or checks.revision(
        project, ticket
    ) != (tree, intent.sha):
        raise ValueError("Изменилось назначение проверки")
    check_assignment(project, intent)
    card = workflow.ticket_path(project, ticket)
    meta, _ = fields(card)
    rel = str(attempts.artifacts(meta)["red"])
    report = tree / rel
    outcome = reason or "Ожидаемое падение"
    following = "red" if reason else "code"
    text = f"## red {run} · {intent.sha}\n\n{facts}\n\n{outcome}. Следующий шаг — {following}.\n"
    text += content(report) or ""
    meta.update(run=rel, waiting=reason, step=following)
    intent.target = workflow.card_text(card, meta)
    intent.reason = reason
    intent.completed = {rel: text}
    flow = project.board / "flow.jsonl"
    intent.flow = required_content(flow) + attempts.line(
        ticket=ticket,
        step="red",
        run_id=run,
        event="stop" if reason else "done",
        sha=intent.sha,
        report=rel,
        why=reason,
    )
    change(
        project,
        {
            report: text,
            card: intent.target,
            flow: intent.flow,
            project.common / "queue.json": snapshot(project, intent),
        },
        f"{ticket} red",
    )


def live_path(project: Project, intent: Intent) -> Path:
    job = intent.assignment
    return project.common / "live" / job["id"] / job["run_id"]


def answer_path(project: Project, intent: Intent) -> Path:
    return live_path(project, intent).with_suffix(".answer")


def refusal_stamp(answer: str) -> str:
    return "validated:" + sha256(answer.strip().encode()).hexdigest()


def receive_code(
    project: Project, active: Intent, answer: str, *, recovering: bool = False
) -> None:
    data = json.loads(answer, object_pairs_hook=workflow.unique_fields)
    if not is_object(data) or data.get("result") != "failed":
        recovery.confirm_code(project, active, answer)
        return
    # Только запустивший процесс знает окружение исполнителя.
    if recovering and content(live_path(project, active)) != refusal_stamp(answer):
        return
    job = active.assignment
    ticket, run = job["id"], job["run_id"]
    reason = data.get("reason")
    if (
        not isinstance(reason, str)
        or not reason.strip()
        or len(reason) > 160
        or not reason.isprintable()
        or data
        != dict(id=ticket, step="code", run_id=run, result="failed", files=[], reason=reason)
        or not unchanged_code(project, active)
        or recovery.saved_answer(project, ticket, run) is not None
    ):
        raise ValueError("Неверный отказ исполнителя")
    check_assignment(project, active)
    if active.refusal != reason:
        active.failures = []
    active.refusal = reason
    active.failures.append(run)
    active.retry_ready = True
    record_refusal(project, active, "failed")


def record_refusal(project: Project, active: Intent, event: str) -> None:
    job = active.assignment
    ticket = job["id"]
    flow = project.board / "flow.jsonl"
    card = workflow.ticket_path(project, ticket)
    meta = fields(card)[0]
    meta["waiting"] = f"{active.refusal} ({', '.join(active.failures)})" if active.failures else ""
    active.target = workflow.card_text(card, meta)
    active.flow = required_content(flow) + attempts.line(
        ticket=ticket,
        step="code",
        run_id=job["run_id"],
        event=event,
        sha=active.sha,
        why=active.refusal,
    )
    change(
        project,
        {
            flow: active.flow,
            card: active.target,
            project.common / "queue.json": snapshot(project, active),
        },
        f"{ticket} {event}",
    )


def resume_story(project: Project, state: QueueState, ticket: str) -> None:
    active = state.active.get(ticket)
    if (
        not active
        or len(active.failures) != 2
        or not active.retry_ready
        or required_content(workflow.ticket_path(project, ticket)) != active.target
        or not compatible_flow(required_content(project.board / "flow.jsonl"), active.flow, ticket)
    ):
        raise ValueError("Нет остановленной истории")
    active.failures = []
    active.refusal = ""
    record_refusal(project, active, "resume")


def recover_code(project: Project, active: Intent) -> None:
    job = active.assignment
    if (
        job["step"] != "code"
        or active.completed is not None
        or active.retry_ready
        or not active.dispatched
        or running(project, active)
    ):
        return
    answer = content(answer_path(project, active))
    if answer is None:
        answer = recovery.saved_answer(project, job["id"], job["run_id"])
    if answer is not None:
        receive_code(project, active, answer, recovering=True)


def interrupted(project: Project, intent: Intent) -> bool:
    job = intent.assignment
    path = live_path(project, intent)
    if not intent.live or path.resolve() != path or not path.is_file():
        return False
    with path.open() as handle:
        stat = os.fstat(handle.fileno())
        if intent.live != dict(dev=stat.st_dev, ino=stat.st_ino):
            return False
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        results = project.board.parent / ".runs/results"
        return (
            handle.read() == "started"
            and not answer_path(project, intent).exists()
            and not (results / job["run_id"]).exists()
            and recovery.saved_answer(project, job["id"], job["run_id"]) is None
        )


def check_reservation(project: Project, intent: Intent, files: list[str]) -> None:
    job = intent.assignment
    ticket = job["id"]
    state = read_queue(project)
    if state.conflict(project, ticket, files) or (
        ticket in state.held and not set(files) <= set(state.held[ticket])
    ):
        raise ValueError("Файл вне резерва")


def running(project: Project, intent: Intent) -> bool:
    if not intent.live:
        return False
    try:
        with live_path(project, intent).open() as handle:
            stat = os.fstat(handle.fileno())
            if intent.live != dict(dev=stat.st_dev, ino=stat.st_ino):
                return False
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
    except OSError:
        pass
    return False


def execute(project: Project, intent: Intent) -> str:
    path = live_path(project, intent)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        stat = os.fstat(handle.fileno())
        with locked(project):
            if current_intent(project, intent.assignment["id"]) != intent:
                raise ValueError("Резерв изменился")
            intent.live = dict(dev=stat.st_dev, ino=stat.st_ino)
            intent.save(project)
        answer = workflow.execute_codex(
            Path(intent.assignment["tree"]),
            intent.prompt,
            diagnostics=False,
            live=handle,
            durable=answer_path(project, intent) if intent.assignment["step"] == "code" else None,
        )
        if intent.assignment["step"] == "code":
            data = json.loads(answer, object_pairs_hook=workflow.unique_fields)
            if is_object(data) and data.get("result") == "failed":
                reason = data.get("reason")
                if not isinstance(reason, str) or any(
                    value in reason for value in os.environ.values() if len(value) >= 5
                ):
                    replace(answer_path(project, intent), '{"result":"failed"}')
                    raise ValueError("Неверный отказ исполнителя")
                handle.seek(0)
                handle.write(refusal_stamp(answer))
        return answer


def update_paths(project: Project, state: QueueState, request: list[str] | None) -> dict[str, str]:
    reply: dict[str, str] = {}
    if request:
        ticket, run, value = request
        intent = state.active.get(ticket)
        if (
            not intent
            or intent.assignment["run_id"] != run
            or not intent.dispatched
            or intent.retry_ready
            or intent.assignment["step"] in ("green", "code-review")
            or intent.completed is not None
        ):
            raise ValueError(f"{ticket}: нет действующей попытки")
        check_assignment(project, intent)
        paths = paths_for(project, value, Path(intent.assignment["tree"]))
        conflict = state.conflict(project, ticket, paths)
        reply = dict(id=ticket, run_id=run, state="waiting" if conflict else "reserved", **conflict)
        if conflict:
            state.requested[ticket] = paths
        else:
            state.held[ticket] = paths
            state.requested.pop(ticket, None)
    for ticket, paths in list(state.requested.items()):
        if not state.conflict(project, ticket, paths):
            state.held[ticket] = paths
            del state.requested[ticket]
    return reply


def merge_candidates(project: Project) -> list[tuple[Path, dict[str, str]]]:
    candidates: list[tuple[Path, dict[str, str]]] = []
    for path in (project.board / "tickets").glob("*.md"):
        meta, _ = fields(workflow.ticket_path(project, path.stem))
        if is_story(meta) and not meta.get("distribution") and meta["status"] == "ready-merge":
            approved = workflow.check_approval(project, path.stem, meta)
            check_source(project, meta, approved)
            candidates.append((path, meta))
    return sorted(candidates, key=order)


def stop_merge(project: Project, state: QueueState, card: Path, sha: str, reason: str) -> bool:
    meta, _ = fields(card)
    meta.pop("approved_sha", None)
    meta["waiting"] = reason
    state.outcome = dict(
        id=card.stem,
        step="prepare",
        run_id=state.merge.get("run", meta.get("run_id", "")),
        sha=sha,
        state="waiting",
        reason=reason,
    )
    state.merge.clear()
    change(
        project,
        {card: workflow.card_text(card, meta), project.common / "queue.json": state.encode()},
        None,
    )
    return False


def prepare_merge(project: Project, *, following: bool = False) -> bool:
    """Один владелец от синхронизации до записи результата."""
    root = project.board.parent
    flow = project.board / "flow.jsonl"
    with locked(project):
        state = reconcile(project)
        if (
            state.paused
            or updating(project)
            or state.merge
            or stages(project).blocked
            or not (ready := merge_candidates(project))
        ):
            return False
        card, meta = ready[0]
        ticket = card.stem
        original = required_content(card)
        tip, reason = workflow.admission(project, ticket, meta)
        if reason:
            if (
                not meta.get("approved_sha")
                and meta.get("waiting") == reason
                and state.outcome.get("id") == ticket
                and state.outcome.get("sha") == tip
                and state.outcome.get("reason") == reason
            ):
                return False
            return stop_merge(project, state, card, tip, reason)
        if following and not merge_ready(project, tip):
            return False
        tree, _ = checks.revision(project, ticket)
        base = checks.main_tip(root)
        operation = dict(
            ticket=ticket, run=secrets.token_hex(12), base_sha=base, sha=tip, phase="prepare"
        )
        required = bool(project.stage) or (project.common / "push.json").exists()
        operation.update(
            push="required" if required else "local", stage="required" if project.stage else "local"
        )
        if required:
            operation["destination"] = sha256(push_target(project.common).encode()).hexdigest()
        state.merge = operation
        state.save(project)
    conflict = checks.synchronize(tree, base)
    with locked(project):
        state = reconcile(project)
        if state.merge != operation or required_content(card) != original:
            raise ValueError("Изменился владелец слияния")
        sha, reason = workflow.admission(project, ticket, meta)
        if conflict or reason or sha != tip or git(tree, "merge-base", base, sha) != base:
            return stop_merge(project, state, card, sha, conflict or reason or "Нужно новое ревью")
        if checks.main_tip(root) != base:
            state.merge.clear()
            state.save(project)
            return True
        run = operation["run"]
        rel = f".runs/results/{run}/run.md"
        attempt = dict(
            ticket=ticket,
            run=run,
            sha=sha,
            base_sha=base,
            mode="full",
            step="gate",
            review=meta.get("review", ""),
            report=rel,
        )
        started = required_content(flow) + attempts.line(**attempt, event="start")
        operation["phase"] = "gate"
        state.merge = operation
        change(
            project,
            {
                flow: started,
                project.common / "queue.json": state.encode(),
            },
            None,
        )
    reason, facts = checks.queued_full(project, tree)
    with locked(project):
        state = reconcile(project)
        if state.merge != operation or required_content(card) != original:
            raise ValueError("Изменилось назначение слияния, нужно ревью")
        if not compatible_flow(required_content(flow), started, ticket):
            raise ValueError(f"{run}: журнал изменился во время полного гейта")
        report = root / rel
        text = f"## full {run} · {sha} · база {base}\n\n{facts}\n\n{reason or 'Успех'}\n"
        if content(report) is not None:
            raise ValueError(f"{report}: другой отчёт")
        log = required_content(flow) + attempts.line(
            **attempt,
            event="stop" if reason else "done",
            why=reason,
            digest=sha256(text.encode()).hexdigest(),
        )
        writes = {report: text, flow: log}
        if reason:
            meta.pop("approved_sha", None)
            meta.update(status="build", step="code", waiting=reason, run=rel)
            state.merge.clear()
            state.active.pop(ticket, None)
            if meta.get("plan") and facts:
                meta["full_failure"] = run
                job = dict(
                    id=ticket,
                    step="gate",
                    run_id=run,
                    tree=str(tree),
                    project=project.name,
                    revision=project.revision,
                )
                state.active[ticket] = Intent(
                    job,
                    original,
                    workflow.card_text(card, meta),
                    sha=sha,
                    flow=log,
                    retry_ready=True,
                )
                state.held.setdefault(ticket, paths_for(project, meta.get("paths", "[]"), tree))
            state.outcome = dict(
                id=ticket,
                state="waiting",
                step="gate",
                run_id=run,
                sha=sha,
                reason=reason,
                report=rel,
            )
            transitions = project.board / "gates.jsonl"
            writes.update(
                {
                    card: workflow.card_text(card, meta),
                    transitions: required_content(transitions)
                    + attempts.line(ticket=ticket, run=run, to="build", **{"from": "ready-merge"}),
                    project.common / "queue.json": state.encode(),
                }
            )
        change(project, writes, None)
        if reason:
            return False
        current, reason = workflow.admission(project, ticket, meta)
        if reason or current != sha:
            return stop_merge(project, state, card, current, reason or "Нужно новое ревью")
        if checks.main_tip(root) != base:
            state.merge.clear()
            state.save(project)
            return True
        check_source(project, meta, workflow.check_approval(project, ticket, meta))
        last = attempts.latest(project, ticket)
        if (
            checks.revision(project, ticket) != (tree, sha)
            or last.get("event") != "done"
            or any(last.get(k) != v for k, v in attempt.items())
            or content(report) != text
        ):
            return stop_merge(project, state, card, current, "Повторите ревью и полный гейт")
        merge = dict(
            ticket=ticket,
            step="merge",
            source=meta["status"],
            gate_run=run,
            review=meta["review"],
            base_sha=base,
            sha=sha,
            run=secrets.token_hex(12),
            push=operation["push"],
            stage=operation["stage"],
            destination=operation.get("destination", ""),
            card_digest=sha256(original.encode()).hexdigest(),
            report=rel,
        )
        state.merge = merge
        change(
            project,
            {
                flow: log + attempts.line(**merge, event="start"),
                project.common / "queue.json": state.encode(),
            },
            None,
        )
    try:
        git(root, "merge", "--no-ff", "-m", f"Portable-Board-Run: {merge['run']}", sha)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        pass  # Исход определяем по Git даже при потере ответа.
    return confirm_merge(project, merge)


def confirm_merge(project: Project, operation: dict[str, str]) -> bool:
    ticket, run = operation["ticket"], operation["run"]
    try:
        head = checks.merge_result(project.board.parent, operation)
    except ValueError as exc:
        with locked(project):
            state = reconcile(project)
            if state.merge == operation:
                state.outcome = dict(
                    id=ticket,
                    state="waiting",
                    step="merge",
                    sha=operation["sha"],
                    run_id=run,
                    reason=str(exc),
                )
                state.save(project)
        return False
    with locked(project):
        state = reconcile(project)
        if state.merge != operation:
            raise ValueError("Изменился владелец слияния")
        start = attempts.latest(project, ticket)
        if start.get("event") != "start" or any(
            start.get(k) != v for k, v in operation.items() if k != "push"
        ):
            raise ValueError(f"{run}: изменилось намерение слияния")
        card = checks.story(project, ticket)
        if sha256(required_content(card).encode()).hexdigest() != operation["card_digest"]:
            raise ValueError(f"{card}: карточка изменена во время слияния")
        if start.get("push") not in ("required", "local"):
            raise ValueError(f"{run}: неизвестный профиль отправки")
        required = "required" in (start.get("push"), operation["push"])
        reason = f"Ожидается подтверждение отправки {head}" if required else ""
        state.outcome = dict(
            id=ticket,
            step="merge",
            run_id=run,
            state="waiting" if required else "done",
            sha=operation["sha"],
            main_sha=head,
            review=operation["review"],
            report=operation["report"],
            reason=reason,
        )
        state.merge.clear()
        if required:
            state.active.pop(ticket, None)
        else:
            state.remove(ticket)
        writes = workflow.merged_cards(project, ticket, head, reason)
        if required:
            state.pending_push = dict(
                ticket=ticket,
                sha=operation["sha"],
                main_sha=head,
                merge_run=run,
                destination=operation.get("destination", ""),
                stage=operation.get("stage", "local"),
                phase="ready",
                card_digest=sha256(writes[card].encode()).hexdigest(),
            )
        flow = project.board / "flow.jsonl"
        transitions = project.board / "gates.jsonl"
        writes[flow] = required_content(flow) + attempts.line(
            **(operation | dict(push="required" if required else "local")),
            event="done",
            main_sha=head,
        )
        writes[transitions] = required_content(transitions) + attempts.line(
            ticket=ticket,
            run=run,
            to="merge" if required else "done",
            **{"from": operation["source"]},
        )
        writes[project.common / "queue.json"] = state.encode()
        change(project, writes, None)
    return not required or resume_push(project)


def resume_local(project: Project, root: Path, ticket: str) -> str:
    with (project.common / "portable-merge.lock").open("a") as lane:
        fcntl.flock(lane, fcntl.LOCK_EX)
        with locked(project):
            state = read_queue(project)
            if updating(project) or state.paused or state.pending_push or state.merge:
                return "waiting"
            card = checks.story(project, ticket)
            meta, _ = fields(card)
            if meta["status"] == "done":
                return "done"
            if meta["status"] != "ready-merge" or not meta.get("local_admission"):
                raise ValueError("Нет допуска локального слияния")
            approved = workflow.check_approval(project, ticket, meta)
            check_source(project, meta, approved)
            record = local_delivery.admission(project, root, ticket, meta, approved[1])
            operation = json.loads(meta.get("local_merge", "{}"))
            phase = operation.get("phase")
            if operation and (
                phase not in ("intent", "confirmed")
                or operation
                != record
                | {"phase": phase}
                | ({"main_sha": operation.get("main_sha")} if phase == "confirmed" else {})
            ):
                raise ValueError("Изменился снимок локального слияния")
            base = record["base_sha"]
            head = git(root, "rev-parse", "main")
            moved = not operation and head != base
            if not operation and head == base:
                bound, _ = local_delivery.binding(project, write=True)
                if bound != root:
                    raise ValueError("Изменился путь участника")
                if git(root, "status", "--porcelain"):
                    raise ValueError("Основная копия участника содержит изменения")
                operation = record | dict(phase="intent")
                meta["local_merge"] = json.dumps(operation)
                change(
                    project,
                    {card: workflow.card_text(card, meta)},
                    f"{ticket}: намерение локального слияния",
                )
                if not local_delivery.merge(root, record):
                    head = git(root, "rev-parse", "main")
                    moved = True
            if moved:
                outcome = local_delivery.divergence(root, head, record["sha"])
                reason = (
                    "Конфликт с main. Исправьте изменения"
                    if outcome == "conflict"
                    else "Изменилась main. Синхронизируйте ветку и повторите полный гейт"
                )
                meta.pop("local_admission")
                meta.pop("local_merge", None)
                meta.pop("approved_sha")
                meta.update(
                    waiting=reason,
                    status="build",
                    step="code" if outcome == "conflict" else "green",
                )
                state.outcome = dict(ticket=ticket, state=outcome, base_sha=head, reason=reason)
                if outcome == "recheck":
                    state.outcome["mode"] = "full"
                change(
                    project,
                    {
                        card: workflow.card_text(card, meta),
                        project.common / "queue.json": state.encode(),
                    },
                    f"{ticket}: {reason}",
                )
                return outcome
            try:
                merged = checks.merge_result(root, record)
                if (
                    git(root, "rev-parse", f"{merged}^{{tree}}") != record["tree"]
                    or phase == "confirmed"
                    and merged != operation.get("main_sha")
                    or git(root, "status", "--porcelain")
                ):
                    raise ValueError("Проверьте дерево и ревизию локального слияния")
            except ValueError:
                meta["waiting"] = "Проверьте локальное слияние и чистоту main"
                change(
                    project, {card: workflow.card_text(card, meta)}, f"{ticket}: нужна сверка main"
                )
                return "waiting"
            if phase != "confirmed":
                operation.update(phase="confirmed", main_sha=merged)
                meta["local_merge"] = json.dumps(operation)
                change(
                    project,
                    {card: workflow.card_text(card, meta)},
                    f"{ticket}: подтверждено слияние {merged}",
                )
            writes = workflow.merged_cards(project, ticket, merged, "")
            writes[card] = (
                writes[card]
                .replace("local_admission: " + meta["local_admission"] + "\n", "", 1)
                .replace(
                    "local_merge: " + meta["local_merge"],
                    "local_merge: " + json.dumps(operation | dict(phase="done")),
                    1,
                )
            )
            state.remove(ticket)
            state.outcome = dict(id=ticket, state="done", main_sha=merged)
            writes[project.common / "queue.json"] = state.encode()
            flow = project.board / "flow.jsonl"
            gates = project.board / "gates.jsonl"
            writes[flow] = required_content(flow) + attempts.line(
                ticket=ticket,
                step="merge",
                event="done",
                run_id=record["run"],
                main_sha=merged,
                push="local",
            )
            writes[gates] = required_content(gates) + attempts.line(
                ticket=ticket, run=record["run"], to="done", **{"from": "ready-merge"}
            )
            change(project, writes, f"{ticket}: завершено локальное слияние")
            return "done"


def resume_participant(project: Project) -> None:
    with locked(project):
        if read_queue(project).paused or updating(project):
            return
        candidates = merge_candidates(project)
    for card, meta in sorted(candidates, key=lambda pair: "set_delivery" not in pair[1]):
        ticket = card.stem
        if "set_delivery" in meta or "set_admission" in meta:
            if TYPE_CHECKING:
                from . import set_delivery
            else:
                import set_delivery
            if set_delivery.resume(project, ticket) != "done":
                break
            continue
        if not (meta.get("local_admission") or meta.get("local_merge")):
            continue
        root, _ = local_delivery.binding(project)
        if resume_local(project, root, ticket) != "done":
            break


def merge_ready(project: Project, sha: str) -> bool:
    # Синхронизация с отставшей веткой меняет проверенный SHA и снимает одобрение.
    root = project.board.parent
    base = checks.main_tip(root)
    return bool(sha) and git(root, "merge-base", base, sha) == base


def resume_merges(project: Project, *, following: bool = False) -> None:
    """Замок места живёт до конца внешнего вызова, замок проекта — только на записи."""
    with (project.common / "portable-merge.lock").open("a") as lane:
        try:
            fcntl.flock(lane, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            with locked(project):
                current = read_queue(project)
                if not current.pending_push and current.merge.get("step") != "merge":
                    return
            # Параллельное восстановление читает уже опубликованный итог.
            fcntl.flock(lane, fcntl.LOCK_EX)
            if current.pending_push:
                return  # Этот вход уже дождался исхода попытки, даже при отказе.
        with locked(project):
            state = reconcile(project)
            operation = state.merge
            if operation and operation.get("step") != "merge":
                ticket = operation["ticket"]
                card = checks.story(project, ticket)
                if operation.get("phase") not in ("prepare", "gate"):
                    raise ValueError(f"{ticket}: неизвестная операция, проверьте журнал")
                stop_merge(
                    project,
                    state,
                    card,
                    operation["sha"],
                    "Проверка прервана. Сверьте дерево и повторите ревью и полный гейт",
                )
                return
        if state.pending_push and not resume_push(project):
            return
        if operation and not confirm_merge(project, operation):
            return
        while prepare_merge(project, following=following):
            pass


def resume_legacy(project: Project, state: QueueState) -> None:
    """У старой доски есть журнал и рабочее дерево, но нет Intent."""
    for path in sorted((project.board / "tickets").glob("*.md")):
        meta, _ = fields(workflow.ticket_path(project, path.stem))
        if path.stem in state.active or not is_story(meta) or meta["status"] != "build":
            continue
        last = attempts.latest(project, path.stem)
        if last.get("event") == "done" and last["step"] != meta["step"]:
            approved = workflow.next_step(project, path.stem, meta)
            attempts.start(project, path.stem, meta, approved)


class Next(Enum):
    AGAIN = "again"
    POLL = "poll"


def story_queue(
    project: Project,
    request: list[str] | None,
    *,
    polled: bool = False,
    owner_wait: bool = False,
    check_merges: bool = True,
    following: bool = False,
) -> Next | None:
    if check_merges and not request and not polled:
        if project.repository_count:
            resume_participant(project)
        else:
            resume_merges(project, following=following)
    pending: list[tuple[Intent, tuple[str, bytes], str]] = []
    with locked(project):
        state = reconcile(project)
        if updating(project) or paused(state):
            return
        if not polled and (
            state.pending_push or state.merge and state.outcome.get("run_id") == state.merge["run"]
        ):
            print(json.dumps(state.outcome, ensure_ascii=False))
            return
        record = project.common / "update.json"
        if record.exists():
            update = json.loads(record.read_text())
            if update["phase"] == "confirmed" and not update.get("resumed"):
                resume_legacy(project, state)
                replace(record, json.dumps(update | dict(resumed=True)))
        reply = update_paths(project, state, request)
        if state != read_queue(project):
            state.save(project)
        jobs = [
            resume_active(project, i)
            for ticket, i in state.active.items()
            if len(i.failures) < 2
            and fields(workflow.ticket_path(project, ticket))[0]["status"] != "ready-merge"
        ]
        state = read_queue(project)
        approvals: list[dict[str, str]] = []
        selection = select(project, approvals if following else None)
        if project.repository_count and not request and not polled and check_merges:
            for card, meta in merge_candidates(project):
                if meta.get("set_delivery") and meta.get("waiting"):
                    selection.waiting.append(dict(id=card.stem, reason=meta["waiting"]))
        for notice in approvals:
            print(json.dumps(notice, ensure_ascii=False), flush=True)
        for ticket, active in state.active.items():
            if len(active.failures) >= 2:
                selection.waiting.append(
                    dict(
                        id=ticket,
                        step="code",
                        reason=active.refusal,
                        attempts=", ".join(active.failures),
                    )
                )
        if state.merge:
            for path, _ in merge_candidates(project):
                selection.waiting.append(
                    dict(id=path.stem, reason="merge", blocker=state.merge["ticket"])
                )
        for card, meta in selection.ready:
            ticket = card.stem
            if ticket in state.active:
                continue
            paths = paths_for(
                project,
                meta.get("paths", "[]"),
                project.board.parent / ".claude/worktrees" / ticket,
            )
            conflict = state.conflict(project, ticket, paths)
            if conflict:
                selection.waiting.append(dict(id=ticket, reason="path", **conflict))
            elif len(state.active) >= 2:
                selection.waiting.append(dict(id=ticket, reason="slot"))
            else:
                intent, approved = assignment(project, card, meta)
                state.active[ticket] = intent
                state.held[ticket] = paths
                pending.append((intent, approved, branch_tip(project, ticket)))
        if pending:
            state.save(project)
    failures: list[Exception] = []
    for intent, approved, tip in pending:
        try:
            prepare_tree(project, intent, approved, tip)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            failures.append(exc)
        else:
            jobs.append((intent, True))
    if failures and not jobs:
        raise failures[0]
    if (polled or owner_wait or approvals) and not jobs:
        return
    replies = [response(project, i, owner) for i, owner in jobs]
    summary = dict(
        assignments=replies, available=0, waiting=selection.waiting, cycles=selection.cycles
    )
    if not request and not replies and not selection.waiting and state.outcome:
        print(json.dumps(state.outcome, ensure_ascii=False))
        return
    print(
        json.dumps(
            (summary | reply)
            if request
            else replies[0]
            if len(replies) == 1 and not selection.waiting
            else summary,
            ensure_ascii=False,
        ),
        flush=True,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(drive, project, i) for i, owner in jobs if owner]
        for future in futures:
            future.result()
    if failures:
        raise failures[0]
    if following and futures:
        with locked(project):
            current = read_queue(project)
            if current.paused or any(
                i.retry_ready
                or (
                    i.completed is not None
                    and not i.reason
                    and i.assignment["step"] == "code-review"
                    and (project.repository_count or merge_ready(project, i.sha))
                )
                for i in current.active.values()
            ):
                return Next.AGAIN
    return None


def response(project: Project, intent: Intent, owner: bool) -> dict[str, object]:
    job = intent.assignment | dict(reason="Попытка уже запущена, ожидается результат")
    if not owner and job["step"] == "plan" and not running(project, intent):
        job["question"] = f"Завершилась ли попытка {job['run_id']}?"
    if intent.reason:
        job = job | dict(reason=intent.reason, report=next(iter(intent.completed or {})))
    reply: dict[str, object] = dict(job, state="started" if owner else "waiting")
    if job["step"] in ("green", "code-review"):
        reply["sha"] = intent.sha
    if job["step"] == "code-review" and intent.completed and not intent.reason:
        with locked(project):
            card = workflow.ticket_path(project, job["id"])
            if required_content(card) != intent.target:
                raise ValueError("Карточка изменилась")
            meta, _ = fields(card)
            sha, reason = workflow.admission(project, job["id"], meta)
            reply.update(
                sha=sha,
                reason=reason,
                state="waiting" if reason else "approved",
                report=meta["review"],
            )
    if intent.plan_result:
        reply["completed"] = intent.plan_result
    return reply


def drive(project: Project, intent: Intent) -> None:
    owner = True
    first = True
    while True:
        job = intent.assignment
        if not first:
            print(json.dumps(response(project, intent, owner), ensure_ascii=False), flush=True)
        first = False
        if not owner:
            return
        run = job["run_id"]
        if job["step"] == "green":
            outcome = checks.fast(project, Path(job["tree"]), run, intent.sha)
            with locked(project):
                reason, facts = outcome
                finish_check(project, intent, reason, facts, "code" if reason and facts else "")
                if intent.correction:
                    intent, owner = start_correction(project, intent)
                elif intent.reason:
                    owner = False
                else:
                    intent, owner = start_review(project, intent)
            continue
        if job["step"] == "red":
            outcome = checks.red(project, Path(job["tree"]), run, intent.sha, intent.example)
            with locked(project):
                finish_red(project, intent, *outcome)
                if intent.reason:
                    owner = False
                else:
                    intent, owner = advance(project, intent)
            continue
        try:
            answer = execute(project, intent)
        except (OSError, ValueError) as exc:
            raise ValueError(f"{job['id']} попытка {run}: {exc}") from exc
        with locked(project):
            if current_intent(project, job["id"]) != intent:
                if job["step"] == "code" and content(answer_path(project, intent)) == answer:
                    saved = recovery.saved_answer(project, job["id"], run)
                    if saved and recovery.same(json.loads(saved), json.loads(answer)):
                        return
                    if run in current_intent(project, job["id"]).failures:
                        return
                raise ValueError(f"{run}: резерв изменился")
            if job["step"] == "code":
                receive_code(project, intent, answer)
                if intent.retry_ready:
                    return
                intent, owner = advance(project, intent)
                continue
            if job["step"] == "plan":
                try:
                    data = json.loads(answer)
                    # Старый исполнитель оставляет незакоммиченный файл для advance.
                    legacy = (
                        is_object(data)
                        and set(data) == {"id", "run_id", "step", "files", "result"}
                        and data["result"] == "ok"
                    )
                    if not legacy:
                        intent, owner = resume_plan(project, intent, answer)
                        continue
                except (ValueError, OSError) as exc:
                    raise ValueError(f"{run}: {exc}") from exc
            if job["step"] == "code-review":
                finish_check(project, intent, *workflow.review_decision(job, intent.sha, answer))
                if intent.correction:
                    intent, owner = start_correction(project, intent)
                else:
                    owner = False
                continue
            check_assignment(project, intent)
            if not answer.lstrip().startswith("{"):
                result = project.board.parent / ".runs/results" / f"{run}.txt"
                if content(result) not in (None, answer):
                    raise ValueError(f"{run}: другой результат")
                result.parent.mkdir(parents=True, exist_ok=True)
                publish(result, answer)
                return
            if job["step"] == "test-cases-review" and (reason := workflow.case_return(job, answer)):
                finish_check(project, intent, reason, "", "test-cases")
                intent, owner = start_correction(project, intent)
                continue
            finish_step(project, intent, answer)
            intent, owner = advance(project, intent)


def paused(state: QueueState) -> bool:
    if not state.paused:
        return False
    jobs = [
        i.assignment | dict(sha=i.accepted_sha or i.sha, action="Дождаться решения владельца")
        for i in state.active.values()
    ]
    print(
        json.dumps(
            dict(state="paused", reason="Пауза владельца", assignments=jobs), ensure_ascii=False
        )
    )
    return True


def distribute(project: Project) -> Next | None:
    pending: list[participants.Data] = []
    checking: list[participants.Data] = []
    with locked(project):
        state = read_queue(project)
        if state.paused or updating(project) or state.merge or state.pending_push:
            return None
        active = [
            job
            for rec in state.distributed.values()
            for job in rec["jobs"].values()
            if job["state"] == "running"
        ]
        plans: dict[str, participants.Data] = {}
        for path in sorted((project.board / "tickets").glob("*.md")):
            meta, _ = fields(workflow.ticket_path(project, path.stem))
            if not (
                is_story(meta)
                and meta.get("distribution")
                and meta["status"] == "build"
                and meta.get("step") == "code"
            ):
                continue
            plan = participants.load(project, path.stem, meta)
            record = state.distributed.setdefault(path.stem, dict(plan=plan, jobs={}))
            if record["plan"] != plan:
                raise ValueError("Изменился план распределения")
            plans[path.stem] = plan
        for ticket, plan in plans.items():
            record = state.distributed[ticket]
            jobs = record["jobs"]
            for job in jobs.values():
                if job["state"] != "running":
                    continue
                # До создания .live исполнитель ещё не запускался.
                if (
                    not (project.common / (job["run"] + ".live")).exists()
                    and not (project.common / job["run"]).exists()
                ):
                    pending.append(job)
                elif participants.collect(project, job):
                    active.remove(job)
                    state.save(project)
            waiting: dict[str, participants.Data] = {}
            for work in plan["works"].values():
                if work["id"] in jobs or any(
                    jobs.get(dep, {}).get("state") != "coded" for dep in work["after"]
                ):
                    continue
                conflict = participants.conflict(dict(work, ticket=ticket), active)
                if conflict:
                    waiting[work["id"]] = conflict
                    print(
                        json.dumps(dict(state="waiting", work=work["id"], **conflict)), flush=True
                    )
                    continue
                if len(active) + len(state.active) >= 2:
                    break
                job = participants.start(plan, work, jobs)
                if job["mode"] == "check":
                    state.save(project)
                    continue
                active.append(job)
                state.save(project)
                pending.append(job)
                print(json.dumps(dict(state="started", assignment=job)), flush=True)
            if record.get("waiting", {}) != waiting:
                record["waiting"] = waiting
                state.save(project)
            if record.get("phase") == "merging":
                participants.merge(record)
                state.save(project)
            if (
                record.get("phase") in (None, "checking")
                and jobs
                and len(jobs) == len(plan["works"])
                and all(j["state"] == "coded" for j in jobs.values())
            ):
                if "check_run" not in record:
                    record.update(phase="checking", check_run=secrets.token_hex(12))
                    state.save(project)
                checking.append(record)
    if pending:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(participants.execute, project, job) for job in pending]
            for future in futures:
                future.result()
    for record in checking:
        if not check_participants(project, record):
            return Next.POLL
    return Next.POLL if active else Next.AGAIN if checking else None


def check_participants(project: Project, record: participants.Data) -> bool:
    ticket = record["plan"]["ticket"]
    run = record["check_run"]

    def publish() -> None:
        with locked(project):
            state = read_queue(project)
            current = state.distributed[ticket]
            meta, _ = fields(workflow.ticket_path(project, ticket))
            if (
                participants.load(project, ticket, meta) != record["plan"]
                or current.get("check_run") != run
                or current["phase"] != "checking"
            ):
                raise ValueError("Изменилось назначение")
            state.distributed[ticket] = record
            state.save(project)

    with (project.common / (run + ".live")).open("a") as live:
        try:
            fcntl.flock(live, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        with locked(project):
            record = read_queue(project).distributed[ticket]
            if record.get("check_run") != run or record["phase"] != "checking":
                return True
        participants.check(project, record, live, publish)
        publish()
        return True


def queue(
    project: Project,
    ticket: str,
    run: str,
    action: str,
    value: str,
    ready: bool,
    request: list[str] | None,
    pause: bool,
    resume: str | None,
    *,
    following: bool = False,
) -> Next | None:
    from storage import ensure_owner

    ensure_owner(project)
    check_merges = True
    blocked: set[str] = set()
    waiting: dict[str, Stage] = {}
    while True:
        with locked(project):
            current = reconcile(project)
            if project.stage and not current.merge and not current.pending_push:
                push_target(project.common)
            if pause:
                current.paused = True
                current.save(project)
                pause = False
            # Исполнитель может опубликовать ответ и снять замок до конца сверки.
            live = following and any(running(project, i) for i in current.active.values())
            for active in current.active.values():
                recover_code(project, active)
            current = read_queue(project)
            if resume == "":
                current.paused = False
                current.save(project)
                resume = None
            if resume:
                resume_story(project, current, resume)
                resume = None
            if paused(current):
                return
            if updating(project):
                if current.merge or current.pending_push.get("phase") == "start":
                    break
                return
            if not (request or ready or action) and (waiting := stages(project).waiting):
                break
            if request or (current.pending_push and not ready):
                break
            if ready:
                try:
                    ids = [path.stem for path, _ in select(project).ready]
                except ApprovalChanged as exc:
                    print(json.dumps(dict(ready=[], reason=str(exc)), ensure_ascii=False))
                else:
                    print(json.dumps(dict(ready=ids)))
                return
            epics: dict[str, dict[str, str]] = {}
            has_work = bool(current.active or current.merge)
            check_merges = not following or bool(current.merge)
            for path in (project.board / "tickets").glob("*.md"):
                meta, _ = fields(workflow.ticket_path(project, path.stem))
                if is_story(meta):
                    if meta["status"] in ("todo", "build", "ready-merge"):
                        has_work = True
                    if meta["status"] == "ready-merge":
                        check_merges = True
                if (
                    path.stem not in blocked
                    and meta.get("kind") == "epic"
                    and meta["status"]
                    in (
                        "requirements",
                        workflow.REVIEW,
                    )
                ):
                    epics[path.stem] = meta
            if action and ticket not in epics:
                raise ValueError("Нет ожидающего эпика")
            if not epics:
                break
            if not ticket:
                ticket = min(epics)
            owner = epics[ticket]
            state = requirements.read_state(project, ticket, owner)
            cards = workflow.group(project, ticket, owner)
            if action:
                requirements.decide(project, ticket, state, cards, run, action, value)
                action = ""
            if state["phase"] != "next":
                print(
                    json.dumps(
                        dict(
                            id=ticket,
                            state="waiting",
                            reason=state["reason"],
                            step=state["step"],
                            run_id=state["run_id"],
                            document=owner["design"]
                            if state["phase"] == "agree-design"
                            else owner.get("map", owner["readme"]),
                        ),
                        ensure_ascii=False,
                    )
                )
                if not following or (len(epics) == 1 and not has_work):
                    return
                blocked.add(ticket)
                ticket = ""
                continue
            job = requirements.issue(project, ticket, state, cards)
        print(json.dumps(job | {"state": "started"}, ensure_ascii=False), flush=True)
        answer = workflow.execute_codex(Path(job["tree"]), state["prompt"], diagnostics=False)
        with locked(project):
            requirements.finish(project, job, answer)
    if updating(project):
        if not project.repository_count:
            resume_merges(project)
        return
    if project.repository_count and not request and not waiting:
        if result := distribute(project):
            return result
    if waiting:
        poll_stages(project, waiting)
    try:
        result = story_queue(
            project,
            request,
            polled=bool(waiting),
            owner_wait=bool(blocked),
            check_merges=check_merges,
            following=following,
        )
        return Next.POLL if live and result is None else result
    except ApprovalChanged as exc:
        print(json.dumps(exc.waiting, ensure_ascii=False))


def start_correction(project: Project, prev: Intent) -> tuple[Intent, bool]:
    job = prev.assignment
    card = workflow.ticket_path(project, job["id"])
    meta = fields(card)[0]
    tree = Path(job["tree"])
    if (
        required_content(card) != prev.target
        or meta["step"] != prev.correction
        or not compatible_flow(required_content(project.board / "flow.jsonl"), prev.flow, job["id"])
        or checks.revision(project, job["id"]) != (tree, prev.sha)
    ):
        raise ValueError("Изменились условия исправления")
    meta["waiting"] = ""
    return issue(project, prev, tree, card, meta)


def finish_check(
    project: Project, intent: Intent, reason: str, facts: str, target: str = ""
) -> None:
    job = intent.assignment
    ticket, step, run = job["id"], job["step"], job["run_id"]
    tree = Path(job["tree"])
    flow = project.board / "flow.jsonl"
    current = required_content(flow)
    if current_intent(project, ticket) != intent or checks.revision(project, ticket) != (
        tree,
        intent.sha,
    ):
        raise ValueError(f"{run}: изменилось назначение проверки")
    check_assignment(project, intent)
    card = workflow.ticket_path(project, ticket)
    meta, _ = fields(card)
    field = "run" if step == "green" else "review"
    rel = f".runs/results/{run}/{field}.md"
    report = project.board.parent / rel
    source = f"Автор {intent.author} · база {intent.base}"
    if intent.green:
        source += f" · fast {intent.green}"
    text = f"## {step} {run} · {intent.sha}\n\n{source}\n\n{facts}\n\n{reason or 'Успех'}\n"
    if content(report) not in (None, text):
        raise ValueError(f"{run}: другой отчёт")
    meta[field] = rel
    meta["waiting"] = " ".join(reason.split())[:240]
    meta.pop("approved_sha", None)
    if target and target != "owner":
        intent.correction = target
        meta["step"] = target
        if target == "test-cases":
            intent.example = ""
    elif step == "green":
        if not reason:
            meta.update(step="code-review", waiting="Ревью не завершено")
    elif not reason:
        meta.update(approved_sha=intent.sha, status="ready-merge")
    intent.reason = reason
    intent.completed = {rel: text}
    intent.target = workflow.card_text(card, meta)
    digest = sha256(text.encode()).hexdigest()
    if step == "code-review":
        intent.review_note = {}
    elif step == "green" and target and intent.note.get("step") == "code-review":
        intent.review_note = intent.note
    if target:
        intent.note = dict(
            step=step, run_id=run, sha=intent.sha, report=rel, digest=digest, why=reason
        )
    intent.flow = current + attempts.line(
        ticket=ticket,
        step=step,
        **({"target": target} if target else {}),
        run_id=run,
        event="stop" if reason else "done",
        sha=intent.sha,
        report=rel,
        why=reason,
        author=intent.author,
        green=intent.green,
        base=intent.base,
        digest=digest,
    )
    change(
        project,
        {
            report: text,
            card: intent.target,
            flow: intent.flow,
            project.common / "queue.json": snapshot(project, intent),
        },
        f"{ticket} {step}",
    )


def start_review(project: Project, prev: Intent) -> tuple[Intent, bool]:
    ticket = prev.assignment["id"]
    card = workflow.ticket_path(project, ticket)
    tree = Path(prev.assignment["tree"])
    meta, _ = fields(card)
    if (
        required_content(card) != prev.target
        or not compatible_flow(required_content(project.board / "flow.jsonl"), prev.flow, ticket)
        or checks.revision(project, ticket) != (tree, prev.sha)
        or content(project.board.parent / meta["run"]) != (prev.completed or {}).get(meta["run"])
    ):
        raise ValueError("Изменились материалы проверки")
    return issue(project, prev, tree, card, meta)


def check_push(project: Project, pending: dict[str, str]) -> Path:
    ticket = pending["ticket"]
    card = checks.story(project, ticket)
    last = attempts.latest(project, ticket)
    phase = pending["phase"]
    merge = phase == "ready"
    if (
        sha256(required_content(card).encode()).hexdigest() != pending["card_digest"]
        or phase not in ("ready", "stop", "start")
        or last.get("main_sha") != pending["main_sha"]
        or (not merge and last.get("merge_run") != pending["merge_run"])
        or last.get("step") != ("merge" if merge else "push")
        or last.get("event") != ("done" if merge else phase)
        or last.get("run") != (pending["merge_run"] if merge else pending["run"])
    ):
        raise ValueError(f"{ticket}: проверьте карточку и журнал отправки")
    return card


def publish_push(project: Project, state: QueueState, event: str, reason: str) -> bool:
    pending = state.pending_push
    card = check_push(project, pending)
    ticket, head = pending["ticket"], pending["main_sha"]
    sent = event == "done"
    stage = sent and pending["stage"] == "required"
    if stage:
        reason = f"Дождитесь подтверждения стейджа для {head}"
    run = pending.get("run", pending["merge_run"])
    state.outcome.update(
        id=ticket,
        step="stage" if stage else "push",
        run_id=run,
        state="waiting" if reason else "done",
        sha=pending["sha"],
        main_sha=head,
        reason=reason,
    )
    writes: dict[Path, str] = {}
    if event:
        flow = project.board / "flow.jsonl"
        writes[flow] = required_content(flow) + attempts.line(
            ticket=ticket,
            step="push",
            run=run,
            event=event,
            main_sha=head,
            sha=head,
            merge_run=pending["merge_run"],
            why=reason,
        )
    if sent:
        gates = project.board / "gates.jsonl"
        writes[gates] = required_content(gates) + attempts.line(
            ticket=ticket, run=run, to="stage-live" if stage else "done", **{"from": "merge"}
        )
        state.pending_push = {}
        state.remove(ticket)
    elif event:
        pending["phase"] = event
    writes.update(workflow.merged_cards(project, ticket, head, reason, sent=sent))
    pending["card_digest"] = sha256(writes[card].encode()).hexdigest()
    writes[project.common / "queue.json"] = state.encode()
    change(project, writes, None)
    return sent and not stage


def resume_push(project: Project) -> bool:
    from storage import code_common, sync

    if not sync(project):
        return False
    with locked(project):
        state = read_queue(project)
        pending = state.pending_push
        if state.paused:
            return False
        check_push(project, pending)
        interrupted = pending["phase"] == "start"
        try:
            common = (
                code_common(project, pending) if project.storage == "remote" else project.common
            )
            url = delivery.destination(common, pending["destination"], interrupted=interrupted)
        except ValueError as exc:
            return publish_push(project, state, "", str(exc))
        head = pending["main_sha"]
        if not interrupted:
            if updating(project) or stages(project).blocked:
                return False
            run = secrets.token_hex(12)
            pending.update(run=run, phase="start")
            flow = project.board / "flow.jsonl"
            change(
                project,
                {
                    flow: required_content(flow)
                    + attempts.line(
                        ticket=pending["ticket"],
                        step="push",
                        run=run,
                        event="start",
                        sha=head,
                        main_sha=head,
                        merge_run=pending["merge_run"],
                    ),
                    project.common / "queue.json": state.encode(),
                },
                None,
            )
    root = common.parent
    if project.storage == "remote":
        if not sync(project):
            return False
        with locked(project):
            current = read_queue(project)
            if current.paused or current.pending_push != pending:
                return False
            check_push(project, pending)
            if (
                code_common(project, pending) != common
                or delivery.destination(common, pending["destination"], interrupted=interrupted)
                != url
            ):
                raise ValueError("Изменился получатель отправки")
    from storage import ensure_owner

    ensure_owner(project)
    result = "unknown" if interrupted else delivery.send(root, url, head)
    if result == "unknown" and delivery.confirmed(root, url, head):
        result = "done"
    with locked(project):
        state = read_queue(project)
        if state.pending_push != pending:
            raise ValueError("Изменилась попытка отправки")
        if result == "unknown":
            return publish_push(
                project, state, "", "Исход отправки неизвестен. Проверьте origin/main"
            )
        return publish_push(
            project,
            state,
            result,
            "Отказ в записи. Восстановите доступ и повторите очередь" if result == "stop" else "",
        )


@dataclass(frozen=True)
class Stage:
    ticket: str
    sha: str
    main_sha: str
    push_run: str


@dataclass
class StageState:
    waiting: dict[str, Stage]
    blocked: set[str]
    completed: dict[Stage, str]


def stages(project: Project) -> StageState:
    """Связь с отправкой переживает замену последнего результата очереди."""
    merges: dict[str, dict[str, str]] = {}
    sent: dict[str, Stage] = {}
    blocked: set[str] = set()
    completed: dict[Stage, str] = {}
    for _, row in journal(project.board / "flow.jsonl"):
        if row["step"] == "stage" and "push_run" in row:
            stage = sent.get(row["ticket"])
            if not stage or (stage.push_run, stage.main_sha) != (row["push_run"], row["main_sha"]):
                raise ValueError(f"{row['ticket']}: стейдж не соответствует отправке")
            if row["event"] == "wait" and row.get("result") == "red":
                blocked.add(stage.main_sha)
            elif row["event"] == "done" and row.get("result") == "green":
                blocked.discard(stage.main_sha)
                completed[stage] = row["run"]
                del sent[stage.ticket]
        if row["event"] != "done":
            continue
        ticket = row["ticket"]
        if row["step"] == "merge" and row.get("stage") == "required":
            merges[row["run"]] = row
        if row["step"] == "push" and (merge := merges.get(row.get("merge_run", ""))):
            if merge["ticket"] != ticket or merge["main_sha"] != row["main_sha"]:
                raise ValueError(f"{ticket}: отправка не соответствует слиянию")
            sent[ticket] = Stage(ticket, merge["sha"], row["main_sha"], row["run"])
    waiting: dict[str, Stage] = {}
    for card in (project.board / "tickets").glob("*.md"):
        meta, _ = fields(workflow.ticket_path(project, card.stem))
        if meta["status"] == "stage-live" and meta.get("step") == "stage":
            stage = sent.get(card.stem)
            if not stage or stage.main_sha != meta.get("main_sha"):
                raise ValueError(f"{card.stem}: нет подтверждения отправки для стейджа")
            waiting[card.stem] = stage
    if waiting != sent:
        raise ValueError("Карточки стейджа не соответствуют журналу отправок")
    return StageState(waiting, blocked, completed)


def still_waiting(current: StageState, stage: Stage) -> bool:
    if current.waiting.get(stage.ticket) == stage:
        return True
    if stage not in current.completed:
        raise ValueError(f"{stage.ticket}: изменилась отправка во время проверки")
    print(
        json.dumps(
            dict(
                id=stage.ticket,
                step="stage",
                run_id=current.completed[stage],
                sha=stage.sha,
                main_sha=stage.main_sha,
                state="done",
                reason=f"Зелёный стейдж {stage.main_sha}",
            ),
            ensure_ascii=False,
        )
    )
    return False


def poll_stages(project: Project, waiting: dict[str, Stage]) -> None:
    flow = project.board / "flow.jsonl"
    for ticket, stage in waiting.items():
        head = stage.main_sha
        run = secrets.token_hex(12)
        event = dict(
            ticket=ticket,
            step="stage",
            run=run,
            sha=stage.sha,
            main_sha=head,
            push_run=stage.push_run,
        )
        with locked(project):
            state = reconcile(project)
            if paused(state):
                return
            if not still_waiting(stages(project), stage):
                continue
            change(
                project,
                {flow: required_content(flow) + attempts.line(**event, event="start")},
                None,
            )
        sha, result = checks.stage_result(project, head)
        if not sha:
            reason = f"Стейдж недоступен. Ожидается результат для {head}"
        elif sha != head:
            result = "mismatch"
            reason = f"Стейдж вернул {sha}, ожидается {head}"
        elif result == "red":
            reason = f"Красный стейдж {head}. Отправки остановлены"
        elif result == "pending":
            reason = f"Ожидается результат стейджа для {head}"
        else:
            reason = f"Зелёный стейдж {head}"
        with locked(project):
            state = reconcile(project)
            current = stages(project)
            if not still_waiting(current, stage):
                continue
            done = result == "green"
            if head in current.blocked and result not in ("green", "red"):
                reason += ". Отправки остановлены"
            state.outcome = dict(
                id=ticket,
                step="stage",
                run_id=run,
                sha=stage.sha,
                main_sha=head,
                state="done" if done else "waiting",
                reason=reason,
            )
            writes = workflow.stage_cards(project, ticket, head, "" if done else reason)
            writes[flow] = required_content(flow) + attempts.line(
                **event, event="done" if done else "wait", result=result, why=reason
            )
            if done:
                gates = project.board / "gates.jsonl"
                writes[gates] = required_content(gates) + attempts.line(
                    ticket=ticket, run=run, to="done", **{"from": "stage-live"}
                )
            writes[project.common / "queue.json"] = state.encode()
            change(project, writes, None)
        print(json.dumps(state.outcome, ensure_ascii=False), flush=True)


def release(project: Project) -> bool:
    import storage

    with locked(project):
        state = reconcile(project)
        if (
            project.storage != "remote"
            or state.active
            or state.merge
            or state.pending_push
            or any(
                job["state"] == "running"
                for rec in state.distributed.values()
                for job in rec["jobs"].values()
            )
        ):
            raise ValueError
        state.paused = True
        state.save(project)
        (project.common / "released").touch()
    return storage.sync(project)


def takeover(
    journal_path: Path,
    project: Project,
    data: participants.Data,
    profile: participants.Data,
    facts: participants.Data,
    target: participants.Data,
    sha: str,
) -> participants.Data:
    import set_delivery
    import storage

    bindings = data["participants"]
    ids = [p["id"] for p in profile["participants"]]
    if (
        not target["writable"]
        or len(set(ids)) != len(ids)
        or [p["id"] for p in bindings] != ids
        or any(p["branch"] != "main" for p in profile["participants"])
    ):
        raise ValueError
    first = {}
    selected = None
    for attempt in facts["attempts"]:
        ticket = attempt["ticket"]
        if (
            not project.valid_id(ticket)
            or not (project.board / "tickets" / (ticket + ".md")).is_file()
            or not attempt["run"]
            or [r["id"] for r in attempt["participants"]] != ids
        ):
            raise ValueError
        roots: set[Path] = set()
        for row, binding in zip(attempt["participants"], bindings, strict=True):
            root = set_delivery.restore_target(ticket, row, binding)
            if root in roots:
                raise ValueError
            roots.add(root)
            if row["push"] != "confirmed":
                if row["merge"] != "pending":
                    raise ValueError
                if not first:
                    selected = row
                    first = dict(
                        ticket=ticket,
                        participant=row["id"],
                        run=attempt["run"],
                        sha=row["sha"],
                        root=root,
                    )
    if selected is None:
        raise ValueError
    repo = project.board.parent
    root = first.pop("root")
    transfer = dict(base=sha, first=first, phase="claiming")
    replace(journal_path, storage.encode(transfer))
    owner = storage.claim(repo, target, sha, profile, facts)
    transfer.update(owner=owner, phase="verifying")
    replace(journal_path, storage.encode(transfer))
    if set_delivery.remote_tip(repo, target["url"]) != owner:
        raise ValueError
    # Снимок просмотра временный. Новому поколению нужна своя копия управления.
    home = journal_path.with_name(f"{journal_path.name}-{owner}")
    git(repo, "update-ref", "refs/heads/main", owner)
    shutil.copytree(repo, home)
    leader = dataclasses.replace(project, common=home / ".git", storage="remote")
    state = storage.state_of(leader)
    state.update(base=owner, generation=facts["generation"], last_at=facts["saved_at"])
    storage.save(leader, state)
    transfer.update(
        phase="merging",
        product=profile["product"],
        generation=facts["generation"],
        attempts=facts["attempts"],
    )
    queue = QueueState(paused=True, transfer=transfer)
    queue.save(leader)
    if set_delivery.remote_tip(home, target["url"]) != owner:
        raise ValueError
    git(root, "merge", "--ff-only", first["sha"])
    main_sha = git(root, "rev-parse", "main")
    selected.update(merge="confirmed", main_sha=main_sha)
    transfer.update(phase="merged", main_sha=main_sha)
    queue.save(leader)
    replace(journal_path, storage.encode(dict(owner=owner, phase="merged", first=first)))
    return first
