"""Карточки основной копии. Все изменения выполняются под замком проекта."""

import ast
import json
import re
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

if TYPE_CHECKING:
    from . import attempts, requirements
else:
    import attempts
    import requirements
from cards import fields, linked_file, worktrees
from project import Project, content, environment, git, is_object, journal, locked, publish, replace


def ticket_path(project: Project, ticket: str) -> Path:
    path = project.board / "tickets" / f"{ticket}.md"
    if not project.valid_id(ticket) or path.is_symlink():
        raise ValueError(f"Недопустимый id: {ticket}")
    return path


def card_text(path: Path, meta: dict[str, str], *, new: bool = False) -> str:
    header = "\n".join(f"{key}: {value}" for key, value in meta.items())
    state = meta["step"] or meta["status"]
    body = "Сейчас: " + state + "\n" if new else fields(path)[1]
    body = re.sub(r"^Сейчас: .*", f"Сейчас: {state}", body, count=1, flags=re.MULTILINE)
    return f"---\n{header}\n---\n\n{body}"


def save(path: Path, meta: dict[str, str], *, new: bool = False) -> None:
    write = publish if new else replace
    write(path, card_text(path, meta, new=new))
    commit_card(path, meta)


def commit_card(path: Path, meta: dict[str, str]) -> None:
    state = meta["step"] or meta["status"]
    main = path.parents[2]
    rel = str(path.relative_to(main))
    git(main, "add", "--", rel)
    git(main, "commit", "-m", f"{path.stem} {meta['title']} — {state}", "--", rel)


def allocate(project: Project, reserved: list[str]) -> str:
    ids = [p.stem for p in (project.board / "tickets").glob("*.md")]
    number = (
        max((int(i.split("-")[1]) for i in ids + reserved if project.valid_id(i)), default=0) + 1
    )
    return f"{project.prefix}-{number:03}"


def create(
    project: Project, key: str, title: str, readme: str, epic: str | None, parent: str | None
) -> dict[str, str]:
    request = dict(key=key, title=title, readme=readme, epic=epic, parent=parent)
    for name, value in request.items():
        if value is not None and (not value.strip() or value.splitlines() != [value]):
            raise ValueError(f"{name}: нужна непустая строка без переносов")
    with locked(project, transition=True):
        registry = project.board / "creates.json"
        records: dict[str, dict[str, Any]] = (
            json.loads(registry.read_text()) if registry.exists() else {}
        )
        if key in records:
            record = records[key]
            for name, value in request.items():
                if record[name] != value:
                    raise ValueError(f"{name}: другое значение для ключа {key}")
            ticket = record["id"]
            if ticket_path(project, ticket).exists():
                return {"id": ticket}
        else:
            ticket = allocate(project, [r["id"] for r in records.values()])
        folder = attempts.requirements(project.board.parent, readme).parent.name
        meta = dict(
            title=title,
            status="requirements",
            step="clarify",
            order=ticket.split("-")[1],
            epic=folder,
            readme=readme,
        )
        if epic is not None:
            if not re.fullmatch(r"EP-[0-9]+", epic) or not folder.startswith(epic + "-"):
                raise ValueError("epic: номер не соответствует readme")
            meta.update(kind="epic", title=f"{epic} {title}")
        else:
            if not parent or not project.valid_id(parent):
                raise ValueError("parent: нужен номер эпика этого проекта")
            owner, _ = fields(ticket_path(project, parent))
            if owner.get("kind") != "epic" or owner["status"] != "requirements":
                raise ValueError("parent: нужен эпик на постановке")
            if readme != owner["readme"]:
                raise ValueError("readme: не совпадает с parent")
            siblings = group(project, parent, owner)
            meta.update(parent=parent, step=owner["step"], story_id=f"US-{len(siblings):02}")
        records[key] = dict(request, id=ticket)
        replace(registry, json.dumps(records, ensure_ascii=False, indent=2) + "\n")
        save(ticket_path(project, ticket), meta, new=True)
        return {"id": ticket}


REVIEW = "review-requirements"
EPIC = [
    ("requirements", step)
    for step in ("clarify", "design", "design-review", "story-map", "req-review")
] + [(REVIEW, "")]
STORY = [
    ("todo", ""),
    ("test-design", "test-cases"),
    ("test-design", "test-cases-review"),
    ("ready-build", ""),
    ("build", "plan"),
    ("build", "autotests"),
    ("build", "red"),
    ("build", "code"),
]

