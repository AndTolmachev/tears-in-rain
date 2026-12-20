"""Последовательная отправка проверенного набора с проверкой стейджей."""

import fcntl
import json
import os
import re
import secrets
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from bootstrap import separate
from cards import fields
from project import (
    PACKAGE,
    Project,
    change,
    command,
    content,
    environment,
    git,
    locked,
    origin_main,
    updating,
)

if TYPE_CHECKING:
    from . import checks, coordinator, delivery, local_delivery, workflow
else:
    import checks
    import coordinator
    import delivery
    import local_delivery
    import workflow

Data = dict[str, Any]
ERRORS = (ValueError, KeyError, TypeError, AttributeError, OSError, subprocess.TimeoutExpired)


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


def require(condition: object) -> None:
    if not condition:
        raise ValueError("Проверьте допуск набора")


def admission(project: Project, ticket: str, meta: dict[str, str]) -> Data:
    approved = workflow.check_approval(project, ticket, meta)
    coordinator.check_source(project, meta, approved)
    record = json.loads(meta["set_admission"])
    require(
        set(record)
        == {
            "product",
            "generation",
            "ticket",
            "run",
            "requirements",
            "set_id",
            "common",
            "participants",
        }
    )
    rows: list[Data] = record["participants"]
    requirements = sha256(approved[1]).hexdigest()
    keys = ("id", "role", "base_sha", "sha", "tree", "rules")
    identity = [requirements, [[r[k] for k in keys] for r in rows]]
    token = digest(json.dumps(identity, separators=(",", ":")))
    require(rows and len({r["id"] for r in rows}) == len(rows))
    require(
        record["ticket"] == ticket
        and record["requirements"] == requirements
        and record["set_id"] == token
        and record["common"] == dict(status="green", set_id=token)
    )
    for item in [record, *rows]:
        require(re.fullmatch(r"[a-zA-Z0-9_-]+", item["run"]))
    for r in rows:
        require(
            set(r)
            == set(keys) | {"run", "branch", "remote", "destination", "push", "stage", "full"}
        )
        require(
            r["role"] in ("change", "check")
            and r["full"] == "green"
            and r["remote"] == "origin"
            and r["branch"] == "main"
            and (r["role"] == "check" or r["push"] == "required")
            and r["stage"] in ("disabled", "required")
        )
        require(all(re.fullmatch("[0-9a-f]{40}", r[k]) for k in ("base_sha", "sha", "tree")))
        require(
            re.fullmatch(r"[\w.-]+", r["id"])
            and (r["base_sha"] == r["sha"]) == (r["role"] == "check")
        )
    require(any(r["role"] == "change" for r in rows))
    return record


def stage_config(config: Data, owner: Data, key: str) -> Data:
    mode = config[key]
    require(mode in ("disabled", "required") and mode == owner.get(key, "disabled"))
    if mode == "disabled":
        return dict(mode=mode)
    args = config[key + "_command"]
    require(isinstance(args, list))
    require(command(args) and args == owner[key + "_command"])
    return dict(mode=mode, fingerprint=digest(json.dumps(args)))


def prepare_stages(state: Data, saved: Data, raw: str) -> None:
    record = state["admission"]
    identity = [record[k] for k in ("product", "generation", "ticket", "run", "set_id")]
    settings = saved["settings"]
    delivery_id = digest(json.dumps(identity))
    if "settings" not in state:
        require(not raw or all(c["mode"] == "disabled" for c in settings))
        state.update(settings=settings, delivery_id=delivery_id, stages={}, common_stage={})
    require(state["settings"] == settings and state["delivery_id"] == delivery_id)


def accepted(check: Data, expected: Data) -> bool:
    return bool(
        expected
        and check.get("result") == "green"
        and not check.get("stopped")
        and check.get("actual") == expected == check.get("expected")
    )


def record_result(check: Data, actual: Data, result: str, reason: str) -> None:
    now = datetime.now(UTC).isoformat()
    check.update(actual=actual, result=result, reason=reason, checked_at=now)
    if actual == check["expected"] and result in ("red", "green"):
        check["stopped"] = result == "red"
        if result == "red":
            check["failed_at"] = now


