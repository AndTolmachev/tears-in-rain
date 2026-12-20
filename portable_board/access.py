"""Запрос чтения отдельной копии. Профиль продукта остаётся неизменным."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from project import Project, environment, git, is_object, replace

Data = dict[str, Any]


def binding_path(product: str) -> Path:
    key = hashlib.sha256(product.encode()).hexdigest()
    return Path.home().resolve() / ".portable-board" / (key + ".json")


def remote(*args: str) -> bytes:
    result = subprocess.run(
        ["git", *args],
        cwd=Path.home(),
        env=environment()
        | {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "https",
            "GIT_ASKPASS": "/usr/bin/false",
            "GCM_INTERACTIVE": "never",
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=120,
    )
    return result.stdout if result.returncode == 0 else b""


def validate(spec: Data, project: Project, protected: tuple[Path, ...]) -> None:
    if (
        set(spec) - {"action", "request", "name", "id", "account", "url", "destination", "ticket"}
        or spec["name"] != project.name
        or not all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", spec[k]) for k in ("id", "account"))
        or not re.fullmatch(
            r"https://[a-zA-Z0-9.-]+(?:/[a-zA-Z0-9_-][a-zA-Z0-9._-]*)+", spec["url"]
        )
    ):
        raise ValueError
    validate_destination(spec, protected)


def validate_destination(spec: Data, protected: tuple[Path, ...]) -> None:
    dest = Path(spec["destination"])
    if (
        not dest.is_absolute()
        or dest.resolve() != dest
        or dest.is_symlink()
        or dest.exists()
        or not dest.parent.is_dir()
        or not os.access(dest.parent, os.W_OK | os.X_OK)
        or any(dest.is_relative_to(p) or p.is_relative_to(dest) for p in protected)
    ):
        raise ValueError


def receive(
    path: Path,
    store: Data,
    entry: Data,
    fingerprint: str,
    protected: tuple[Path, ...],
    head: str = "",
) -> None:
    target = entry["spec"]
    dest = Path(target["destination"])
    url = target["url"]
    if head:
        validate_destination(target, protected)
        dest.mkdir(mode=0o700)
        info = dest.stat()
        entry["intent"] = dict(
            fingerprint=fingerprint, head=head, device=info.st_dev, inode=info.st_ino
        )
        replace(path, json.dumps(store))
        remote("clone", "--branch", "main", "--", url, str(dest))

    intent = entry["intent"]
    info = dest.stat()
    if (
        intent["fingerprint"] != fingerprint
        or dest.resolve() != dest
        or (info.st_dev, info.st_ino) != (intent["device"], intent["inode"])
        or not (dest / ".git").is_dir()
        or (dest / ".git").is_symlink()
        or git(dest, "remote", "get-url", "origin") != url
        or git(dest, "symbolic-ref", "HEAD") != "refs/heads/main"
        or git(dest, "rev-parse", "HEAD") != intent["head"]
        or git(dest, "status", "--porcelain")
    ):
        raise ValueError
    del entry["intent"]


def inspect_access(path: Path, project: Project, data: Data, protected: tuple[Path, ...]) -> Data:
    """Вызывается под блокировкой привязки продукта."""
    spec = data["access"]
    if not is_object(spec) or not re.fullmatch(r"[a-zA-Z0-9._-]+", spec["request"]):
        raise ValueError
    request, action, turn = spec["request"], spec["action"], data["request_id"]
    store: Data = json.loads(path.read_text()) if path.exists() else {"requests": {}, "turns": {}}
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    turns = store["turns"]
    if turn in turns:
        if turns[turn]["fingerprint"] != fingerprint:
            raise ValueError
        if "reply" in turns[turn]:
            return turns[turn]["reply"]
    requests = store["requests"]
    if action == "check":
        if request in requests:
            raise ValueError
        validate(spec, project, protected)
        requests[request] = {"spec": spec, "state": "waiting"}
    elif (
        action not in ("ready", "cancel")
        or set(spec) - {"action", "request", "copy_allowed"}
        or (
            "copy_allowed" in spec and (action != "ready" or type(spec["copy_allowed"]) is not bool)
        )
    ):
        raise ValueError
    entry = requests[request]
    if entry["state"] != "waiting":
        raise ValueError
    target = entry["spec"]
    member, url = target["id"], target["url"]
    outcome = "denied"
    state = "waiting"
    reason = hint = ""
    head = ""
    if "intent" in entry:
        if entry["intent"]["fingerprint"] != fingerprint:
            raise ValueError
    elif action == "cancel":
        state = "cancelled"
        reason = f"Запрос чтения {member} отменён."
        hint = "Продолжайте работу с API."
    else:
        refs = remote("ls-remote", "--exit-code", "--", url, "refs/heads/main")
        if not re.fullmatch(rb"[0-9a-f]{40,64}\trefs/heads/main\n", refs):
            reason = f"{project.name}. API подключён. Проверка чтения {member} не прошла."
            hint = (
                f"Войдите через доверенный интерфейс Git. В настройках доступа {member} "
                f"разрешите {target['account']} только чтение для получения копии. "
                f"Поможет администратор {member}. Ответьте «Готово» или «Отмена»."
            )
        elif spec.get("copy_allowed"):
            head = refs.split()[0].decode()
        else:
            outcome = "read"
            reason = f"Чтение {member} подтверждено."
            hint = (
                f"Разрешаете получить копию {url} в {target['destination']}? Для отказа — «Отмена»."
            )
    if head or "intent" in entry:
        # receive сохраняет резерв хода вместе с намерением до запуска clone.
        turns[turn] = dict(fingerprint=fingerprint)
        try:
            receive(path, store, entry, fingerprint, protected, head)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return dict(
                state="waiting",
                resource=member,
                link=url,
                push_allowed=False,
                reason=f"Не удалось подтвердить копию {member}.",
                next_step="Проверьте папку назначения, origin и main. Повторите тот же ход.",
            )
        state = "copied"
        reason = f"Чтение {member} подтверждено, копия получена."
        hint = "Проверьте копию. Отправка изменений не разрешена."
    result = dict(
        state=state, resource=member, link=url, reason=reason, next_step=hint, push_allowed=False
    )
    entry["outcome"] = outcome if state == "waiting" else state
    entry["state"] = state
    turns[turn] = dict(fingerprint=fingerprint, reply=result)
    replace(path, json.dumps(store))
    return result


def repository_results(root: Path, ticket: str) -> str:
    """Для карточки используем только идентификатор и фиксированные исходы."""
    outcomes = {
        "denied": "чтение не подтверждено",
        "read": "чтение подтверждено, ожидается согласие на копию",
        "cancelled": "запрос чтения отменён",
        "copied": "чтение подтверждено, копия получена",
    }
    try:
        profile = root / "board/project.json"
        if profile.resolve() != profile:
            return ""
        config = json.loads(profile.read_text())
        record = binding_path(config["product"])
        path = record.with_suffix(".access")
        if not path.is_file() or path.resolve() != path or record.resolve() != record:
            return ""
        owner = record.parent.stat()
        if owner.st_uid != os.getuid() or owner.st_mode & 0o077:
            return ""
        plan = json.loads(record.read_text())["plan"]
        if (
            plan["management_root"] != str(root)
            or config["generation"] != 1
            or any(plan[k] != config[k] for k in ("product", "revision", "prefix", "name"))
        ):
            return ""
        rows: list[str] = []
        for entry in json.loads(path.read_text())["requests"].values():
            spec = entry["spec"]
            member = spec["id"]
            if spec.get("ticket") == ticket and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", member):
                outcome = (
                    "результат копирования требует проверки"
                    if "intent" in entry
                    else outcomes[entry["outcome"]]
                )
                rows.append(f"- {member} — {outcome}")
        return "\n".join(rows)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return ""