AUTONOMOUS = STORY + [("build", "green"), ("build", "code-review")]


class SnapshotChanged(ValueError):
    def __init__(self, parent: str, owner: dict[str, str]) -> None:
        super().__init__(f"{parent}: изменились одобренные требования")
        self.parent = parent
        self.owner = owner


def check_approval(project: Project, ticket: str, meta: dict[str, str]) -> tuple[str, bytes]:
    parent = meta.get("parent", "")
    if not parent or meta["status"] in ("requirements", REVIEW):
        raise ValueError("Требуется решение человека")
    owner, _ = fields(ticket_path(project, parent))
    decisions = {
        entry["ticket"]: entry
        for _, entry in journal(project.board / "gates.jsonl")
        if entry["from"] == REVIEW and entry.get("actor") == "человек"
    }
    if (
        owner.get("kind") != "epic"
        or owner["status"] != "epic-in-progress"
        or decisions.get(parent, {}).get("to") != owner["status"]
        or decisions.get(ticket, {}).get("to") != "todo"
    ):
        raise ValueError("Требуется решение человека")

    decision = decisions[parent]
    readme = meta["readme"]
    text = decision.get("readme_text")
    if owner["readme"] != readme or decision.get("readme") != readme or not isinstance(text, str):
        raise ValueError(f"Нет одобренных требований для {readme}")
    if (
        "round" in owner
        or "snapshot" in decision
        or requirements.state_path(project, parent).exists()
    ):
        state = requirements.read_state(project, parent, owner)
        current = requirements.snapshot(project.board.parent, owner, children(project, parent))
        if (
            state["phase"] != "approved"
            or current != decision.get("snapshot")
            or current != state.get("reviewed")
            or current["documents"].get(readme) != text
            or any(decisions[t].get("run_id") != state["run_id"] for t in (ticket, parent))
        ):
            raise SnapshotChanged(parent, owner)
    return readme, text.encode("utf-8")


def next_step(project: Project, ticket: str, meta: dict[str, str]) -> tuple[str, bytes] | None:
    epic = meta.get("kind") == "epic"
    approved = None if epic else check_approval(project, ticket, meta)
    if meta["status"] == REVIEW:
        raise ValueError("Требуется решение человека")
    route = EPIC if epic else AUTONOMOUS if project.autonomous else STORY
    last = attempts.latest(project, ticket)
    index = 0
    if (
        project.autonomous
        and meta.get("step") == "code"
        and (
            (
                last.get("step") == "gate"
                and last.get("event") == "stop"
                and last.get("mode") == "full"
                and last.get("report") == meta.get("run")
                and last.get("run") == meta.get("full_failure")
            )
            or (last.get("step") == "code" and last.get("event") in ("failed", "resume"))
        )
    ):
        index = route.index(("build", "code"))
    elif (
        project.autonomous
        and not epic
        and last.get("event") == "stop"
        and last.get("target") == meta["step"]
        and (last["step"], meta["step"])
        in (
            ("test-cases-review", "test-cases"),
            ("green", "code"),
            ("code-review", "code"),
            ("code-review", "autotests"),
        )
    ):
        index = route.index((meta["status"], meta["step"]))
    elif last:
        index = next((i for i, (_, step) in enumerate(route) if step == last["step"]), -1)
        if index < 0 or last["event"] not in ("start", "done", "claude", "codex"):
            raise ValueError("Неверная запись попытки")
        index += int(last["event"] == "done")
    state = (meta["status"], meta["step"])
    if index >= len(route):
        raise ValueError("Маршрут завершён")
    # После взятия дерево могло не создаться. Разрешаем повтор того же шага.
    expected = route[index]
    if not expected[1]:
        index += 1
        if index >= len(route):
            raise ValueError(f"{ticket}: постановка эпика завершена, запросите бриф истории")
    if state not in (expected, route[index]):
        raise ValueError("Карточка расходится с журналом попыток")
    status, step = route[index]
    meta.update(status=status, step=step)
    return approved


