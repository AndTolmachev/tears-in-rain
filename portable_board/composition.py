"""Явные изменения состава действующей локальной доски."""

import fcntl
import json
import os
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

from access import binding_path
from bootstrap import directory, save_binding, separate
from cards import fields, is_story
from project import PACKAGE, Project, git, load, locked, replace
from set_delivery import ERRORS, digest, main_repository, require, snapshot, target

Data = dict[str, Any]


def result(state: str, step: str, **fields: Any) -> Data:
    return dict(state=state, next_step=step, **fields)


def identifier(value: str) -> str:
    require(re.fullmatch(r"[\w.-]+", value) and value not in (".", ".."))
    return value


def inspect_package(root: Path, active: list[Data]) -> Data:
    path = root / "package.json"
    require(not path.is_symlink())
    package: Data = json.loads(path.read_text()) if path.exists() else {}
    scripts = package.get("scripts", {})
    deps = package.get("dependencies", {})
    typescript = "typescript" in deps or "typescript" in package.get("devDependencies", {})
    relation = next((p["id"] for p in active if p["id"] in deps), "unknown")
    return dict(
        language="TypeScript" if typescript else "unknown",
        build=scripts.get("build", ""),
        test=scripts.get("test", ""),
        relation=relation,
        evidence=dict(
            language="package.json dependencies/devDependencies",
            build="package.json scripts.build",
            test="package.json scripts.test",
            relation="package.json dependencies",
            branch="Git HEAD",
            remote="delivery.remote",
            push="delivery.remote и delivery.branch, отдельное согласие на запись",
            common_stage="delivery.common_stage",
        ),
    )


def add(plan: Data, spec: Data, owners: list[Data]) -> Data | None:
    seen = {p["common"]: p["id"] for p in owners}
    matches: set[str] = set()
    proposed: list[Data] = []
    items: list[Data] = spec["participants"]
    require(items and isinstance(spec["participants"], list))
    for item in items:
        key = identifier(item["id"])
        root = directory(item["root"])
        require(Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root)
        common = Path(
            git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        ).resolve()
        for path in (root, common):
            for protected in (PACKAGE.parent, binding_path("owner").parent):
                separate(path, protected)
        if str(common) in seen:
            matches.add(seen[str(common)])
        elif key in seen.values():
            matches.add(key)
        else:
            seen[str(common)] = key
            proposed.append(dict(id=key, root=str(root), common=str(common)))
    if matches:
        return result(
            "clarify", "Уточните, какой репозиторий использовать", matches=sorted(matches)
        )
    for owner in proposed:
        root = Path(owner["root"])
        branch = git(root, "symbolic-ref", "--short", "HEAD")
        if branch != "main":
            return result("clarify", f"Уточните ветку {branch}, нужна main")
        delivery = spec["delivery"]
        remote = identifier(delivery["remote"])
        require(
            not remote.startswith("-")
            and delivery["branch"] == branch
            and type(delivery["common_stage"]) is bool
        )
        urls = git(root, "remote", "get-url", "--push", "--all", remote).splitlines()
        require(len(urls) == 1)
        owner.update(url=urls[0], head=git(root, "rev-parse", "HEAD"))
        row = dict(
            id=owner["id"],
            component=".",
            branch=branch,
            remote=remote,
            destination=digest(urls[0]),
            push="manual",
            stage=False,
        )
        row.update(inspect_package(root, plan["participants"]))
        plan["participants"].append(row)
        plan["common_stage"] = delivery["common_stage"]
        owners.append(owner)
    return None


def changed() -> Data:
    return result("changed", "Согласуйте актуальный состав заново")


def finish(path: Path, record: Path, saved: Data, profile: Data) -> Data:
    intent = saved["intent"]
    if profile == intent["before"]:
        replace(path, json.dumps(intent["after"], ensure_ascii=False, indent=2) + "\n")
    elif profile != intent["after"]:
        return changed()
    saved.pop("intent")
    replace(record, json.dumps(saved))
    return intent["answer"]


def ticket_meta(project: Project, ticket: str) -> dict[str, str]:
    require(project.valid_id(ticket))
    path = project.board / "tickets" / f"{ticket}.md"
    require(path.resolve() == path)
    meta = fields(path)[0]
    require(is_story(meta))
    return meta


def check_write(saved: Data, active: list[Data], spec: Data) -> Data:
    remote = identifier(spec["remote"])
    for index, row in enumerate(active):
        if row["id"] != spec["id"]:
            continue
        try:
            require(row["remote"] == remote and row["branch"] == spec["branch"])
            target(saved, row, index, write=True)
        except ERRORS:
            break
        return result("allowed", "Назначение согласовано")
    return result("denied", f"Получите новое согласие на запись в {remote}")


