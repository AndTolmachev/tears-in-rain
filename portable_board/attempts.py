"""Журнал попыток и привязка брифа к дереву проекта."""

import json
import re
import secrets
import shlex
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from cards import worktrees
from project import Project, content, git, instruction, journal, publish

TASKS = {
    "green": "Проверь реализацию командой проекта.",
    "code-review": "Проведи независимое ревью.",
    "test-cases": "Опиши тест-кейсы истории по требованиям.",
    "test-cases-review": "Проверь покрытие требований тест-кейсами.",
    "plan": "Составь план реализации истории.",
    "autotests": "Напиши автотесты по кейсам и плану.",
    "red": "Запусти тесты до реализации и запиши причины падений.",
    "code": "Прочитай требования и план истории. "
    "Измени приложение только в этом дереве истории. "
    "Проверь реализацию тестами. Не меняй основную копию.",
    "clarify": "Уточни требования и создай дочернюю историю командой create с --parent.",
    "design": "Подготовь макет интерфейса по требованиям.",
    "design-review": "Сверь макет с требованиями.",
    "story-map": "Составь карту историй и проверь связи с эпиком.",
    "req-review": "Проверь требования и готовность историй к решению владельца.",
}


def line(**data: Any) -> str:
    return (
        json.dumps(dict(data, at=datetime.now().astimezone().isoformat()), ensure_ascii=False)
        + "\n"
    )


def append(path: Path, **data: str) -> None:
    with path.open("a", encoding="utf-8") as log:
        log.write(line(**data))


def event_line(ticket: str, step: str, run: str, action: str, note: str = "") -> str:
    return line(
        ticket=ticket, step=step, event=action, run_id=run, actor="исполнитель", why="", note=note
    )


def event(
    project: Project, ticket: str, step: str, run: str, action: str, *, note: str = ""
) -> None:
    with (project.board / "flow.jsonl").open("a", encoding="utf-8") as log:
        log.write(event_line(ticket, step, run, action, note))


def latest(project: Project, ticket: str) -> dict[str, Any]:
    last = {}
    for _, entry in journal(project.board / "flow.jsonl"):
        if entry["ticket"] == ticket:
            last = entry
    return last


def requirements(root: Path, readme: str) -> Path:
    path = root / readme
    if (
        not readme.startswith("docs/epics/")
        or path.name != "README.md"
        or path.resolve() != path
        or not path.is_file()
        or path.parent == root / "docs/epics"
    ):
        raise ValueError(f"readme: нужен README.md внутри docs/epics: {readme}")
    return path


