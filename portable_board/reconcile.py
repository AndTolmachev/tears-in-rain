"""Снимок остановленной доски Veasy и сверка копии перед подключением."""

import json
import os
import subprocess
from base64 import b64decode, b64encode
from hashlib import sha256
from itertools import zip_longest
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, cast
from uuid import uuid4

# Поля board/server.py, включая отдельные ссылки на макет и его ревью.
_LINKS = (
    "readme",
    "ui",
    "map",
    "acceptance",
    "arch",
    "arch_review",
    "story",
    "tests",
    "tests_review",
    "plan",
    "run",
    "review",
    "demo",
    "design",
    "design_review",
)
_JOURNALS = ("flow.jsonl", "gates.jsonl")
Record = dict[str, Any]


def _trees(project: Path) -> dict[str, Path]:
    listing = subprocess.run(
        ["git", "-C", str(project), "worktree", "list", "--porcelain", "-z"],
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        stdout=subprocess.PIPE,
        check=True,
        timeout=5,
    ).stdout
    trees = {"main": project}
    for block in os.fsdecode(listing).split("\0\0"):
        fields = dict(line.split(" ", 1) for line in block.split("\0") if " " in line)
        if branch := fields.get("branch"):
            root = Path(fields["worktree"]).resolve()
            if root != project:
                trees[branch.removeprefix("refs/heads/")] = root
    return trees


def _target(trees: dict[str, Path], ticket: str, rel: str) -> tuple[str, Path] | None:
    own = f"task/{ticket}"
    others: list[tuple[str, Path]] = []
    for name in dict.fromkeys((own, *trees)):
        root = trees.get(name)
        if root is None or not (root / rel).is_file():
            continue
        path = (root / rel).resolve()
        if not path.is_relative_to(root):
            continue
        if name in (own, "main"):
            return name, path
        others.append((name, path))
    return max(others, key=lambda pair: pair[1].stat().st_mtime, default=None)


def _links(trees: dict[str, Path], ticket: str, meta: dict[str, str], initial: bool) -> Record:
    links: Record = {}
    for field in _LINKS:
        rel = meta.get(field)
        if field == "run" and not rel and not meta.get("story"):
            implicit = f"docs/process/{ticket}/run.md"
            if any(
                (trees[name] / implicit).is_file()
                for name in (f"task/{ticket}", "main")
                if name in trees
            ):
                rel = implicit
        if not rel:
            continue
        try:
            found = _target(trees, ticket, rel)
            if found is None:
                raise FileNotFoundError(rel)
            tree, path = found
            with path.open("rb") as stream:
                stream.read(1)
        except (OSError, RuntimeError) as exc:
            if initial:
                raise ValueError(f"{ticket} {field}: недоступен {rel}") from exc
            continue
        links[field] = dict(
            ticket=ticket,
            field=field,
            path=rel,
            tree=tree,
            target=str(path.relative_to(trees[tree])),
        )
    return links


def _parse(raw: bytes, name: str) -> tuple[dict[str, str], str]:
    text = raw.decode().replace("\r\n", "\n")
    head, sep, body = text[4:].partition("\n---")
    meta: dict[str, str] = {}
    for line in head.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip()] = value.strip()
    if not text.startswith("---\n") or not sep or not meta.get("status"):
        raise ValueError(f"{name}: повреждена шапка")
    return meta, body.lstrip("\n")


def _journal(path: Path, raw: bytes) -> Record:
    lines: list[str] = []
    for position, line in enumerate(raw.splitlines(keepends=True), 1):
        try:
            text = line.decode()
            row = json.loads(text)
            if (
                not isinstance(row, dict)
                or "ticket" not in row
                or not isinstance(row["ticket"], str)
            ):
                raise ValueError
        except ValueError as exc:
            raise ValueError(f"{path}:{position}: повреждена запись") from exc
        lines.append(text)
    return dict(sha256=sha256(raw).hexdigest(), lines=lines)


def _read(project: Path, *, initial: bool) -> Record:
    board = project / "board"
    trees = _trees(project.resolve())
    cards: Record = {}
    for path in sorted((board / "tickets").glob("*.md")):
        raw = path.read_bytes()
        try:
            meta, _ = _parse(raw, path.name)
        except UnicodeError as exc:
            raise ValueError(f"{path}: неверная кодировка") from exc
        cards[path.stem] = dict(
            name=path.name,
            raw=b64encode(raw).decode(),
            sha256=sha256(raw).hexdigest(),
            status=meta["status"],
            step=meta.get("step", ""),
            links=_links(trees, path.stem, meta, initial),
        )
    if initial and not cards:
        raise ValueError(f"{board}: нет карточек")
    journals = {name: _journal(board / name, (board / name).read_bytes()) for name in _JOURNALS}
    return dict(cards=cards, journals=journals)


