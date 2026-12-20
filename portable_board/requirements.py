"""Раунд требований. Все переходы выполняются под замком проекта."""

import json
import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import attempts, workflow
else:
    import attempts
    import workflow
from cards import fields
from project import Project, change, content, instruction, is_object, load

Data = dict[str, Any]
Cards = dict[Path, dict[str, str]]


def state_path(project: Project, ticket: str) -> Path:
    return project.common / f"{ticket}-requirements.json"


def read_state(project: Project, ticket: str, owner: dict[str, str]) -> Data:
    path = state_path(project, ticket)
    if not path.exists():
        if "round" in owner or attempts.latest(project, ticket) or owner["step"] != "clarify":
            raise ValueError(f"{ticket}: нет состояния раунда")
        return dict(round=1, phase="next", context=[])
    state = json.loads(path.read_text())
    if (
        str(state["round"]) != owner.get("round")
        or state["step"] != (owner["step"] or owner["status"])
        or state["run_id"] != owner.get("run_id")
    ):
        raise ValueError(f"{ticket}: карточка расходится с раундом")
    return state


def save(
    project: Project,
    ticket: str,
    state: Data,
    cards: Cards,
    writes: dict[Path, str],
    flow: str = "",
    gates: str = "",
) -> None:
    owner = cards[workflow.ticket_path(project, ticket)]
    state["step"] = owner["step"] or owner["status"]
    owner.update(
        round=str(state["round"]),
        run_id=state["run_id"],
        waiting=" ".join(state.get("reason", "").splitlines()),
    )
    # При восстановлении сверяем также документы, на которых основан переход.
    for name, text in state["version"]["documents"].items():
        writes.setdefault(project.board.parent / name, text)
    for path, meta in cards.items():
        writes[path] = workflow.card_text(path, meta, new=not path.exists())
    for name, lines in (("flow", flow), ("gates", gates)):
        if lines:
            log = project.board / f"{name}.jsonl"
            writes[log] = log.read_text() + lines
    writes[state_path(project, ticket)] = json.dumps(state, ensure_ascii=False)
    change(project, writes, f"{ticket} {owner['title']} — {state['step']}")


def snapshot(
    root: Path, owner: dict[str, str], cards: Cards, writes: dict[Path, str] | None = None
) -> Data:
    folder = attempts.requirements(root, owner["readme"]).parent
    paths = [folder / "README.md", folder / "architecture.md", folder / "story-map.md"]
    if "design" in owner:
        paths.append(folder / "design.html")
    paths.extend(sorted((folder / "stories").glob("*.md")))
    paths.extend(p for p in writes or {} if p.parent == folder / "stories" and p not in paths)
    documents: dict[str, str] = {}
    for path in paths:
        text = writes[path] if writes and path in writes else content(path)
        if text is not None:
            documents[str(path.relative_to(root))] = text
    children = [
        dict(
            id=p.stem,
            **{
                k: m.get(k, "")
                for k in ("parent", "story_id", "title", "key", "story", "readme", "epic")
            },
        )
        for p, m in sorted(cards.items())
        if m is not owner
    ]
    return dict(round=owner.get("round", "1"), documents=documents, children=children)


def issue(project: Project, ticket: str, state: Data, cards: Cards) -> dict[str, str]:
    root = project.board.parent
    owner = cards[workflow.ticket_path(project, ticket)]
    step = owner["step"]
    run = secrets.token_hex(6)
    brief = root / ".runs/brief" / f"{ticket}-{step}-{run}.md"
    body, schema = instruction(step)
    version = snapshot(root, owner, cards)
    if state.get("version", version) != version:
        raise ValueError("Требования изменились до выдачи")
    rules = content(root / "AGENTS.md") or ""
    prompt = f"# {ticket} {owner['title']}\nid={ticket} step={step} run_id={run}\n"
    prompt += f"Проект {project.name}, версия {project.revision}\n{rules}\n{body}\n{schema}\n"
    prompt += "\n".join(state["context"]) + "\n"
    prompt += json.dumps(version["children"], ensure_ascii=False) + "\n"
    for name, text in version["documents"].items():
        prompt += f"\n## {name}\n{text}\n"
    job = dict(
        id=ticket,
        step=step,
        run_id=run,
        tree=str(root),
        brief=str(brief),
        project=project.name,
        revision=project.revision,
    )
    state.update(
        phase="active",
        run_id=run,
        version=version,
        prompt=prompt,
        reason="Ожидается результат исполнителя",
    )
    save(
        project,
        ticket,
        state,
        cards,
        {brief: prompt},
        attempts.event_line(ticket, step, run, "start"),
    )
    return job


def nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate(job: dict[str, str], answer: str) -> Data:
    step = job["step"]
    try:
        data = json.loads(answer)
    except ValueError as exc:
        raise ValueError(f"{step}: нужен JSON") from exc
    error = ValueError(f"{step}: результат не соответствует схеме попытки")
    keys = {"id", "step", "run_id"}
    if not is_object(data) or any(data.get(k) != job[k] for k in keys):
        raise error
    keys.add("result")
    if step == "clarify" and data.get("result") == "question":
        field = "question"
    else:
        if data.get("result") != "ok":
            raise error
        field = {
            "clarify": "requirements",
            "arch": "architecture",
            "design": "design",
            "story-map": "stories",
        }.get(step, "report")
        if step == "clarify":
            keys.add("ui")
            if not isinstance(data.get("ui"), bool):
                raise error
    if set(data) != keys | {field}:
        raise error
    if field == "stories":
        if not isinstance(data[field], list) or not data[field]:
            raise error
        stories: list[Any] = data[field]
        for item in stories:
            if (
                not is_object(item)
                or set(item) != {"key", "title", "text"}
                or not all(nonempty(v) for v in item.values())
            ):
                raise error
            for key in ("key", "title"):
                if item[key].strip() != item[key] or len(item[key].splitlines()) != 1:
                    raise error
        if len({s["key"] for s in stories}) != len(stories):
            raise error
    elif not nonempty(data[field]):
        raise error
    return data


def transition(cards: Cards, step: str) -> None:
    for meta in cards.values():
        meta.update(step=step, status="requirements" if step else workflow.REVIEW)


def finish(project: Project, job: dict[str, str], answer: str) -> None:
    ticket, step, run = job["id"], job["step"], job["run_id"]
    owner, _ = fields(workflow.ticket_path(project, ticket))
    state = read_state(project, ticket, owner)
    if state.get("run_id") != run:
        raise ValueError(f"{step}: устаревшая попытка")
    if state["phase"] != "active":
        if state.get("answer") == answer:
            return
        raise ValueError(f"{step}: другой результат")
    cards = workflow.group(project, ticket, owner)
    root = project.board.parent
    last = attempts.latest(project, ticket)
    if (
        load(root, queue=True) != project
        or step != owner["step"]
        or content(Path(job["brief"])) != state["prompt"]
        or snapshot(root, owner, cards) != state["version"]
        or (last.get("event"), last.get("step"), last.get("run_id")) != ("start", step, run)
    ):
        raise ValueError(f"{step}: назначение изменилось")
    data = validate(job, answer)
    writes: dict[Path, str] = {}
    result = root / ".runs/results" / f"{run}.txt"
    if content(result) not in (None, answer):
        raise ValueError(f"{run}: другой результат")
    writes[result] = answer
    state.update(answer=answer, reason="", phase="next")
    state.pop("prompt")
    if data["result"] == "question":
        state.update(phase="answer", reason=data["question"])
        state["context"].append("Вопрос: " + data["question"])
    else:
        advance(project, ticket, state, cards, data, writes)
    state["version"] = snapshot(root, owner, cards, writes)
    flow = attempts.event_line(ticket, step, run, "done", answer)
    if state["reason"]:
        flow += attempts.event_line(ticket, step, run, "waiting", state["reason"])
    save(project, ticket, state, cards, writes, flow)


def advance(
    project: Project, ticket: str, state: Data, cards: Cards, data: Data, writes: dict[Path, str]
) -> None:
    owner = cards[workflow.ticket_path(project, ticket)]
    readme = project.board.parent / owner["readme"]
    if data["step"] == "clarify":
        state.update(ui=data["ui"], revising=False)
        if state["ui"]:
            owner["design"] = str(Path(owner["readme"]).with_name("design.html"))
        else:
            owner.pop("design", None)
        writes[readme] = data["requirements"]
        transition(cards, "arch")
    elif data["step"] == "arch":
        writes[readme.parent / "architecture.md"] = data["architecture"]
        owner["arch"] = str(Path(owner["readme"]).with_name("architecture.md"))
        transition(cards, "arch-review")
    elif data["step"] == "arch-review":
        state["context"].append("Ревью архитектуры: " + data["report"])
        transition(cards, "design" if state.get("ui") else "story-map")
    elif data["step"] == "design":
        writes[readme.parent / "design.html"] = data["design"]
        transition(cards, "design-review")
    elif data["step"] == "design-review":
        state["context"].append("Ревью макета: " + data["report"])
        if state["revising"]:
            transition(cards, "story-map")
        else:
            state.update(
                phase="agree-design",
                reason=f"Проверьте {owner['design']} — --agree-design или --return с причиной",
            )
    elif data["step"] == "story-map":
        propose(project, ticket, cards, writes, data["stories"])
        state.update(phase="agree-map", reason="Согласуйте карту историй")
    else:
        if state.get("agreed") != state["version"]:
            raise ValueError("Нет согласованной карты")
        transition(cards, "")
        state.update(
            phase="return", reason="Review требований: решение владельца", reviewed=state["version"]
        )


