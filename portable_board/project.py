"""Запуск установленной доски из чистой копии на закреплённой ревизии."""

import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TypeGuard

PACKAGE = Path(__file__).resolve().parent


def environment() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=root,
        env=environment(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise ValueError(f"{root}: {(result.stderr or result.stdout).strip()}")
    return result.stdout.strip()


@dataclass(frozen=True)
class Project:
    common: Path
    name: str
    prefix: str
    gate: tuple[str, ...]
    stage: tuple[str, ...]
    revision: str = ""
    autonomous: bool = False
    storage: str = ""
    repository_count: int = 0

    def valid_id(self, ticket: str) -> bool:
        return bool(re.fullmatch(rf"{self.prefix}-[0-9]+", ticket))

    @property
    def board(self) -> Path:
        return self.common.parent / "board"


def is_object(value: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def valid_items(items: Any) -> bool:
    return all(is_object(item) and item.get("id") and item.get("title") for item in items)


def command(args: list[Any]) -> tuple[str, ...]:
    if not all(isinstance(arg, str) and arg.strip() and "\0" not in arg for arg in args):
        return ()
    return tuple(args)


STEPS = (
    "clarify arch arch-review design design-review story-map req-review test-cases "
    "test-cases-review plan autotests red code green code-review"
).split()


def instruction(step: str) -> tuple[str, str]:
    folder = PACKAGE / "skills" / step
    skill = folder / "SKILL.md"
    result = folder / "result.json"
    for path in (skill, result):
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"{step}: нет файла {path}")
    body = skill.read_text(encoding="utf-8")
    schema = result.read_text(encoding="utf-8")
    try:
        data = json.loads(schema)
    except ValueError as exc:
        raise ValueError(f"{result}: {exc}") from exc
    if not body.strip() or not is_object(data) or data.get("type") != "object":
        raise ValueError(f"{folder}: нужна инструкция и схема результата")
    for link in re.findall(r"\]\(([^)]+)\)", body):
        target = (folder / link).resolve()
        if not target.is_relative_to(PACKAGE) or not target.is_file():
            raise ValueError(f"{skill}: недоступна ссылка {link}")
    return body, schema


def load(path: Path, *, queue: bool = False, recover_update: bool = False) -> Project:
    common = Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if recover_update and (common / "update.json").exists():
        from update import recover

        recover(common, queue=queue)
    profile = common.parent / "board/project.json"
    if common.name != ".git" or profile.is_symlink() or profile.parent.is_symlink():
        raise ValueError(f"{profile}: нужен профиль в основной копии проекта")
    try:
        data = json.loads(profile.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{profile}: {exc}") from exc
    if not is_object(data) or not all(
        isinstance(data.get(k), str) and data[k].strip() for k in ("name", "prefix", "revision")
    ):
        raise ValueError(f"{profile}: нужны строки name, prefix и revision")
    if not re.fullmatch("[A-Z][A-Z0-9]*", data["prefix"]) or not re.fullmatch(
        "[a-fA-F0-9]{40}", data["revision"]
    ):
        raise ValueError(f"{profile}: неверный prefix или revision")
    expected = data["revision"].lower()
    check_install(expected, queue=queue)
    gate = command(data["gate"]) if isinstance(data.get("gate"), list) else ()
    if "gate" in data and not gate:
        raise ValueError(f"{profile}: нужен непустой массив непустых строк gate")
    stage = command(data["stage"]) if isinstance(data.get("stage"), list) else ()
    if "stage" in data and not stage:
        raise ValueError(f"{profile}: нужен непустой массив непустых строк stage")
    if queue:
        if data.get("autonomous") is not True or data.get("executor") != "codex":
            raise ValueError(f"{profile}: включите autonomous и выберите Codex")
        if not shutil.which("codex"):
            raise ValueError("Codex недоступен в PATH")
        if not gate or not shutil.which(
            str(common.parent / gate[0]) if "/" in gate[0] else gate[0]
        ):
            raise ValueError(f"{profile}: недоступна команда полного гейта gate")
    participants = data.get("participants", [])
    return Project(
        common,
        data["name"],
        data["prefix"],
        gate,
        stage,
        expected,
        data.get("autonomous") is True,
        data.get("storage", "") if participants else "",
        len(participants),
    )


def publish(path: Path, text: str) -> None:
    """Соседняя жёсткая ссылка публикует целый файл без замены занятого пути."""
    if path.exists():
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8") as tmp:
        tmp.write(text)
        tmp.flush()
        os.link(tmp.name, path)


def journal(path: Path) -> Iterator[tuple[float, dict[str, Any]]]:
    required = ("from", "to") if path.name == "gates.jsonl" else ("step", "event")
    try:
        with path.open(encoding="utf-8") as log:
            for number, line in enumerate(log, 1):
                if not line.strip():
                    continue
                entry = json.loads(line)
                if not is_object(entry) or not all(
                    isinstance(entry.get(k), str) for k in ("at", "ticket", *required)
                ):
                    raise ValueError(f"неверная запись в строке {number}")
                yield datetime.fromisoformat(entry["at"]).timestamp(), entry
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def updating(project: Project) -> bool:
    record = project.common / "update.json"
    return record.exists() and json.loads(record.read_text())["phase"] in ("waiting", "checking")


@contextmanager
def locked(project: Project, *, transition: bool = False) -> Generator[None]:
    with (project.common / "portable-board.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (project.common / "update.json").exists():
            if json.loads((project.common / "update.json").read_text())["phase"] == "checking":
                raise ValueError("Сначала завершите проверку версии доски")
            active = json.loads((project.board / "project.json").read_text())["revision"]
            if active.lower() != project.revision:
                raise ValueError(f"Доска уже на версии {active}")
        recover_changes(project)
        dirty = project.common / "storage-dirty"
        if project.storage == "remote" and dirty.exists():
            # Восстановление возможно и при GET. Сеть здесь не нужна.
            from storage import capture

            capture(project)
            dirty.unlink()
        yield
        changed = project.storage == "remote" and (transition or dirty.exists())
        if changed:
            from storage import capture

            capture(project)
            dirty.unlink(missing_ok=True)
    if changed:
        from storage import sync

        sync(project)


def replace(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", delete=False
    ) as tmp:
        tmp.write(text)
    os.replace(tmp.name, path)


def prepare(project: Project) -> dict[str, Any]:
    board = project.board
    with locked(project):
        tickets = board / "tickets"
        config = board / "board.json"
        ready = board / ".ready"
        logs = [board / "flow.jsonl", board / "gates.jsonl"]
        for path in (tickets, config, *logs, ready, board / "creates.json"):
            if path.is_symlink() or (
                path.exists() and not (path.is_dir() if path == tickets else path.is_file())
            ):
                raise ValueError(f"{path}: несовместимый тип файла")
        if ready.exists() and ready.stat().st_size:
            raise ValueError(f"{ready}: ожидается пустой файл")
        if config.exists():
            try:
                data = json.loads(config.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise ValueError(f"{config}: {exc}") from exc
            if (
                not is_object(data)
                or data.get("prefix") != project.prefix
                or not isinstance(data.get("columns"), list)
                or not data["columns"]
                or not isinstance(data.get("epics"), list)
                or not valid_items(data["columns"])
                or not valid_items(data["epics"])
            ):
                raise ValueError(f"{config}: несовместимая конфигурация")
        else:
            columns = json.loads((PACKAGE / "columns.json").read_text(encoding="utf-8"))
            data = dict(prefix=project.prefix, columns=columns, epics=[])
        for log in logs:
            if log.exists():
                for _ in journal(log):
                    pass
        tickets.mkdir(exist_ok=True)
        publish(config, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        for log in logs:
            publish(log, "")
        publish(ready, "")
        return data | {"name": project.name}


def content(path: Path) -> str | None:
    if path.resolve() != path:
        raise ValueError(f"Недопустимый путь {path}")
    return path.read_bytes().decode() if path.exists() else None


def change(project: Project, writes: dict[Path, str], message: str | None) -> None:
    versions = {str(path): [content(path), target] for path, target in writes.items()}
    replace(
        project.common / "requirements-intent.json",
        json.dumps(dict(versions=versions, message=message), ensure_ascii=False),
    )
    recover_changes(project)


def recover_changes(project: Project) -> None:
    intent = project.common / "requirements-intent.json"
    if not intent.exists():
        return
    record = json.loads(intent.read_text())
    root = project.board.parent
    pending: dict[Path, str] = {}
    tracked: list[str] = []
    for name, (before, after) in record["versions"].items():
        path = Path(name)
        if not path.is_relative_to(root):
            raise ValueError(f"Чужой путь {path}")
        current = content(path)
        if current not in (before, after):
            raise ValueError(f"{path}: несовместимое изменение во время записи")
        if current != after:
            pending[path] = after
        if before != after and (
            path.parent == project.board / "tickets" or path.is_relative_to(root / "docs/epics")
        ):
            tracked.append(str(path.relative_to(root)))
    for path, text in pending.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        replace(path, text)
    if (
        record["message"] is not None
        and tracked
        and git(root, "status", "--porcelain", "--", *tracked)
    ):
        git(root, "add", "--", *tracked)
        git(root, "commit", "-m", record["message"], "--", *tracked)
    if project.storage == "remote":
        (project.common / "storage-dirty").touch()
    intent.unlink()


def push_target(common: Path) -> str:
    """Разрешение владельца на единственный адрес и ветку назначения."""
    permission = common / "push.json"
    root = common.parent.resolve()
    try:
        if permission.is_symlink():
            raise ValueError
        grant = json.loads(permission.read_text())
        if not is_object(grant) or grant.get("project") != str(root):
            raise ValueError
    except FileNotFoundError:
        raise ValueError(
            "Разрешение на отправку отсутствует или отозвано. Проверьте push.json"
        ) from None
    except (OSError, ValueError):
        raise ValueError("Проверьте разрешение на отправку для этого проекта") from None
    url = origin_main(common)
    if url != grant.get("origin"):
        raise ValueError("Адрес origin изменился. Проверьте разрешение на отправку")
    if grant.get("branch") != "main":
        raise ValueError("Проверьте разрешение на отправку в main")
    return url


def origin_main(common: Path) -> str:
    """Единственное назначение Git для сверки уже начатой отправки."""
    root = common.parent.resolve()
    try:
        urls = git(root, "remote", "get-url", "--push", "--all", "origin").splitlines()
        specs = git(root, "config", "--get-regexp", "^remote\\.origin\\.").splitlines()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise ValueError("Проверьте адрес origin и разрешение на отправку") from None
    if len(urls) != 1 or urls[0].startswith("-"):
        raise ValueError("Адрес origin изменился. Проверьте разрешение на отправку")
    refs = [s.partition(" ")[2] for s in specs if s.partition(" ")[0] == "remote.origin.push"]
    destinations = [s.split(":")[-1].removeprefix("refs/heads/") for s in refs] or ["main"]
    if destinations != ["main"]:
        raise ValueError(
            f"Проверьте разрешение на отправку в main, выбрано {', '.join(destinations)}"
        )
    return urls[0]


def check_install(expected: str, *, queue: bool = False) -> None:
    actual = git(PACKAGE, "rev-parse", "HEAD")
    if actual != expected:
        raise ValueError(
            f"{PACKAGE}: Несовпадение ревизии: ожидалась {expected}, установлена {actual}"
        )
    if queue:
        for step in STEPS:
            instruction(step)
    if (
        Path(git(PACKAGE, "rev-parse", "--show-toplevel")) != PACKAGE.parent
        or git(PACKAGE, "branch", "--show-current")
        or git(PACKAGE, "status", "--porcelain", "--untracked-files=all", "--ignored")
    ):
        raise ValueError(f"{PACKAGE}: нужна чистая установка с отсоединённым HEAD")