def workspace(
    project: Project, ticket: str, *, create: bool, approved: tuple[str, bytes] | None
) -> Path:
    main = project.board.parent
    tree = worktrees(project).get(ticket)
    new = tree is None and create
    if new:
        target = main / ".claude/worktrees" / ticket
        if target.resolve() != target:
            raise ValueError(f"Недопустимый путь дерева {target}")
        git(main, "worktree", "add", "-b", f"task/{ticket}", str(target), "HEAD")
        tree = worktrees(project).get(ticket)
    if (
        tree is None
        or tree == main
        or Path(git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        != project.common
        or git(tree, "branch", "--show-current") != f"task/{ticket}"
    ):
        raise ValueError(f"{ticket}: нет рабочего дерева проекта")
    if approved is not None:
        rel, content = approved
        readme = requirements(tree, rel)
        if readme.read_bytes() != content:
            if not new:
                raise ValueError(f"Требования отличаются от одобренных: {rel}")
            readme.write_bytes(content)
            git(tree, "commit", "-m", f"{ticket} Одобренные требования", "--", rel)
    return tree


def artifacts(meta: dict[str, str]) -> dict[str, Path]:
    root = Path(meta["readme"]).parent
    story = meta["story_id"]
    build = root / "build" / story
    return {
        "test-cases": root / "tests" / f"{story}.md",
        "test-cases-review": root / "tests" / f"review-{story}.md",
        "plan": build / "plan.md",
        "red": build / "run.md",
    }


def planned_tests(plan: str) -> set[str]:
    section = plan.partition("## Меняет\n")[2].split("\n## ", 1)[0]
    return {
        path
        for path in re.findall(r"^- `?(tests/[^\s`]+)`?$", section, re.MULTILINE)
        if ".." not in Path(path).parts and str(Path(path)) == path
    }


def document(
    project: Project,
    ticket: str,
    meta: dict[str, str],
    run: str,
    tree: Path,
    *,
    autonomous: bool = False,
    reservations: bool = False,
) -> tuple[Path, str]:
    main = project.board.parent
    step = meta["step"]
    path = main / ".runs/brief" / f"{ticket}-{step}-{run}.md"
    readme = tree / meta["readme"]
    if (
        path.resolve() != path
        or readme.resolve() != readme
        or not readme.is_relative_to(tree)
        or not readme.is_file()
    ):
        raise ValueError("Проверьте пути брифа и readme")
    text = (
        f"# {ticket} {meta['title']}\nШаг {step}, попытка {run}\n"
        f"Основная копия: {main}\nДерево: {tree}\nТребования: {readme}\n\n{TASKS[step]}\n"
    )
    if autonomous:
        if reservations and step not in ("green", "code-review"):
            command = shlex.join(
                [
                    "python3",
                    "-I",
                    "-B",
                    str(Path(__file__).parent),
                    "--project",
                    str(main),
                    "queue",
                    "--paths",
                    ticket,
                    run,
                ]
            )
            text += (
                f"До правки запроси весь набор файлов командой {command} "
                "'<JSON-массив путей от корня>'. Пиши только после reserved. "
                "При waiting дождись освобождения и повтори запрос. [] снимает резерв.\n"
            )
        body, schema = instruction(step)
        rules = tree / "AGENTS.md"
        paths = artifacts(meta)
        target = tree / paths.get(step, Path("tests"))
        if (
            rules.resolve() != rules
            or target.resolve() != target
            or not target.is_relative_to(tree)
            or Path(meta["story_id"]).name != meta["story_id"]
            or meta["story_id"] == ".."
        ):
            raise ValueError("Недопустимый путь правил или кейсов")
        text += f"Проект {project.name}, версия установки {project.revision}\n"
        text += f"История {meta['story_id']}.\n"
        if step == "plan":
            text += f"Путь для записи: {paths[step]}\n"
        elif step not in ("code", "autotests", "green", "code-review"):
            text += f"Путь для записи: {target}\n"
        for previous, rel in paths.items():
            if previous == step or previous == "red":
                break
            document_text = content(tree / rel)
            if not document_text:
                raise ValueError(f"Нет документа {rel}")
            text += f"{rel}\n{document_text}\n"
            if step == "autotests" and previous == "plan":
                text += (
                    "Разрешённые тесты: " + ", ".join(sorted(planned_tests(document_text))) + "\n"
                )
        text += f"Требования\n{readme.read_text()}\n"
        state = project.common / f"{meta['parent']}-requirements.json"
        if state.exists():
            version = json.loads(state.read_text())["reviewed"]
            for name, expected in version["documents"].items():
                if content(tree / name) != expected:
                    raise ValueError(f"{name}: требования в дереве изменены")
                if name != meta["readme"]:
                    text += f"\n{name}\n{expected}\n"
        if rules.exists():
            text += f"Правила проекта\n{rules.read_text()}\n"
        text += f"{body}\n{schema}\n"
    if step == "code":
        plan = readme.parent / "build" / meta["story_id"] / "plan.md"
        if plan.resolve() != plan or not plan.is_file():
            raise ValueError(f"Нет плана истории: {plan}")
        text += f"План истории: {plan}\n"
    return path, text


def start(
    project: Project, ticket: str, meta: dict[str, str], approved: tuple[str, bytes] | None
) -> dict[str, str]:
    last = latest(project, ticket)
    step = meta["step"]
    active = last.get("event") in ("start", "claude", "codex")
    if last and ((last["step"] == step) != active):
        raise ValueError("Карточка расходится с журналом попыток")
    run = last["run_id"] if active else secrets.token_hex(6)
    tree = workspace(project, ticket, create=not last, approved=approved)
    path, text = document(project, ticket, meta, run, tree)
    if not active:
        path.parent.mkdir(parents=True, exist_ok=True)
        publish(path, text)
    if path.read_text() != text:
        raise ValueError("Бриф изменён")
    if not active:
        event(project, ticket, step, run, "start")
    return dict(id=ticket, step=step, run_id=run, brief=str(path))


def require_start(project: Project, ticket: str, step: str, run: str) -> None:
    last = latest(project, ticket)
    if (
        not step
        or last.get("event") != "start"
        or last["step"] != step
        or last.get("run_id") != run
    ):
        raise ValueError(f"{ticket}: нет открытой попытки {run} шага {step}")


def review_materials(project: Project, tree: Path, base: str, sha: str, green: str) -> str:
    report = content(project.board.parent / f".runs/results/{green}/run.md")
    if not report:
        raise ValueError("Нет отчёта fast")
    diff = git(tree, "diff", "--binary", f"{base}...{sha}")
    return f"\nБаза {base}\nВершина {sha}\n{diff}\n\nОтчёт fast\n{report}"


def feedback(project: Project, note: dict[str, str]) -> str:
    if not note:
        return ""
    report = project.board.parent / note["report"]
    text = content(report)
    if not text or sha256(text.encode()).hexdigest() != note["digest"]:
        raise ValueError("Изменился отчёт замечания")
    return (
        f"\nОбязательное замечание {note['step']} {note['run_id']} на {note['sha']}: "
        f"{note['why']}\nОтчёт: {report}\n"
    )