def brief(project: Project, ticket: str) -> dict[str, str]:
    with locked(project, transition=True):
        path = ticket_path(project, ticket)
        meta, _ = fields(path)
        if (project.autonomous or (project.common / "queue.json").exists()) and meta.get("parent"):
            raise ValueError("История занята очередью")
        if meta.get("kind") == "epic" and (project.autonomous or "round" in meta):
            raise ValueError("Используйте queue")
        previous = meta["step"]
        approved = next_step(project, ticket, meta)
        if not previous:
            save(path, meta)
        return attempts.start(project, ticket, meta, approved)


def children(project: Project, ticket: str) -> dict[Path, dict[str, str]]:
    result: dict[Path, dict[str, str]] = {}
    for path in (project.board / "tickets").glob(f"{project.prefix}-*.md"):
        child, _ = fields(ticket_path(project, path.stem))
        if child.get("parent") != ticket:
            continue
        result[path] = child
    return result


def group(project: Project, ticket: str, owner: dict[str, str]) -> dict[Path, dict[str, str]]:
    if owner.get("kind") != "epic":
        raise ValueError("Нужен эпик")
    result = {ticket_path(project, ticket): owner}
    for path, child in children(project, ticket).items():
        if any(child.get(k) != owner.get(k) for k in ("epic", "readme", "status", "step")):
            raise ValueError(f"{path.stem}: состояние расходится с эпиком")
        result[path] = child
    if len(result) == 1 and owner["status"] == REVIEW:
        raise ValueError("У эпика нет историй")
    return result


def following(route: list[tuple[str, str]], meta: dict[str, str]) -> tuple[str, str]:
    index = route.index((meta["status"], meta["step"]))
    if index + 1 >= len(route):
        raise ValueError("Шаг нельзя завершить")
    return route[index + 1]


def done(project: Project, ticket: str, run: str) -> dict[str, str]:
    with locked(project, transition=True):
        path = ticket_path(project, ticket)
        meta, _ = fields(path)
        if meta.get("kind") == "epic" and (project.autonomous or "round" in meta):
            raise ValueError("Используйте queue")
        if project.autonomous:
            raise ValueError("Используйте queue")
        step = meta["step"]
        attempts.require_start(project, ticket, step, run)
        if meta.get("kind") == "epic":
            route = EPIC
            cards = group(project, ticket, meta)
            if step == "req-review" and len(cards) == 1:
                raise ValueError("У эпика нет историй")
        else:
            check_approval(project, ticket, meta)
            route = STORY
            cards = {path: meta}
        status, following_step = following(route, meta)
        for target, card in cards.items():
            card.update(status=status, step=following_step)
            save(target, card)
        attempts.event(project, ticket, step, run, "done")
        return dict(id=ticket, status=status, step=following_step)


def approve(project: Project, ticket: str) -> None:
    with locked(project, transition=True):
        path = ticket_path(project, ticket)
        if not path.is_file():
            raise ValueError("Нет эпика")
        owner, _ = fields(path)
        if "round" in owner or (project.common / f"{ticket}-requirements.json").exists():
            requirements.approve(project, ticket, owner)
            return
        last = attempts.latest(project, ticket)
        if (
            owner["status"] != REVIEW
            or last.get("step") != "req-review"
            or last.get("event") != "done"
        ):
            raise ValueError("Эпик не готов к одобрению")
        cards = group(project, ticket, owner)
        readme = owner["readme"]
        try:
            source = linked_file(project.board.parent, worktrees(project), ticket, readme)
            if source is None:
                raise ValueError(f"Не найден {readme}")
            snapshot = dict(readme=readme, readme_text=source.read_bytes().decode("utf-8"))
        except (OSError, UnicodeError) as exc:
            raise ValueError(f"Не удалось прочитать {readme}: {exc}") from exc
        for target, card in cards.items():
            status = "epic-in-progress" if target == path else "todo"
            card.update(status=status, step="")
            save(target, card)
            attempts.append(
                project.board / "gates.jsonl",
                ticket=target.stem,
                actor="человек",
                to=status,
                **{"from": REVIEW},
                **(snapshot if target == path else {}),
            )


