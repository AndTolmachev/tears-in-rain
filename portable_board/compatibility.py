"""Допуск набора по снимку координатора без изменения репозиториев."""

import hashlib
import json
import re
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

from project import Project, is_object, replace
from stack_report import is_array

Record = dict[str, Any]
VERSIONS = ("ticket", "requirements_version", "rules_version")


def required(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def public_text(value: Any) -> str:
    text = required(value)
    if len(text) > 240 or not text.isprintable() or "/" in text or "\\" in text:
        raise ValueError
    return text


def validate(member: Record) -> None:
    public_text(member["repository"])
    for key in ("component", "settings_version", "contract"):
        required(member[key])
    for key in ("base_sha", "candidate_sha", "tree_sha"):
        if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", member[key]):
            raise ValueError
    if member["role"] not in ("change", "check") or (
        member["role"] == "check" and member["base_sha"] != member["candidate_sha"]
    ):
        raise ValueError
    if not is_object(member["test_id"]) or not is_object(member["commands"]):
        raise ValueError


def revision(member: Record) -> Record:
    return {key: member[key] for key in ("repository", "candidate_sha")}


def problem(code: str, members: list[Record], reason: str, action: str) -> Record:
    return dict(
        code=code,
        repositories=[m["repository"] for m in members],
        revisions=[m["candidate_sha"] for m in members],
        reason=reason,
        next_action=action,
    )


def matches(actual: Record, expected: Record, old: bool) -> bool:
    if not old:
        return actual == expected
    # Дерево и контракт старого клиента относятся к базе, а не к новой ветке.
    validate(actual)
    base = expected.copy()
    tree = base.pop("base_tree_sha", None)
    contract = base.pop("base_contract", None)
    return actual == {
        **base,
        "candidate_sha": expected["base_sha"],
        "tree_sha": tree,
        "contract": contract,
    }


def check(
    data: Record, result: Record, mode: str, members: list[Record], old: bool = False
) -> None:
    test = required(members[0]["test_id"][mode])
    targets = [revision(m) for m in members]
    if old:
        targets[-1]["candidate_sha"] = members[-1]["base_sha"]
    # Снимок хранит попытки в порядке записи. Не откатываемся к прошлому успеху.
    for report in reversed(data["reports"]):
        if report["mode"] != mode or any(report[k] != data[k] for k in VERSIONS):
            continue
        if mode == "joint" and report["set_id"] != result["set_id"]:
            continue
        actual = {m["repository"]: m for m in report["members"]}
        if len(actual) != len(report["members"]):
            raise ValueError
        if len(actual) != len(members) or not all(
            m["repository"] in actual
            and matches(actual[m["repository"]], m, old and m is members[-1])
            for m in members
        ):
            continue
        success = report["test_id"] == test and report["success"] is True
        if mode == "review":
            success = (
                success
                and report["approved"] is True
                and required(report["author"]).strip() != required(report["reviewer"]).strip()
            )
        else:
            success = (
                success
                and report["commands_ok"] is True
                and type(report["tests_run"]) is int
                and report["tests_run"] > 0
            )
        summary = public_text(report["summary"])
        checked_at = public_text(report["checked_at"])
        datetime.fromisoformat(checked_at)
        result["reports"].append(
            dict(
                mode=mode,
                members=targets,
                run=public_text(report["run"]),
                checked_at=checked_at,
                success=success,
                summary=summary,
            )
        )
        if success:
            return
        if mode == "full":
            failure = problem(
                "failed_full", targets, summary, "Исправьте ошибку и повторите полную проверку."
            )
        elif mode == "review":
            failure = problem(
                "missing_review", targets, "Нет независимого одобрения", "Повторите ревью."
            )
        else:
            failure = problem(
                "incompatible",
                targets,
                summary,
                f"Сохраните совместимость для {targets[-1]['repository']} ({summary}), "
                "обновите клиента и только затем удалите поле."
                if old
                else "Исправьте несовместимость и повторите совместную проверку.",
            )
        result["issues"].append(failure)
        return
    code = "missing_" + (mode if mode in ("full", "review") else "combination")
    result["issues"].append(problem(code, targets, "Нет актуального отчёта", f"Выполните {mode}."))


def evaluate(snapshot: Record) -> Record:
    """Вернуть порядок, актуальные подтверждения и причины запрета поставки."""
    try:
        return assess(snapshot)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return dict(
            set_id="",
            admitted=False,
            order=[],
            reports=[],
            issues=[
                problem("invalid_input", [], "Некорректный снимок", "Проверьте состав и отчёты.")
            ],
        )


def assess(data: Record) -> Record:
    inputs: Record = {k: required(data[k]) for k in VERSIONS}
    if not all(is_array(data[k]) for k in ("members", "dependencies", "reports")):
        raise ValueError
    members: dict[str, Record] = {}
    for member in data["members"]:
        validate(member)
        if member["role"] == "change":
            commands = member["commands"]["full"]
            if not is_array(commands) or not commands or not all(required(arg) for arg in commands):
                raise ValueError
        name = member["repository"]
        if name in members:
            raise ValueError
        members[name] = member
    graph: dict[str, set[str]] = {n: set() for n, m in members.items() if m["role"] == "change"}
    if not graph:
        raise ValueError
    edges: set[tuple[str, str]] = set()
    for edge in data["dependencies"]:
        if not is_array(edge):
            raise ValueError
        source, client = edge
        if source not in members or client not in members or (source, client) in edges:
            raise ValueError
        edges.add((source, client))
        if source in graph and client in graph:
            graph[client].add(source)
    inputs.update(members=data["members"], dependencies=sorted(data["dependencies"]))
    digest = hashlib.sha256(
        json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    result: Record = dict(set_id=digest, admitted=False, order=[], reports=[], issues=[])
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        path: list[str] = exc.args[1][:-1]
        start = path.index(min(path))
        cycle = path[start:] + path[:start]
        result["issues"].append(
            problem(
                "cycle",
                [members[n] for n in cycle + [cycle[0]]],
                "Цикл зависимостей",
                "Разбейте изменение на совместимые этапы.",
            )
        )
        return result
    ordered: list[Record] = []
    while graph:
        name = next(n for n, deps in graph.items() if deps.isdisjoint(graph))
        del graph[name]
        ordered.append(members[name])
        for mode in ("review", "full"):
            check(data, result, mode, [members[name]])
        for source, client in data["dependencies"]:
            if graph and name in (source, client):
                check(
                    data,
                    result,
                    "intermediate",
                    [members[source], members[client]],
                    old=client in graph,
                )
    result["order"] = [revision(m) for m in ordered]
    check(data, result, "joint", ordered + [m for m in members.values() if m["role"] == "check"])
    result["admitted"] = not result["issues"]
    return result


def snapshot_path(project: Project, ticket: str) -> Path:
    if not project.valid_id(ticket):
        raise ValueError("Неверный номер истории")
    path = project.board.parent
    for part in (".runs", "compatibility", ticket, "current.json"):
        path /= part
        if path.is_symlink() or (part != "current.json" and path.exists() and not path.is_dir()):
            raise ValueError("Ссылка в пути снимка")
    return path


def publish_snapshot(project: Project, ticket: str, snapshot: Record) -> None:
    """Вызывающий удерживает locked(project) до замены снимка."""
    path = snapshot_path(project, ticket)
    if snapshot["ticket"] != ticket:
        raise ValueError("Чужая история")
    path.parent.mkdir(parents=True, exist_ok=True)
    replace(path, json.dumps(snapshot, ensure_ascii=False, allow_nan=False))


def read_compatibility(project: Project, ticket: str) -> Record | None:
    """Старый профиль без снимка сохраняет прежнюю карточку."""
    try:
        path = snapshot_path(project, ticket)
        if not path.exists():
            return None
        if not path.is_file():
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        if is_object(data) and data.get("ticket") == ticket:
            return evaluate(data)
    except (OSError, ValueError, RecursionError):
        pass
    return evaluate({})