def delivery_rows(meta: dict[str, str], ticket: str, product: str) -> list[Data]:
    if not meta.get("set_delivery"):
        return []
    admission = json.loads(meta["set_admission"])
    require(admission["product"] == product and admission["ticket"] == ticket)
    return snapshot(admission, meta["set_delivery"])["participants"]


def pending(project: Project, saved: Data) -> list[Data]:
    outstanding: list[Data] = []
    for obligation in saved.get("obligations", []):
        ticket = obligation["ticket"]
        rows = delivery_rows(ticket_meta(project, ticket), ticket, saved["plan"]["product"])
        row = obligation["row"]
        if any(
            r.get("send_id") == row["send_id"]
            and r["status"] in ("confirmed", "rejected")
            and r["destination"] == row["destination"]
            and r["main_sha"] == row["main_sha"]
            for r in rows
        ):
            continue
        outstanding.append({k: row[k] for k in ("id", "remote", "branch", "status")})
    return outstanding


def change(project: Project, record: Path, saved: Data, operation: str, data: Data) -> Data:
    path = project.board / "project.json"
    profile = json.loads(path.read_text())
    require(
        profile.get("product", data["product"]) == data["product"]
        and profile["revision"] == data["revision"]
    )
    spec = data["composition"]
    action = spec["action"]
    key = operation + ":" + data["request_id"]
    requests = saved.setdefault("composition_requests", {})
    previous = requests.get(key)
    if previous and previous["data"] != data:
        return changed()
    if "intent" in saved:
        intent = saved["intent"]
        if intent["key"] != key:
            return changed()
        if operation != "confirm" or profile != intent["before"]:
            return finish(path, record, saved, profile)
        # Профиль ещё не заменён. Вернуть исходный состав и пройти обычную
        # сверку предложения, чтобы при changed можно было согласовать новое.
        saved.pop("intent")
        requests.pop(key)
        if "original_plan" in intent:
            saved["plan"] = intent["original_plan"]
            saved["confirmed"] = intent["confirmed"]
        else:
            # Старые намерения хранили только целевой состав. add дописывает в конец.
            count = len(profile.get("participants", [])) or 1
            saved["plan"].update(
                participants=saved["plan"]["participants"][:count],
                generation=profile.get("generation", 0),
                common_stage=profile.get("common_stage", False),
            )
        replace(record, json.dumps(saved))
        previous = None
    if previous:
        return previous["answer"]
    generation = profile.get("generation", 0)
    if generation != data["expected_generation"]:
        return changed()
    initial = dict(id=identifier(data["product"]), component=".", branch="main")
    active: list[Data] = profile.get("participants") or [initial]
    owners = saved["plan"]["participants"].copy()
    require([o["id"] for o in owners] == [p["id"] for p in active])
    current: Data = dict(participants=active, common_stage=profile.get("common_stage", False))
    plan = deepcopy(current)
    if operation == "inspect" and action == "write":
        return check_write(saved, active, spec)
    if operation == "inspect" and action == "status":
        return result(
            "current",
            "Проверьте обязательства поставки",
            current=current,
            pending=pending(project, saved),
        )
    if operation == "disconnect" and action == "revoke":
        name = spec["id"]
        index = [p["id"] for p in active].index(name)
        require(index > 0)
        owner = owners.pop(index)
        plan["participants"].pop(index)
        saved["permissions"].pop(name, None)
        ticket_meta(project, spec["ticket"])
        obligations = saved.setdefault("obligations", [])
        known = {(o["ticket"], o["row"]["send_id"]) for o in obligations}
        for card in sorted((project.board / "tickets").glob(f"{project.prefix}-*.md")):
            ticket = card.stem
            if not project.valid_id(ticket):
                continue
            require(card.resolve() == card)
            meta = fields(card)[0]
            if not is_story(meta):
                continue
            for row in delivery_rows(meta, ticket, data["product"]):
                if row["id"] != name or row["status"] != "pending":
                    continue
                if (ticket, row["send_id"]) not in known:
                    obligations.append(dict(ticket=ticket, row=row, owner=owner))
        answer = result(
            "disconnected",
            "Сверьте начатые отправки",
            pending=pending(project, saved),
            generation=generation + 1,
        )
        return apply_plan(path, record, saved, profile, plan, owners, key, data, answer)
    if operation == "inspect" and action == "discover":
        ticket_meta(project, spec["ticket"])
        name = identifier(spec["id"])
        require(all(p["id"] != name for p in active))
        return result("connect", f"Предлагаю подключить {name} к продукту")
    require(operation in ("propose", "confirm"))
    proposals = saved.setdefault("proposals", {})
    request = data.copy()
    consent = request.pop("consent", False)
    request_id = data["request_id"]
    if operation == "confirm" and (
        consent is not True or proposals.get(request_id, {}).get("data") != request
    ):
        return changed()
    if action == "add":
        try:
            question = add(plan, spec, owners)
        except ERRORS:
            if operation == "confirm":
                return changed()
            raise
        if question:
            return question if operation == "propose" else changed()
    elif action == "settings":
        (row,) = [p for p in plan["participants"] if p["id"] == spec["id"]]
        require(
            isinstance(spec["test"], str)
            and spec["test"].strip()
            and type(spec["common_stage"]) is bool
        )
        row["test"] = spec["test"]
        row.setdefault("evidence", {}).update(test="владелец", common_stage="владелец")
        plan["common_stage"] = spec["common_stage"]
    else:
        raise ValueError
    # Между показом и согласием могли смениться копия, коммит или получатель.
    heads: list[str] = []
    try:
        for owner in saved["plan"]["participants"]:
            root = Path(owner["root"])
            require(root.resolve() == root and main_repository(root) == Path(owner["common"]))
            heads.append(git(root, "rev-parse", "HEAD"))
            if "url" in owner:
                remote = next(p["remote"] for p in active if p["id"] == owner["id"])
                require(
                    git(root, "remote", "get-url", "--push", "--all", remote).splitlines()
                    == [owner["url"]]
                )
    except ERRORS:
        return changed()
    proposal = dict(data=request, profile=profile, plan=plan, owners=owners, heads=heads)
    if operation == "propose":
        if proposals.setdefault(request_id, proposal) != proposal:
            return changed()
        replace(record, json.dumps(saved))
        return result("plan", "Подтвердите состав и настройки", plan=plan, current=current)
    if proposals.get(request_id) != proposal:
        return changed()
    for added in owners[len(active) :]:
        saved["permissions"].pop(added["id"], None)
    answer = result("applied", "Откройте прежнюю доску", generation=generation + 1, plan=plan)
    return apply_plan(path, record, saved, profile, plan, owners, key, data, answer)


