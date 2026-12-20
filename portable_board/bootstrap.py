"""Локальное подключение продукта по заявке из чата."""

import fcntl
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import storage
from access import binding_path, inspect_access
from cards import fields, is_story
from project import PACKAGE, Project, check_install, git, is_object, load, prepare, replace

Data = dict[str, Any]


def reply(state: str, resource: Path, next_step: str, reason: str = "", **fields: Any) -> None:
    result = dict(state=state, resource=str(resource), next=next_step, reason=reason, link=None)
    print(json.dumps(result | fields, ensure_ascii=False), flush=True)


def repository(root: Path) -> Path:
    if (
        not os.access(root, os.R_OK | os.X_OK)
        or Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root
        or git(root, "symbolic-ref", "HEAD") != "refs/heads/main"
    ):
        raise ValueError
    return Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def directory(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_dir():
        raise ValueError
    return path.resolve(strict=True)


def separate(left: Path, right: Path) -> None:
    if left.is_relative_to(right) or right.is_relative_to(left):
        raise ValueError


def roots(binding: Data) -> tuple[Path, ...]:
    return (
        Path(binding["root"]),
        Path(binding["common"]),
        Path(binding["plan"]["management_root"]),
        Path(binding["management_common"]),
    )


def save_binding(record: Path, binding: Data) -> None:
    """Сверка и резервирование корней атомарны и для разных продуктов."""
    with (record.parent / "roots.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        candidates = roots(binding)
        for path in record.parent.iterdir():
            if path == record or path.suffix != ".json":
                continue
            other = json.loads(path.read_text())
            if not is_object(other):
                raise ValueError
            # План без согласия не занимает копию. Подтверждение уже занимает,
            # даже если процесс ещё не успел создать Git управления.
            if not other.get("confirmed"):
                continue
            for occupied in roots(other):
                for candidate in candidates:
                    separate(candidate, occupied)
        replace(record, json.dumps(binding))


def access_turn(root: Path, common: Path, installation: Path, data: Data) -> Data:
    record = binding_path(data["product"])
    owner = record.parent
    if owner.is_symlink() or owner.stat().st_uid != os.getuid() or owner.stat().st_mode & 0o077:
        raise ValueError
    with record.with_suffix(".lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        binding = json.loads(record.read_text())
        plan = binding["plan"]
        management = Path(plan["management_root"])
        if (
            not binding["head"]
            or binding["root"] != str(root)
            or binding["common"] != str(common)
            or binding["installation"] != str(installation)
            or plan["product"] != data["product"]
            or plan["revision"] != data["revision"]
            or data["expected_generation"] != 1
            or repository(management) != management / ".git"
        ):
            raise ValueError
        project = load(management)
        config = json.loads((project.board / "project.json").read_text())
        if any(config.get(k) != v for k, v in profile(plan).items()):
            raise ValueError
        spec = data["access"]
        if not is_object(spec) or spec.get("id") == plan["participants"][0]["id"]:
            raise ValueError
        if "ticket" in spec:
            ticket = spec["ticket"]
            if not project.valid_id(ticket):
                raise ValueError
            path = project.board / "tickets" / f"{ticket}.md"
            if path.resolve() != path or not is_story(fields(path)[0]):
                raise ValueError
        protected = (*roots(binding), owner, PACKAGE.parent, installation)
        return inspect_access(record.with_suffix(".access"), project, data, protected)


def connect(root: Path, data: Data) -> Project | None:
    operation = data.pop("operation")
    for key in ("product", "request_id", "revision"):
        if not isinstance(data[key], str) or not data[key].strip():
            raise ValueError
    if type(data["expected_generation"]) is not int:
        raise ValueError
    check_install(data["revision"])
    common = repository(root)
    installation = Path(
        git(PACKAGE, "rev-parse", "--path-format=absolute", "--git-common-dir")
    ).resolve()
    for path in (root, common):
        separate(path, PACKAGE.parent)
        separate(path, installation)
    if "composition" in data:
        from composition import turn

        reply(**turn(root, common, installation, operation, data))
        return
    if operation == "inspect" and "access" in data:
        reply(**access_turn(root, common, installation, data))
        return
    board = common.parent / "board"
    if (board / "project.json").exists():
        project = load(root)
        if project.repository_count:
            raise ValueError
        reply(
            "existing",
            board,
            "Откройте прежнюю доску",
            gate=project.gate,
            stage=project.stage,
            autonomous=project.autonomous,
        )
        return
    if operation == "manual":
        reply(
            "question",
            root,
            f"Выберите владельца {data['owner']}, проверьте, свободно ли имя {data['name']}. "
            "Создайте пустой репозиторий Private и пришлите ссылку HTTPS без ключей.",
        )
        return
    if operation == "inspect":
        reply(
            "question",
            root,
            "Какова цель проекта? Предлагаю отдельный приватный Git. "
            "Есть существующий адрес или локальное хранение с риском потери вместе с компьютером.",
        )
        return
    if operation not in ("propose", "confirm"):
        raise ValueError
    management = directory(data["management_root"])
    for path in (root, common, PACKAGE.parent, installation):
        separate(management, path)
    if not os.access(management, os.R_OK | os.W_OK | os.X_OK):
        raise ValueError
    data["management_root"] = str(management)
    participants: list[object] = data["participants"]
    if not isinstance(data.get("participants"), list):
        raise ValueError
    for participant in participants:
        if not is_object(participant) or not isinstance(participant.get("id"), str):
            raise ValueError
        participant["root"] = str(directory(participant["root"]))
    owner = Path.home().resolve() / ".portable-board"
    for path in (root, common, PACKAGE.parent, installation, management):
        separate(owner, path)
    owner.mkdir(mode=0o700, exist_ok=True)
    if owner.is_symlink() or owner.stat().st_uid != os.getuid() or owner.stat().st_mode & 0o077:
        raise ValueError
    record = binding_path(data["product"])
    binding = dict(
        plan=data,
        root=str(root),
        common=str(common),
        installation=str(installation),
        management_common=str(management / ".git"),
    )
    with record.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved: Data = json.loads(record.read_text()) if record.exists() else {}
        remote = data["storage"] == "remote"
        allowed = data.pop("allow_storage", False)
        if remote:
            try:
                target, tip = storage.verify(root, PACKAGE, data["url"])
                if (tip and not saved.get("confirmed")) or (
                    operation == "confirm"
                    and (allowed is not True or saved.get("target") != target)
                ):
                    raise ValueError
                binding["target"] = target
            except (
                OSError,
                ValueError,
                TypeError,
                AttributeError,
                KeyError,
                subprocess.SubprocessError,
            ):
                reply(
                    "error",
                    management,
                    "Укажите другой адрес отдельного пустого приватного репозитория "
                    "с правом записи или выберите локальный режим.",
                    "Получатель или разрешение не прошли проверку",
                )
                raise SystemExit(2) from None
        if operation == "propose" and not saved.get("confirmed"):
            validate(root, management, data)
            save_binding(record, binding)
            reply(
                "plan",
                management,
                f"Подтвердите отправку в {data['url']} при фиксации переходов. "
                "Участники с доступом к репозиторию смогут читать документы. "
                "Код только для чтения."
                if remote
                else "Подтвердите локальное хранение без синхронизации, стейджа и права отправки. "
                "Код только для чтения, запись только в управление.",
                plan=data,
            )
            return
        if not saved:
            raise ValueError
        previous = saved["plan"]
        if any(saved[key] != value for key, value in binding.items()):
            old = {item["id"] for item in previous["participants"]}
            new = {item["id"] for item in data["participants"]}
            reply(
                "changed",
                management,
                "Согласуйте изменения заново",
                "Изменились параметры заявки или привязки Git",
                added=sorted(new - old),
                removed=sorted(old - new),
                fields=sorted(
                    k for k in previous.keys() | data.keys() if previous.get(k) != data.get(k)
                ),
                bindings=[k for k in binding if k != "plan" and saved[k] != binding[k]],
            )
            return
        if operation != "confirm":
            raise ValueError
        intent = binding | {"confirmed": True}
        if not saved.get("confirmed"):
            validate(root, management, data)
            save_binding(record, intent)
            create_management(management, data)
        project, head = recover(management, data)
        if "head" in saved and saved["head"] != head:
            raise ValueError
        if "head" not in saved:
            replace(record, json.dumps(intent | {"head": head}))
        return project


def recover(root: Path, data: Data) -> tuple[Project, str]:
    """Ищем исходную операцию в истории, сохраняя более поздние карточки."""
    if (root / ".git").is_symlink() or repository(root) != root / ".git":
        raise ValueError
    head = git(root, "log", "-1", "--format=%H", "--", "board/bootstrap.json")
    if not head:
        raise ValueError
    project = load(root)
    for name in ("board.json", ".ready", "flow.jsonl", "gates.jsonl"):
        if not (project.board / name).is_file():
            raise ValueError
    for name, expected in (
        ("bootstrap.json", operation_record(data)),
        ("project.json", profile(data)),
    ):
        path = project.board / name
        if (
            path.is_symlink()
            or json.loads(git(root, "show", f"{head}:board/{name}")) != expected
            or json.loads(git(root, "show", f"HEAD:board/{name}")) != expected
            or json.loads(path.read_text()) != expected
        ):
            raise ValueError
    return project, head


def profile(data: Data) -> Data:
    return dict(
        format=1,
        product=data["product"],
        name=data["name"],
        prefix=data["prefix"],
        revision=data["revision"],
        generation=1,
        storage=data["storage"],
        goal=data["goal"],
        participants=[dict(id=data["participants"][0]["id"], branch="main", component=".")],
    )


def operation_record(data: Data) -> Data:
    return dict(
        product=data["product"],
        request_id=data["request_id"],
        generation=1,
        revision=data["revision"],
    )


def create_management(root: Path, data: Data) -> None:
    git(root, "init", "-b", "main", "--template=")
    board = root / "board"
    board.mkdir()
    (board / "project.json").write_text(json.dumps(profile(data), ensure_ascii=False) + "\n")
    (board / "bootstrap.json").write_text(json.dumps(operation_record(data)) + "\n")
    prepare(load(root))
    paths = [
        "board/" + name
        for name in (
            "project.json",
            "bootstrap.json",
            "board.json",
            "flow.jsonl",
            "gates.jsonl",
            ".ready",
        )
    ]
    git(root, "add", "--", *paths)
    git(root, "commit", "-m", "Подключить локальную доску", "--", *paths)


def validate(root: Path, management: Path, data: Data) -> None:
    (participant,) = data["participants"]
    if (
        any(management.iterdir())
        or data["expected_generation"] != 0
        or not re.fullmatch("[A-Z][A-Z0-9]*", data["prefix"])
        or not all(
            isinstance(s, str) and s.strip()
            for s in (data["name"], data["goal"], participant["id"])
        )
        or participant["root"] != str(root)
        or data["storage"] not in ("local", "remote")
        or data["stage"] is not False
        or data["code"] != "read"
        or data["management"] != "write"
    ):
        raise ValueError


def bootstrap(path: Path, serve: Callable[..., None]) -> None:
    try:
        data = json.loads(sys.stdin.readline())
        if not is_object(data):
            raise ValueError
        if data.get("action") == "release" and data.get("confirm") is True:
            from coordinator import release

            project = load(path)
            if json.loads((project.board / "project.json").read_text())["product"] != data[
                "product"
            ] or not release(project):
                raise ValueError
            reply("released", path, "Откройте управление на новой машине")
            return
        if data.get("action") in ("restore", "continue"):
            from recovery import restore

            if data["storage"] == "local":
                reply(
                    "local",
                    path,
                    "Перенесите управление вручную или "
                    "подключите приватное хранение на старой машине",
                )
                return
            restore(directory(str(path)), data, serve)
            return
        project = connect(directory(str(path)), data)
        if project:
            serve(project, 0, True)
    except storage.ERRORS:
        reply(
            "error",
            path,
            "Проверьте параметры заявки, доступ к папкам, ветку main "
            "и чистую установку на указанном SHA",
            "Не удалось проверить локальное подключение",
        )
        raise SystemExit(2) from None