def common_result(project: Project, plan: Data, check: Data) -> None:
    expected = check["expected"]
    request = dict(delivery_id=check["delivery_id"], revisions=expected)
    try:
        proc = subprocess.run(
            plan["common_stage_command"],
            cwd=project.board.parent,
            input=json.dumps(request).encode(),
            env=environment(),
            capture_output=True,
            timeout=30,
        )
        require(not proc.returncode)
        data = json.loads(proc.stdout.decode(), object_pairs_hook=workflow.unique_fields)
        require(set(data) == {"delivery_id", "revisions", "result"})
        actual: Data = data["revisions"]
        result = data["result"]
        require(result in ("green", "pending", "red") and isinstance(data["delivery_id"], str))
        require(isinstance(data["revisions"], dict))
        require(
            all(
                re.fullmatch(r"[\w.-]+", k) and re.fullmatch("[0-9a-f]{40}", v)
                for k, v in actual.items()
            )
        )
    except (*ERRORS, RecursionError):
        record_result(check, {}, "unavailable", stage_reason("unavailable"))
        return
    differences: list[str] = []
    if data["delivery_id"] != request["delivery_id"]:
        differences.append("Другая поставка")
    for label, keys in (
        ("Отсутствуют", expected.keys() - actual.keys()),
        ("Лишние", actual.keys() - expected.keys()),
        (
            "Другие ревизии",
            {k for k in actual.keys() & expected.keys() if actual[k] != expected[k]},
        ),
    ):
        if keys:
            differences.append(label + " " + ", ".join(sorted(keys)))
    reason = ", ".join(differences) or stage_reason(result)
    record_result(check, actual, "mismatch" if differences else result, reason)


def poll(project: Project, owner: Data, check: Data) -> None:
    if "delivery_id" in check:
        common_result(project, owner, check)
        return
    key = owner["id"]
    head = check["expected"][key]
    service = replace(
        project, common=Path(owner["root"]) / ".git", stage=tuple(owner["stage_command"])
    )
    sha, result = checks.stage_result(service, head)
    reason = stage_reason(result) if not sha or sha == head else "Другая ревизия"
    record_result(check, {key: sha} if sha else {}, result, reason)


def stage_reason(result: str) -> str:
    return {
        "green": "",
        "pending": "Ожидается результат стейджа",
        "red": "Стейдж не пройден",
        "unavailable": "Стейдж недоступен",
    }[result]


def main_repository(root: Path) -> Path:
    # Корень, общий каталог и ветка из одного снимка Git.
    require(os.access(root, os.R_OK | os.X_OK))
    top, common, ref = git(
        root,
        "rev-parse",
        "--show-toplevel",
        "--path-format=absolute",
        "--git-common-dir",
        "--symbolic-full-name",
        "HEAD",
    ).splitlines()
    require(Path(top).resolve() == root and ref == "refs/heads/main")
    return Path(common).resolve()


def binding(project: Project, record: Data) -> Data:
    profile = json.loads(content(project.board / "project.json") or "{}")
    path = Path.home().resolve() / ".portable-board" / (digest(profile["product"]) + ".json")
    require(path.resolve() == path)
    saved = json.loads(content(path) or "{}")
    plan = saved["plan"]
    control = project.board.parent
    require(
        saved["confirmed"] is True
        and saved["installation"] == str(PACKAGE.parent)
        and saved["management_common"] == str(project.common)
        and main_repository(control) == project.common
        and plan["management_root"] == str(control)
        and profile["revision"] == project.revision == plan["revision"]
        and not project.stage
    )
    for k in ("product", "generation"):
        require(profile[k] == plan[k] == record[k])
    settings = [stage_config(profile, plan, "common_stage")]
    saved["settings"] = settings
    seen = [control, project.common]
    for r, config, owner in zip(
        record["participants"], profile["participants"], plan["participants"], strict=True
    ):
        require(
            all(
                config[k] == r[k]
                for k in ("id", "branch", "remote", "push", "stage", "destination")
            )
        )
        settings.append(stage_config(config, owner, "stage"))
        root = Path(owner["root"])
        common = Path(owner["common"])
        require(
            owner["id"] == r["id"] and root.resolve() == root and main_repository(root) == common
        )
        for other in seen:
            separate(root, other)
            separate(common, other)
        seen.extend([root, common])
    return saved


def target(saved: Data, row: Data, index: int, *, write: bool) -> tuple[Path, str]:
    owner = saved["plan"]["participants"][index]
    root, url = Path(owner["root"]), owner["url"]
    require(owner["id"] == row["id"] and main_repository(root) == Path(owner["common"]))
    require(
        url
        and digest(url) == row["destination"]
        and origin_main(Path(owner["common"])) == url
        and git(root, "remote", "get-url", "--all", "origin").splitlines() == [url]
    )
    if write:
        require(
            row["remote"] == "origin"
            and row["branch"] == "main"
            and saved["plan"]["code"] == "write"
            and saved["permissions"].get(row["id"]) == dict(remote="origin", url=url, branch="main")
        )
    return root, url