def apply_plan(
    path: Path,
    record: Path,
    saved: Data,
    profile: Data,
    plan: Data,
    owners: list[Data],
    key: str,
    data: Data,
    answer: Data,
) -> Data:
    generation = data["expected_generation"] + 1
    updated = profile | plan | dict(format=1, product=data["product"], generation=generation)
    updated.setdefault("storage", "local")
    saved["intent"] = dict(key=key, before=profile, after=updated, answer=answer)
    if key.startswith("confirm:"):
        saved["intent"].update(
            original_plan=saved["plan"].copy(), confirmed=saved.get("confirmed", False)
        )
    saved["plan"].update(
        generation=generation, participants=owners, common_stage=plan["common_stage"]
    )
    saved["confirmed"] = True
    saved["composition_requests"][key] = dict(data=data, answer=answer)
    save_binding(record, saved)
    return finish(path, record, saved, profile)


def turn(root: Path, common: Path, installation: Path, operation: str, data: Data) -> Data:
    project = load(root)
    require(common == root / ".git" and project.revision == data["revision"])
    record = binding_path(data["product"])
    owner = record.parent
    for protected in (root, common, PACKAGE.parent, installation):
        separate(owner, protected)
    owner.mkdir(mode=0o700, exist_ok=True)
    require(
        not owner.is_symlink()
        and owner.stat().st_uid == os.getuid()
        and not owner.stat().st_mode & 0o077
    )
    lock = record.with_suffix(".lock")
    require(not lock.is_symlink() and not record.is_symlink())
    context = dict(
        root=str(root),
        common=str(common),
        installation=str(installation),
        management_common=str(common),
    )
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if record.exists():
            saved = json.loads(record.read_text())
            require(all(saved[k] == v for k, v in context.items()))
        elif project.repository_count or operation != "propose":
            return dict(
                resource=project.board,
                **result("denied", "Пройдите авторизацию владельца повторно"),
            )
        else:
            saved = dict(
                context,
                plan=dict(
                    product=data["product"],
                    revision=data["revision"],
                    management_root=str(root),
                    code="read",
                    participants=[dict(id=data["product"], root=str(root), common=str(common))],
                ),
                permissions={},
            )
        with locked(project):
            return dict(resource=project.board, **change(project, record, saved, operation, data))