def assignment(
    project: Project, ticket: str, run: str, executor: str, *, finishing: bool = False
) -> tuple[Path, str]:
    meta, _ = fields(ticket_path(project, ticket))
    approved = check_approval(project, ticket, meta)
    if (meta["status"], meta["step"]) != ("build", "code"):
        raise ValueError(f"Для запуска {executor} нужен шаг code")
    if finishing:
        last = attempts.latest(project, ticket)
        if (last.get("event"), last.get("step"), last.get("run_id")) != ("codex", "code", run):
            raise ValueError(f"{ticket}: попытка Codex {run} больше не активна")
    else:
        attempts.require_start(project, ticket, "code", run)
    tree = attempts.workspace(project, ticket, create=False, approved=approved)
    if executor == "Codex" and Path(git(Path.cwd(), "rev-parse", "--show-toplevel")) != tree:
        raise ValueError(f"Чужое рабочее дерево: {Path.cwd()}")
    path, text = attempts.document(project, ticket, meta, run, tree)
    if path.read_text() != text:
        raise ValueError("Бриф изменён")
    return tree, text


def claude(project: Project, ticket: str, run: str) -> dict[str, str]:
    with locked(project):
        tree, text = assignment(project, ticket, run, "Claude Code")
        attempts.event(project, ticket, "code", run, "claude")

    result = subprocess.run(
        ["claude", "-p"],
        cwd=tree,
        env=environment(),
        input=text,
        text=True,
        capture_output=True,
    )
    if result.returncode:
        reason = result.stderr.strip() or result.stdout.strip()
        raise ValueError(f"Claude Code завершился с кодом {result.returncode}: {reason}")
    return dict(id=ticket, run_id=run)


def codex(project: Project, ticket: str, run: str) -> dict[str, str]:
    with locked(project):
        tree, text = assignment(project, ticket, run, "Codex")
        attempts.event(project, ticket, "code", run, "codex")

    answer = execute_codex(
        tree,
        text + "\nВключи в итог заголовок прочитанных требований "
        "и абсолютный путь рабочего каталога.\n",
    )

    with locked(project):
        if assignment(project, ticket, run, "Codex", finishing=True) != (tree, text):
            raise ValueError(f"{ticket}: назначение изменилось")
        attempts.event(project, ticket, "code", run, "done", note=answer)
    return dict(id=ticket, run_id=run)


def execute_codex(
    tree: Path,
    text: str,
    *,
    diagnostics: bool = True,
    live: TextIO | None = None,
    durable: Path | None = None,
) -> str:
    with tempfile.TemporaryDirectory() as directory:
        output = durable or Path(directory) / "answer.txt"
        with subprocess.Popen(
            ["codex", "exec", "--output-last-message", str(output), "-"],
            cwd=tree,
            env=environment() | ({} if diagnostics else {"PORTABLE_WORKER": "1"}),
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(live.fileno(),) if live else (),
        ) as process:
            if live and durable:
                live.write("started")
                live.flush()
            elif live:
                live.close()
            stdout, stderr = process.communicate(text)
        if process.returncode:
            if not diagnostics:
                raise ValueError(f"Codex завершился с кодом {process.returncode}")
            reason = stderr.strip() or stdout.strip()
            raise ValueError(f"Codex завершился с кодом {process.returncode}: {reason}")
        if not output.is_file() or not (answer := output.read_text(encoding="utf-8").strip()):
            raise ValueError("Codex не вернул ответ")

    return answer


def declares_test(path: Path, name: str) -> bool:
    if path.suffix != ".py":
        return False
    try:
        module = ast.parse(content(path) or "", filename=str(path))
    except SyntaxError:
        return False
    return any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
        for node in module.body
    )


def test_file(path: Path) -> bool:
    name = path.name.lower()
    return (
        name in {"conftest.py", "pytest.ini", "pytest.toml"}
        or path.match("test*.py")  # Стандартный шаблон unittest discover.
        or name.startswith(("test_", "jest.config.", "vitest.config.", "playwright.config."))
        or re.search(r"(?:^|[._-])(?:tests?|specs?)\.", name) is not None
        or any(part.lower() == "__tests__" for part in path.parts)
    )