def verify(root: Path, row: Data, ticket: str) -> str:
    rules = content(root / ".board/checks.json")
    sha, base = row["sha"], row["base_sha"]
    candidate, tree, head, main_tree = git(
        root,
        "rev-parse",
        f"refs/heads/task/{ticket}",
        sha + "^{tree}",
        "refs/heads/main",
        "refs/heads/main^{tree}",
    ).splitlines()
    require(
        rules
        and digest(rules) == row["rules"]
        and candidate == sha
        and tree == row["tree"]
        and git(root, "merge-base", base, sha) == base
        and not git(root, "status", "--porcelain")
    )
    if row.get("main_sha") or row["status"] == "merging" and head != base:
        require(
            head == checks.merge_result(root, row)
            and head == row.get("main_sha", head)
            and main_tree == row["tree"]
        )
    else:
        require(head == base)
    return head


def snapshot(record: Data, raw: str) -> Data:
    state: Data = (
        json.loads(raw)
        if raw
        else dict(
            version=1,
            admission=record,
            participants=[
                r
                | (
                    dict(status="checked", main_sha=r["sha"])
                    if r["role"] == "check"
                    else dict(status="ready")
                )
                for r in record["participants"]
            ],
        )
    )
    require(state["version"] == 1 and state["admission"] == record)
    open_row = False
    for row, r in zip(state["participants"], record["participants"], strict=True):
        require(all(row[k] == v for k, v in r.items()))
        status = row["status"]
        if r["role"] == "check":
            require(status == "checked" and row["main_sha"] == r["sha"])
            continue
        require(
            status in ("ready", "denied", "merging", "merged", "pending", "confirmed", "rejected")
        )
        if open_row:
            require(status in ("ready", "denied") and not row.get("main_sha"))
        if status in ("merging", "merged", "pending", "confirmed", "rejected") or row.get(
            "main_sha"
        ):
            require(re.fullmatch("[0-9a-f]{24}", row["merge_id"]))
        if status in ("pending", "confirmed", "rejected"):
            require(re.fullmatch("[0-9a-f]{24}", row["send_id"]))
        else:
            require("send_id" not in row)
        if status in ("merged", "pending", "confirmed", "rejected") or row.get("main_sha"):
            require(re.fullmatch("[0-9a-f]{40}", row["main_sha"]))
        if status == "confirmed":
            require(row["confirmed_at"] and row["send_id"])
        open_row = status != "confirmed"
    return state


def save(project: Project, card: Path, meta: dict[str, str], state: Data, reason: str = "") -> None:
    meta.update(set_delivery=json.dumps(state), waiting=reason)
    change(project, {card: workflow.card_text(card, meta)}, f"{card.stem}: поставка набора")


def finish(project: Project, ticket: str, state: Data, queue: coordinator.QueueState) -> str:
    revisions = {r["id"]: r["main_sha"] for r in state["participants"]}
    writes = workflow.merged_cards(project, ticket, "", "", revisions=revisions)
    queue.remove(ticket)
    queue.outcome = dict(id=ticket, state="done", revisions=revisions)
    writes[project.common / "queue.json"] = queue.encode()
    gates = project.board / "gates.jsonl"
    writes[gates] = coordinator.required_content(gates) + coordinator.attempts.line(
        ticket=ticket,
        run=state["admission"]["run"],
        to="done",
        revisions=revisions,
        **{"from": "ready-merge"},
    )
    change(project, writes, f"{ticket}: подтверждена отправка набора")
    return "done"


def another_delivery(project: Project, ticket: str) -> bool:
    # Одна управляющая доска принадлежит одному продукту. Учитываем и паузы.
    for path in (project.board / "tickets").glob("*.md"):
        if path.stem != ticket:
            meta, _ = fields(workflow.ticket_path(project, path.stem))
            if "set_delivery" in meta and meta.get("status") != "done":
                return True
    return False


Reply = tuple[Data, Data, dict[str, str]]