def _validate_links(ticket: str, meta: dict[str, str], links: Record) -> None:
    paths = {field: meta[field] for field in _LINKS if meta.get(field)}
    # Неявный run мог существовать только на момент фиксации.
    if "run" in links and "run" not in paths and not meta.get("story"):
        paths["run"] = f"docs/process/{ticket}/run.md"
    if paths.keys() != links.keys():
        raise ValueError
    for field, path in paths.items():
        link = links[field]
        if (
            link["ticket"] != ticket
            or link["field"] != field
            or link["path"] != path
            or not isinstance(link["tree"], str)
            or not link["tree"]
            or not isinstance(link["target"], str)
            or not link["target"]
        ):
            raise ValueError


def _validate_cards(cards: Record) -> None:
    for ticket, card in cards.items():
        content = b64decode(card["raw"], validate=True)
        meta, _ = _parse(content, card["name"])
        if (
            card["name"] != f"{ticket}.md"
            or card["sha256"] != sha256(content).hexdigest()
            or card["status"] != meta["status"]
            or card["step"] != meta.get("step", "")
            or not isinstance(card["links"], dict)
        ):
            raise ValueError
        _validate_links(ticket, meta, card["links"])


def _load(path: Path, expected: str | None = None) -> tuple[str, Record]:
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    if expected is not None and digest != expected:
        raise ValueError(f"{path}: не совпадает SHA-256")
    try:
        data = json.loads(raw)
        cards = data["cards"]
        if not data["operation"] or not isinstance(cards, dict) or not cards:
            raise ValueError
        _validate_cards(cast(Record, cards))
        for name in _JOURNALS:
            journal = data["journals"][name]
            content = "".join(journal["lines"]).encode()
            if journal != _journal(path, content):
                raise ValueError
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"{path}: повреждён снимок") from exc
    return digest, data


def capture(project: Path, run: Path) -> str:
    """Опубликовать один снимок на операцию. Сохраните его SHA-256 до сверки."""
    path = run / "snapshot.json"
    if path.exists():
        return _load(path)[0]
    data = _read(project, initial=True)
    data["operation"] = str(uuid4())
    run.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=run, mode="w", encoding="utf-8", delete_on_close=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False)
        tmp.close()
        try:
            path.hardlink_to(tmp.name)
        except FileExistsError:
            pass  # Другой вызов уже опубликовал первый снимок.
    return _load(path)[0]


def _compare_cards(before: Record, after: Record) -> list[Record]:
    errors: list[Record] = []
    for ticket in sorted(before.keys() | after.keys()):
        old, new = before.get(ticket), after.get(ticket)
        if old is None or new is None:
            errors.append(
                dict(
                    ticket=ticket,
                    field="card",
                    expected=old and old["name"],
                    actual=new and new["name"],
                )
            )
            continue
        # Даже при тех же байтах карточки документ мог переехать в другое дерево.
        changed_links: set[str] = set()
        for field in dict.fromkeys((*old["links"], *new["links"])):
            link = old["links"].get(field)
            actual = new["links"].get(field)
            if link != actual:
                changed_links.add(field)
                errors.append(dict(ticket=ticket, field=field, expected=link, actual=actual))
        if old["sha256"] == new["sha256"]:
            continue
        left, right = [_parse(b64decode(card["raw"]), card["name"]) for card in (old, new)]
        if left == right:
            errors.append(
                dict(ticket=ticket, field="bytes", expected=old["sha256"], actual=new["sha256"])
            )
        a, b = left[0], right[0]
        for field in dict.fromkeys((*a, *b)):
            if a.get(field) != b.get(field) and field not in changed_links:
                errors.append(
                    dict(ticket=ticket, field=field, expected=a.get(field), actual=b.get(field))
                )
        if left[1] != right[1]:
            errors.append(dict(ticket=ticket, field="body", expected=left[1], actual=right[1]))
    return errors


def _compare_journals(before: Record, after: Record) -> list[Record]:
    errors: list[Record] = []
    for name in _JOURNALS:
        old, new = before[name], after[name]
        if old["sha256"] == new["sha256"]:
            continue
        pairs = zip_longest(old["lines"], new["lines"])
        for position, (expected, actual) in enumerate(pairs, 1):
            if expected != actual:
                row = json.loads(expected if expected is not None else actual)
                errors.append(
                    dict(
                        ticket=row["ticket"],
                        field=name,
                        position=position,
                        expected=expected,
                        actual=actual,
                    )
                )
    return errors


def verify(project: Path, run: Path, snapshot_id: str) -> dict[str, object]:
    """Прочитать всё заново. Успех подтверждает совпадение данных, не разрешает запись."""
    digest, original = _load(run / "snapshot.json", snapshot_id)
    current = _read(project, initial=False)
    cards = current["cards"]
    errors = _compare_cards(original["cards"], cards)
    errors.extend(_compare_journals(original["journals"], current["journals"]))
    return dict(
        snapshot_id=digest,
        ok=not errors,
        differences=errors,
        cards={t: dict(status=c["status"], step=c["step"]) for t, c in cards.items()},
        links=[link for card in cards.values() for link in card["links"].values()],
        counts={Path(k).stem: len(v["lines"]) for k, v in current["journals"].items()},
    )