def propose(
    project: Project, ticket: str, cards: Cards, writes: dict[Path, str], stories: list[Data]
) -> None:
    root = project.board.parent
    owner = cards[workflow.ticket_path(project, ticket)]
    folder = Path(owner["readme"]).parent
    known = {m["key"]: p for p, m in cards.items() if m is not owner and "key" in m}
    if len(known) != len(cards) - 1 or known.keys() - {s["key"] for s in stories}:
        raise ValueError("Карта расходится с прежними ключами историй")
    registry = project.board / "creates.json"
    reserved = [r["id"] for r in json.loads(registry.read_text()).values()]
    lines = ["# Карта историй", ""]
    for item in stories:
        key = item["key"]
        if key in known:
            path = known[key]
        else:
            child = workflow.allocate(project, reserved)
            reserved.append(child)
            path = workflow.ticket_path(project, child)
            cards[path] = dict(
                parent=ticket,
                key=key,
                order=child.split("-")[1],
                story_id=f"US-{len(cards):02}",
                epic=owner["epic"],
                readme=owner["readme"],
                status="requirements",
                step="story-map",
            )
        meta = cards[path]
        story = folder / "stories" / (meta["story_id"] + ".md")
        meta.update(title=item["title"], story=str(story))
        writes[root / story] = item["text"]
        lines.append(f"- {path.stem} [{meta['story_id']} {meta['title']}](stories/{story.name})")
    expected = {root / m["story"] for m in cards.values() if m is not owner}
    if set((root / folder / "stories").glob("*.md")) - expected:
        raise ValueError("Документы историй расходятся с картой")
    owner["map"] = str(folder / "story-map.md")
    writes[root / owner["map"]] = "\n".join(lines) + "\n"


def decide(
    project: Project, ticket: str, state: Data, cards: Cards, run: str, action: str, value: str
) -> None:
    last = attempts.latest(project, ticket)
    design = state["phase"] == "agree-design"
    if (
        (state["phase"] != action and not (design and action == "return"))
        or state.get("run_id") != run
        or last.get("run_id") != run
        or last.get("event") != "waiting"
    ):
        raise ValueError("Решение не соответствует ожиданию")
    owner = cards[workflow.ticket_path(project, ticket)]
    if snapshot(project.board.parent, owner, cards) != state["version"]:
        raise ValueError("Изменились требования")
    before = owner["status"]
    if action == "answer":
        state["context"].append("Ответ владельца: " + value)
    elif action == "agree-design":
        transition(cards, "story-map")
    elif action == "agree-map":
        state["agreed"] = state["version"]
        transition(cards, "req-review")
    else:
        state["context"].append("Возврат владельца: " + value)
        state["round"] += 1
        owner["round"] = str(state["round"])
        if design:
            state["revising"] = True
            transition(cards, "design")
        else:
            state.pop("agreed")
            state.pop("reviewed")
            transition(cards, "clarify")
        state["version"] = snapshot(project.board.parent, owner, cards)
    state.update(phase="next", reason="")
    gate = attempts.line(
        ticket=ticket,
        actor="человек",
        action=action,
        snapshot=state.get("agreed"),
        run_id=run,
        note=value,
        to=owner["status"],
        **{"from": before},
    )
    save(project, ticket, state, cards, {}, gates=gate)


def approve(project: Project, ticket: str, owner: dict[str, str]) -> None:
    state = read_state(project, ticket, owner)
    cards = workflow.group(project, ticket, owner)
    version = snapshot(project.board.parent, owner, cards)
    last = attempts.latest(project, ticket)
    if (
        owner["status"] != workflow.REVIEW
        or state["phase"] != "return"
        or state.get("reviewed") != version
        or state.get("agreed") != version
        or last.get("run_id") != state["run_id"]
        or last.get("step") != "req-review"
        or last.get("event") != "waiting"
    ):
        raise ValueError("Нужно новое согласование требований")
    gates = ""
    for path, meta in cards.items():
        meta.update(status="epic-in-progress" if meta is owner else "todo", step="")
        extra = {}
        if meta is owner:
            extra = dict(
                snapshot=version,
                readme=owner["readme"],
                readme_text=version["documents"][owner["readme"]],
            )
        gates += attempts.line(
            ticket=path.stem,
            actor="человек",
            run_id=state["run_id"],
            to=meta["status"],
            **{"from": workflow.REVIEW},
            **extra,
        )
    state.update(phase="approved", reason="")
    save(project, ticket, state, cards, {}, gates=gates)