def resume(project: Project, ticket: str) -> str:
    reply = None
    while True:
        with (project.common / "portable-merge.lock").open("a") as lane:
            fcntl.flock(lane, fcntl.LOCK_EX)
            outcome = advance(project, ticket, reply)
        if isinstance(outcome, str):
            return outcome
        owner, reply = outcome
        poll(project, owner, reply[1])


def remote_tip(root: Path, url: str) -> str:
    tip = git(root, "ls-remote", "--exit-code", "--", url, "refs/heads/main")
    require(re.fullmatch(r"[0-9a-f]{40}\trefs/heads/main", tip))
    return tip[:40]


def changed_base(row: Data, rows: list[Data], tip: str) -> str:
    row["observed_base"] = tip
    published = ", ".join(r["id"] for r in rows if r["status"] == "confirmed")
    reason = f"{row['id']}: нужна проверка на новой базе и совместная проверка с {published}"
    row["reason"] = reason
    return reason


class Recheck(ValueError):
    pass


def renew(
    project: Project, ticket: str, meta: dict[str, str], raw: str, previous: Data
) -> tuple[Data, Data]:
    old = admission(project, ticket, meta | {"set_admission": json.dumps(previous["admission"])})
    state = snapshot(old, raw)
    saved = binding(project, old)
    prepare_stages(state, saved, raw)
    require(all(c["mode"] == "disabled" for c in saved["settings"]))
    rows = state["participants"]
    i = next(i for i, row in enumerate(rows) if row.get("observed_base"))
    affected = rows[i]
    require(affected["status"] in ("merging", "merged", "rejected", "ready", "denied"))
    require(any(r["status"] == "confirmed" for r in rows[:i]))
    incoming = json.loads(meta["set_admission"])
    if incoming == old:
        raise Recheck(changed_base(affected, rows, affected["observed_base"]))
    candidate = incoming["participants"][i]
    if candidate.get("full") != "green" or candidate.get("base_sha") != affected["observed_base"]:
        raise Recheck(f"Нужна повторная проверка {affected['id']} на новой базе")
    if incoming.get("common") != dict(status="green", set_id=incoming["set_id"]):
        raise Recheck("Нужна совместная проверка нового набора")
    record = admission(project, ticket, meta)
    require(record["product"] == old["product"] and record["generation"] == old["generation"])
    require(record["run"] != old["run"])
    require(candidate["run"] != affected["run"] and candidate["sha"] != affected["sha"])
    for key in ("id", "role", "branch", "remote", "destination", "push", "stage"):
        require(candidate[key] == affected[key])
    expected = old["participants"].copy()
    expected[i] = candidate
    require(record["participants"] == expected)
    updated = snapshot(record, "")
    prepare_stages(updated, saved, "")
    for j, row in enumerate(rows[:i]):
        if row["status"] == "confirmed":
            root, _ = target(saved, row, j, write=False)
            verify(root, row, ticket)
            updated["participants"][j] = row
    return updated, saved