def implementation_files(tree: Path, plan_path: Path, files: list[Any]) -> None:
    plan = content(tree / plan_path) or ""
    section = plan.partition("## Меняет\n")[2].split("\n## ", 1)[0]
    allowed = set(re.findall(r"^- `?([^\s`]+)`?$", section, re.MULTILINE))
    if (
        not files
        or not all(isinstance(f, str) and f in allowed for f in files)
        or len(files) != len(set(files))
    ):
        raise ValueError("Нужны файлы реализации из плана")
    for name in files:
        path = Path(name)
        if (
            path.is_absolute()
            or not path.parts
            or str(path) != name
            or any(
                part.lower() in {"tests", "test", "board", "docs"} or part.startswith(".")
                for part in path.parts
            )
            or test_file(path)
            or path.suffix.lower() in {".md", ".rst"}
            or (tree / path).resolve() != tree / path
        ):
            raise ValueError("Файл вне реализации")


def case_return(job: dict[str, str], answer: str) -> str:
    data = json.loads(answer, object_pairs_hook=unique_fields)
    if not is_object(data) or data.get("result") != "return":
        return ""
    reason = data.get("reason")
    if (
        not isinstance(reason, str)
        or not reason.strip()
        or data
        != dict(
            id=job["id"], step=job["step"], run_id=job["run_id"], result="return", reason=reason
        )
    ):
        raise ValueError("Неверный возврат кейсов")
    return reason


def accepted(
    job: dict[str, str], meta: dict[str, str], answer: str, example_text: str
) -> tuple[list[str], str]:
    """Проверить привязку ответа и разрешённые документы до записи перехода."""
    data = json.loads(answer, object_pairs_hook=unique_fields)
    step = job["step"]
    if (
        not is_object(data)
        or data.get("result") != "ok"
        or any(data.get(k) != job[k] for k in ("id", "step", "run_id"))
    ):
        raise ValueError("Нет подтверждения этой попытки")
    paths = attempts.artifacts(meta)
    files: list[Any] = data["files"] if isinstance(data.get("files"), list) else []
    tree = Path(job["tree"])
    if step == "code":
        if set(data) != {"id", "step", "run_id", "result", "files"}:
            raise ValueError("Неверные поля результата кода")
        implementation_files(tree, paths["plan"], files)
        return files, ""
    if step == "autotests":
        allowed = attempts.planned_tests((tree / paths["plan"]).read_text())
        if (
            not files
            or not all(isinstance(f, str) and f in allowed for f in files)
            or len(set(files)) != len(files)
        ):
            raise ValueError("Нужны только тесты из плана")
        name = json.loads(example_text)["test"]
        if not any(declares_test(tree / f, name) for f in files):
            raise ValueError("Нет теста из принятого примера")
        return files, ""
    if step not in paths or files != [str(paths[step])]:
        raise ValueError("Неверный список документов")
    text = content(tree / paths[step]) or ""
    if step == "plan" and not attempts.planned_tests(text):
        raise ValueError("Нет тестов в плане")
    if step == "test-cases":
        example = data.get("example")
        if (
            not is_object(example)
            or set(example) != {"input", "test", "check", "expected", "actual"}
            or not all(
                isinstance(example[k], str) and example[k].strip()
                for k in ("input", "test", "check")
            )
            or example["expected"] == example["actual"]
            or not any(
                json.dumps(json.loads(line), sort_keys=True) == json.dumps(example, sort_keys=True)
                for line in text.splitlines()
                if line.strip().startswith("{")
            )
        ):
            raise ValueError("Нет примера из кейса")
        return files, json.dumps(example, ensure_ascii=False)
    if step == "test-cases-review" and (
        data.get("verdict") != "accept"
        or set(data) != {"id", "step", "run_id", "result", "files", "verdict"}
    ):
        raise ValueError("Кейс не принят")
    return files, ""


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Повтор поля в ответе проверки")
    return fields


def review_decision(job: dict[str, str], sha: str, answer: str) -> tuple[str, str, str]:
    """Решение действительно только для этой попытки и проверенной вершины."""
    keys = {"id", "step", "run_id", "result", "sha", "verdict", "report"}
    invalid = ("Нет решения по этой попытке", "", "")
    try:
        data = json.loads(answer, object_pairs_hook=unique_fields)
    except ValueError:
        data = None
    if (
        not is_object(data)
        or set(data) not in (keys, keys | {"target"})
        or any(data[k] != job[k] for k in ("id", "step", "run_id"))
        or data["sha"] != sha
        or data["result"] != "ok"
        or not isinstance(data["report"], str)
        or not data["report"].strip()
    ):
        return invalid
    if data["verdict"] == "accept" and "target" not in data:
        return "", data["report"], ""
    if data["verdict"] == "reject":
        if "target" not in data:
            return "Изменения не одобрены", data["report"], ""
        if data["target"] in ("autotests", "code", "owner"):
            return data["report"], "", data["target"]
    return invalid