def advance(project: Project, ticket: str, reply: Reply | None) -> str | tuple[Data, Reply]:
    verified: set[str] = set()
    checked: tuple[Data, int, str] | None = None
    while True:
        prefix: list[tuple[Path, str, str]] = []
        targets: list[tuple[Path, str]] = []
        with locked(project):
            queue = coordinator.read_queue(project)
            if updating(project) or queue.paused or queue.pending_push or queue.merge:
                return "waiting"
            card = checks.story(project, ticket)
            meta, _ = fields(card)
            if meta["status"] == "done":
                return "done"
            if meta["status"] != "ready-merge" or another_delivery(project, ticket):
                return "waiting"
            try:
                require("set_delivery" not in meta or meta["set_delivery"])
                raw = meta.get("set_delivery", "")
                previous = json.loads(raw or "{}")
                renewing = any(r.get("observed_base") for r in previous.get("participants", []))
                if renewing:
                    state, saved = renew(project, ticket, meta, raw, previous)
                    record = state["admission"]
                else:
                    record = admission(project, ticket, meta)
                    state = snapshot(record, raw)
                    saved = binding(project, record)
                if reply and (renewing or reply[0] != saved or reply[2] != meta):
                    return "waiting"
                prepare_stages(state, saved, meta.get("set_delivery", ""))
            except (*ERRORS, IndexError) as exc:
                if reply:
                    return "waiting"
                meta["waiting"] = (
                    str(exc)
                    if isinstance(exc, Recheck)
                    else "Проверьте допуск набора и привязку продукта"
                )
                change(
                    project, {card: workflow.card_text(card, meta)}, f"{ticket}: нет допуска набора"
                )
                return "waiting"
            rows = state["participants"]
            index = next(
                (i for i, r in enumerate(rows) if r["status"] not in ("confirmed", "checked")),
                len(rows),
            )
            # Подтверждение относится только к исходному получателю.
            for i in range(index):
                if rows[i]["role"] == "check":
                    continue
                try:
                    root, url = target(saved, rows[i], i, write=False)
                    if rows[i]["send_id"] not in verified:
                        prefix.append((root, url, rows[i]["main_sha"]))
                except ERRORS:
                    save(
                        project,
                        card,
                        meta,
                        state,
                        f"{rows[i]['id']}: изменилось назначение origin/main",
                    )
                    return "waiting"
            if renewing and not prefix:
                save(project, card, meta, state)
                continue
            pending = None
            for i, item in enumerate(rows[:index]):
                if item["stage"] == "required":
                    key = item["id"]
                    expected = {key: item["main_sha"]}
                    check = state["stages"].setdefault(key, {})
                    if not accepted(check, expected):
                        pending = (check, expected, saved["plan"]["participants"][i])
                        break
            if not pending and index == len(rows) and saved["settings"][0]["mode"] == "required":
                expected = {r["id"]: r["main_sha"] for r in rows}
                check = state["common_stage"]
                if (
                    not accepted(check, expected)
                    or check.get("delivery_id") != state["delivery_id"]
                ):
                    check["delivery_id"] = state["delivery_id"]
                    pending = (check, expected, saved["plan"])
            if reply is not None:
                answer = reply[1]
                if not pending or pending[0].get("operation") != answer["operation"]:
                    return "waiting"
                pending[0].update(answer)
                reason = answer["reason"]
                if answer.get("stopped"):
                    reason = "Отправки остановлены. " + reason
                save(project, card, meta, state, reason)
                if not accepted(answer, pending[1]):
                    return "waiting"
                reply = None
                if pending[0] is state["common_stage"]:
                    return finish(project, ticket, state, queue)
                continue
            if pending:
                check, expected, owner = pending
                check.update(
                    expected=expected,
                    operation=secrets.token_hex(12),
                    started_at=datetime.now(UTC).isoformat(),
                )
                reason = "Отправки остановлены" if check.get("stopped") else stage_reason("pending")
                save(project, card, meta, state, reason)
                return owner, (saved, check, meta)
            if index == len(rows):
                return finish(project, ticket, state, queue)
            row = rows[index]
            phase = row["status"]
            if phase == "rejected" and not any(r["status"] == "confirmed" for r in rows[:index]):
                return "waiting"
            send = False
            destination: tuple[Path, str] | None = None
            operation = (record, index, phase)
            if phase in ("pending", "rejected"):
                try:
                    destination = target(saved, row, index, write=False)
                except ERRORS:
                    return "waiting"
            elif not renewing:
                if phase == "merging" and checked != operation:
                    # Слияние могло завершиться до сбоя. Для учёта право записи не нужно.
                    try:
                        root = Path(saved["plan"]["participants"][index]["root"])
                        head = verify(root, row, ticket)
                    except ERRORS:
                        save(project, card, meta, state, "Проверьте результат слияния main")
                        return "waiting"
                    if head != row["base_sha"]:
                        row.update(status="merged", main_sha=head)
                        save(project, card, meta, state)
                        continue
                # После сетевого чтения заново проверяем весь остаток по свежей привязке.
                for i in range(index, len(rows)):
                    item = rows[i]
                    if item["role"] == "check":
                        continue
                    try:
                        root, url = target(saved, item, i, write=True)
                        verify(root, item, ticket)
                    except ERRORS:
                        reason = "Право отсутствует или отозвано. Проверьте назначение и main"
                        item.update(status="denied", reason=reason)
                        save(project, card, meta, state, reason)
                        return "waiting"
                    name = (
                        url.partition("?")[0]
                        .partition("#")[0]
                        .rstrip("/")
                        .split("/")[-1]
                        .split(":")[-1]
                    )
                    item["address"] = name if re.fullmatch(r"[\w.-]+", name) else "origin"
                    targets.append((root, url))
                if checked != operation:
                    if not row.get("main_sha") and phase != "merging":
                        row.update(status="merging", merge_id=secrets.token_hex(12))
                        operation = (record, index, "merging")
                    save(project, card, meta, state)
            if targets and checked == operation:
                root, url = targets[0]
                targets.clear()
                row.pop("reason", None)
                if not row.get("main_sha"):
                    if not local_delivery.merge(root, row):
                        return "waiting"
                    head = verify(root, row, ticket)
                    row.update(status="merged", main_sha=head)
                    save(project, card, meta, state)
                    continue
                row.update(status="pending", send_id=secrets.token_hex(12))
                save(project, card, meta, state, "Ожидается подтверждение отправки")
                # За время фиксации намерения владелец мог отозвать право.
                try:
                    destination = target(binding(project, record), row, index, write=True)
                    require(destination == (root, url) and not another_delivery(project, ticket))
                    verify(root, row, ticket)
                except ERRORS:
                    row.pop("send_id")
                    row.update(status="denied", reason="Право отозвано или изменилась main")
                    save(project, card, meta, state, row["reason"])
                    return "waiting"
                send = True
        for root, url, published in prefix:
            if not delivery.confirmed(root, url, published):
                return "waiting"
        verified.update(r["send_id"] for r in rows[:index] if r["status"] == "confirmed")
        if renewing:
            continue
        if targets:
            for item, (root, url) in zip(
                (r for r in rows[index:] if r["role"] == "change"), targets, strict=True
            ):
                try:
                    tip = remote_tip(root, url)
                except ERRORS:
                    with locked(project):
                        if fields(card)[0] == meta:
                            save(
                                project,
                                card,
                                meta,
                                state,
                                f"{item['id']}: origin/main недоступна или изменилась",
                            )
                    return "waiting"
                if tip != item["base_sha"]:
                    with locked(project):
                        if fields(card)[0] == meta:
                            reason = f"{item['id']}: origin/main изменилась"
                            if item is row and verified:
                                reason = changed_base(item, rows, tip)
                            save(project, card, meta, state, reason)
                    return "waiting"
            checked = operation
            continue

        if destination is None:
            return "waiting"
        root, url = destination
        sha = row["main_sha"]
        from storage import ensure_owner

        ensure_owner(project)
        outcome = delivery.send(root, url, sha) if send else "unknown"
        history = delivery.history(root, url, sha)
        if history is None and phase == "rejected":
            return "waiting"
        tip, confirmed = history or ("", False)
        with locked(project):
            if fields(card)[0] != meta:
                return "waiting"
            if confirmed:
                verified.add(row["send_id"])
                row.pop("reason", None)
                row.update(status="confirmed", confirmed_at=datetime.now(UTC).isoformat())
                save(project, card, meta, state)
            elif phase == "rejected":
                if tip != row["base_sha"]:
                    save(project, card, meta, state, changed_base(row, rows, tip))
                    return "waiting"
                row.pop("send_id")
                row.pop("reason", None)
                row["status"] = "merged"
                save(project, card, meta, state)
            else:
                if outcome == "stop":
                    reason = "Получатель отклонил отправку"
                    if any(r["status"] == "confirmed" for r in rows[:index]):
                        reason += f". Разрешите отправку {row['id']} в origin/main"
                    row.update(status="rejected", reason=reason)
                    save(project, card, meta, state, row["reason"])
                return "waiting"


def restore_target(ticket: str, row: Data, binding: Data) -> Path:
    root = Path(binding["root"]).resolve(strict=True)
    require(
        binding["code"] == "write" and binding["branch"] == "main" and binding["remote"] == "origin"
    )
    require(main_repository(root) == root / ".git" and os.access(root, os.W_OK))
    require(not git(root, "status", "--porcelain"))
    sha = row["sha"]
    require(re.fullmatch("[0-9a-f]{40}", sha))
    require(git(root, "rev-parse", "refs/heads/task/" + ticket) == sha)
    main = git(root, "rev-parse", "main")
    url = git(root, "remote", "get-url", "origin")
    require(url == git(root, "remote", "get-url", "--push", "origin"))
    require(remote_tip(root, url) == main)
    rules = json.loads(git(root, "show", sha + ":.board/checks.json"))
    full = rules[row["id"]]["full"]
    require(command(full) and isinstance(full, list))
    if row["merge"] == "confirmed":
        require(main == row["main_sha"] and git(root, "merge-base", main, sha) == sha)
    else:
        require(row["merge"] == "pending" and row["push"] == "pending" and main != sha)
        require(git(root, "merge-base", main, sha) == main)
    require(row["push"] in ("pending", "confirmed"))
    return root