def admission(project: Project, ticket: str, meta: dict[str, str]) -> tuple[str, str]:
    """Сверить цепочку автор → fast → проверяющий при каждом чтении."""
    reason = "Требуется новое ревью"
    tree = attempts.workspace(project, ticket, create=False, approved=None)
    sha = git(tree, "rev-parse", "HEAD")
    if not meta.get("approved_sha") and meta.get("waiting"):
        # После git add конфликт уже исчез из индекса, но ещё нужен коммит.
        if (tree / git(tree, "rev-parse", "--git-path", "MERGE_HEAD")).is_file():
            return sha, meta["waiting"]
    if meta.get("approved_sha") != sha or git(
        tree, "status", "--porcelain", "--untracked-files=all"
    ):
        return sha, reason
    check_approval(project, ticket, meta)
    rows = [row for _, row in journal(project.board / "flow.jsonl") if row["ticket"] == ticket]
    while rows and rows[-1]["step"] in ("gate", "prepare"):
        rows.pop()
    if len(rows) < 6:
        return sha, reason
    author, start, green, issued, codex, review = rows[-6:]
    runs = (author.get("run_id"), green.get("run_id"), review.get("run_id"))
    if (
        not all(isinstance(r, str) and r for r in runs)
        or len(set(runs)) != 3
        or meta.get("run_id") != runs[2]
        or green.get("author") != runs[0]
        or review.get("author") != runs[0]
        or review.get("green") != runs[1]
        or review.get("base") != green.get("base")
        or (author["step"], author["event"]) != ("code", "done")
    ):
        return sha, reason
    for row, step, event, run in (
        (start, "green", "start", runs[1]),
        (green, "green", "done", runs[1]),
        (issued, "code-review", "start", runs[2]),
        (codex, "code-review", "codex", runs[2]),
        (review, "code-review", "done", runs[2]),
    ):
        if (row["step"], row["event"], row.get("run_id"), row.get("sha")) != (
            step,
            event,
            run,
            sha,
        ):
            return sha, reason
    for field, row in (("run", green), ("review", review)):
        rel = f".runs/results/{row['run_id']}/{field}.md"
        if meta.get(field) != rel or row.get("report") != rel:
            return sha, reason
        text = content(project.board.parent / rel)
        if not text or sha256(text.encode()).hexdigest() != row.get("digest"):
            return sha, reason
    return sha, ""


def merged_cards(
    project: Project,
    ticket: str,
    head: str,
    waiting: str,
    *,
    sent: bool = False,
    revisions: dict[str, str] | None = None,
) -> dict[Path, str]:
    card = ticket_path(project, ticket)
    meta, _ = fields(card)
    meta.pop("approved_sha", None)
    meta.update(
        status="merge" if waiting else "done", step="merge" if waiting else "", waiting=waiting
    )
    if sent and waiting:
        meta.update(status="stage-live", step="stage", main_sha=head)
    text = card_text(card, meta)
    if revisions:
        text += "".join(
            f"\n{repo} отправлено в origin/main: {sha}\n" for repo, sha in revisions.items()
        )
    elif sent:
        text += f"\nОтправлено в origin/main: {head}\n"
    elif f"Слияние в main: {head}" not in text:
        text += f"\n\nСлияние в main: {head}\n"
    writes = {card: text}
    parent = meta["parent"]
    if not waiting and all(
        path == card or child["status"] == "done"
        for path, child in children(project, parent).items()
    ):
        epic = ticket_path(project, parent)
        owner, _ = fields(epic)
        owner["waiting"] = "Ожидается приёмка эпика владельцем"
        writes[epic] = card_text(epic, owner)
    return writes


def stage_cards(project: Project, ticket: str, head: str, waiting: str) -> dict[Path, str]:
    card = ticket_path(project, ticket)
    if waiting:
        meta, _ = fields(card)
        meta["waiting"] = waiting
        return {card: card_text(card, meta)}
    writes = merged_cards(project, ticket, head, "")
    writes[card] += f"Зелёный стейдж: {head}\n"
    return writes
