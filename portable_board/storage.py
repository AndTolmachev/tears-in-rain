"""Приватный Git управления. Полномочия остаются на машине владельца."""

import json
import re
import secrets
import subprocess
import tempfile
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from access import binding_path
from cards import fields
from project import PACKAGE, Project, environment, git, locked, replace

Data = dict[str, Any]


def identity(url: str) -> Data:
    match = re.fullmatch(r"https://([a-zA-Z0-9.-]+)/([\w.-]+)/([\w.-]+)", url.removesuffix(".git"))
    if not match or any(part.startswith((".", "-")) for part in match.groups()):
        raise ValueError
    host, owner, name = match.groups()
    result = subprocess.run(
        ["gh", "api", "--hostname", host, f"repos/{owner}/{name}"],
        capture_output=True,
        env=environment(),
        timeout=30,
        check=True,
    )
    info = json.loads(result.stdout)
    canonical = info["clone_url"].removesuffix(".git")
    if (
        info["full_name"].count("/") != 1
        or not re.fullmatch(r"[\w.-]+/[\w.-]+", info["full_name"])
        or canonical != f"https://{host}/{info['full_name']}"
        or info["owner"]["login"].lower() != owner.lower()
        or info["full_name"].lower() != f"{owner}/{name}".lower()
        or type(info["id"]) is not int
        or info["permissions"]["pull"] is not True
    ):
        raise ValueError
    return dict(
        host=host.lower(),
        id=info["id"],
        url=canonical,
        writable=info["permissions"]["push"],
        private=info["private"],
        branch=info["default_branch"],
    )


def verify(root: Path, source: Path, url: str) -> tuple[Data, str]:
    target = identity(url)
    for path in (root, source):
        other = identity(git(path, "remote", "get-url", "origin"))
        if other["host"] == target["host"] and (
            other["id"] == target["id"] or other["url"].lower() == target["url"].lower()
        ):
            raise ValueError
    if (
        target["private"] is not True
        or target["writable"] is not True
        or target["branch"] != "main"
    ):
        raise ValueError
    refs = git(root, "-c", "http.followRedirects=false", "ls-remote", "--refs", target["url"])
    if not refs:
        return target, ""
    heads = dict(line.split()[::-1] for line in refs.splitlines())
    return target, heads["refs/heads/main"]


EVENT_FIELDS = {
    "ticket",
    "at",
    "from",
    "to",
    "actor",
    "step",
    "run",
    "event",
    "participant",
    "version",
    "sha",
    "main_sha",
    "merge_run",
    "operation",
    "generation",
    "round",
    "status",
    "attempt",
    "parent",
    "order",
    "stage",
    "result",
    "base",
    "head",
    "depends_on",
    "paused",
}
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError)


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n"


def safe(text: str) -> str:
    if re.search(
        # Начало пути после любого разделителя, кроме слеша внутри URL.
        # Подчёркивание может быть разметкой Markdown.
        r"(?i)(?<![^\W_])(?<!/)"
        r"(?!(?<=<)/[a-z][\w-]*\s*>)"  # закрывающий тег в design.html
        r"(?:/[^/\s]|~/|[a-z]:\\|file:[/\\])"
        r"|-----BEGIN .*PRIVATE KEY|https?://[^/\s]+@|\b(?:token|secret|password|api[_-]?key|authorization)\s*[:=]|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]+|\x00",
        text,
        re.M,
    ):
        raise ValueError
    return text


def event_record(item: Data) -> Data:
    result = {k: v for k, v in item.items() if k in EVENT_FIELDS and type(v) in (str, int, bool)}
    snapshot = item.get("snapshot")
    if snapshot:
        result["approval_sha256"] = sha256(encode(snapshot).encode()).hexdigest()
    return result


def read(path: Path) -> str:
    if path.resolve() != path or not path.is_file():
        raise ValueError
    return path.read_text()


CARD_FIELDS = {
    "title",
    "kind",
    "status",
    "order",
    "step",
    "parent",
    "story_id",
    "key",
    "story",
    "readme",
    "arch",
    "design",
    "epic",
    "round",
    "depends_on",
    "paused",
    "version",
    "stage",
}


def ticket_text(path: Path) -> str:
    if path.resolve() != path or not path.is_file():
        raise ValueError
    meta, body = fields(path)
    header = "\n".join(f"{key}: {value}" for key, value in meta.items() if key in CARD_FIELDS)
    return f"---\n{header}\n---\n{body}"


def documents(project: Project) -> dict[str, str]:
    board = project.board
    profile = json.loads(read(board / "project.json"))
    clean = {
        key: profile[key]
        for key in ("product", "name", "prefix", "revision", "generation", "goal", "storage")
    }
    clean["format"] = profile.get("format", 1)
    clean["participants"] = [dict(id=p["id"], branch=p["branch"]) for p in profile["participants"]]
    config = json.loads(read(board / "board.json"))
    layout: Data = dict(prefix=project.prefix)
    for group in ("columns", "epics"):
        layout[group] = [
            {
                k: v
                for k, v in entry.items()
                if k in ("id", "name", "title", "color", "order", "label")
                and isinstance(v, (str, int))
            }
            for entry in config[group]
        ]
    files = {"board/project.json": encode(clean), "board/board.json": encode(layout)}
    for log in ("gates.jsonl", "flow.jsonl"):
        files["board/" + log] = "".join(
            encode(event_record(json.loads(line)))
            for line in read(board / log).splitlines()
            if line.strip()
        )
    for path in sorted((board / "tickets").glob("*.md")):
        if project.valid_id(path.stem):
            files["board/tickets/" + path.name] = ticket_text(path)
    root = board.parent
    for pattern in (
        "README.md",
        "architecture.md",
        "story-map.md",
        "decisions.md",
        "design.html",
        "stories/US-*.md",
        "decisions/*.md",
    ):
        for path in sorted(root.glob("docs/epics/*/" + pattern)):
            name = path.relative_to(root).as_posix()
            if not re.fullmatch(
                r"docs/epics/[\w-]+/(?:stories/|decisions/)?[\w-]+\.(?:md|html)", name
            ):
                raise ValueError
            files[name] = read(path)
    files["board/recovery.json"] = encode(
        dict(
            version=1,
            product=profile["product"],
            generation=profile["generation"],
            released=(project.common / "released").exists(),
            attempts=delivery_facts(project, profile["generation"]),
        )
    )
    return {name: safe(text) for name, text in files.items()}


def commit(project: Project, files: dict[str, str], parent: str) -> str:
    # Независимый Git не видит историю, индекс и настройки origin управления.
    repo = project.common / "storage.git"
    if not repo.exists():
        git(project.common, "init", "--bare", "--template=", str(repo))
    with tempfile.TemporaryDirectory() as folder:
        for name, text in files.items():
            dest = Path(folder) / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text)
        git(repo, "read-tree", "--empty")
        git(repo, "--work-tree=" + folder, "add", "-f", "--", ".")
        tree = git(repo, "write-tree")
    parents = ["-p", parent] if parent else []
    sha = git(
        repo,
        "-c",
        "user.name=Board",
        "-c",
        "user.email=board@localhost",
        "commit-tree",
        tree,
        *parents,
        "-m",
        "Board snapshot",
    )
    git(repo, "update-ref", "refs/heads/snapshots", sha)
    return sha


def state_of(project: Project) -> Data:
    path = project.common / "storage.json"
    return (
        json.loads(read(path))
        if path.exists()
        else dict(queue=[], base="", last_at=None, reason="", generation=0)
    )


def save(project: Project, state: Data) -> None:
    replace(project.common / "storage.json", encode(state))


def enqueue(project: Project) -> Data:
    state = state_of(project)
    files = documents(project)
    digest = sha256(encode(files).encode()).hexdigest()
    if state["reason"] == INVALID:
        state["reason"] = ""
        save(project, state)
    if state.get("digest") != digest:
        queue = state["queue"]
        parent = queue[-1]["sha"] if queue else state["base"]
        changed: list[str] = []
        repo = project.common / "storage.git"
        for name, text in files.items():
            if name.startswith("board/tickets/"):
                try:
                    old = git(repo, "show", parent + ":" + name) if parent else ""
                except ValueError:
                    old = ""
                if old != text.strip():
                    lines = [
                        line for line in text.splitlines() if line and line not in old.splitlines()
                    ]
                    changed.append(Path(name).stem + " " + " ".join(lines)[:180])
        facts = json.loads(files["board/recovery.json"])
        facts["saved_at"] = datetime.now().astimezone().isoformat()
        files["board/recovery.json"] = encode(facts)
        state["generation"] += 1
        queue.append(
            dict(
                id=secrets.token_hex(16),
                generation=state["generation"],
                base=parent,
                sha=commit(project, files, parent),
                pending=changed or ["Документы управления"],
                phase="ready",
            )
        )
        state["digest"] = digest
        save(project, state)
    return state


def status(project: Project) -> Data:
    state = state_of(project)
    pending = [line for op in state["queue"] for line in op["pending"]]
    return dict(
        confirmed=bool(state["base"]) and not pending and not state["reason"],
        pending=pending,
        last_at=state["last_at"],
        reason=state["reason"],
    )


def checked_binding(project: Project) -> Data:
    profile = json.loads(read(project.board / "project.json"))
    binding = json.loads(read(binding_path(profile["product"])))
    plan = binding["plan"]
    if (
        not binding["confirmed"]
        or binding["management_common"] != str(project.common)
        or plan["storage"] != "remote"
        or plan["revision"] != project.revision
        or plan["product"] != profile["product"]
        or profile["generation"] != 1
        or [p["id"] for p in profile["participants"]] != [p["id"] for p in plan["participants"]]
    ):
        raise ValueError
    root = Path(binding["root"])
    for path, key in ((root, "common"), (PACKAGE, "installation")):
        if Path(
            git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        ).resolve() != Path(binding[key]):
            raise ValueError
    return binding


def code_common(project: Project, pending: dict[str, str]) -> Path:
    from bootstrap import repository, separate

    try:
        binding = checked_binding(project)
        (participant,) = binding["plan"]["participants"]
        root = Path(binding["root"])
        separate(root, project.board.parent)
        common = repository(root)
        if (
            participant["id"] != pending["participant"]
            or participant["root"] != str(root)
            or common != root / ".git"
            or git(root, "rev-parse", "refs/heads/main") != pending["main_sha"]
        ):
            raise ValueError
        return common
    except ERRORS:
        raise ValueError("Проверьте привязку участника и версию main") from None


def recipient(project: Project) -> tuple[str, str]:
    binding = checked_binding(project)
    target, head = verify(Path(binding["root"]), PACKAGE, binding["plan"]["url"])
    if target != binding["target"]:
        raise ValueError
    return target["url"], head


def transmit(project: Project, op: Data, send: bool) -> str:
    url, head = recipient(project)
    repo = project.common / "storage.git"
    # Не позволяем правилам Git перенаправить запись от проверенного получателя.
    rules = subprocess.run(
        ["git", "config", "--get-regexp", r"^url\..*\.(pushinsteadof|insteadof)$"],
        cwd=repo,
        env=environment(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    if rules.returncode not in (0, 1) or any(
        url.startswith(rule.partition(" ")[2]) for rule in rules.stdout.splitlines()
    ):
        raise ValueError
    if head == op["sha"]:
        return ""
    if head != op["base"]:
        if head:
            git(
                repo,
                "-c",
                "http.followRedirects=false",
                "fetch",
                "--no-tags",
                "--no-write-fetch-head",
                url,
                head,
            )
            if git(repo, "merge-base", op["sha"], head) == op["sha"]:
                return ""
        return "Изменилась вершина хранилища"
    if not send:
        return "Отправка не подтверждена"
    try:
        git(
            project.common / "storage.git",
            "-c",
            "http.followRedirects=false",
            "push",
            "--no-follow-tags",
            url,
            op["sha"] + ":refs/heads/main",
        )
    except (ValueError, subprocess.TimeoutExpired) as exc:
        if re.search("Нет права записи|permission denied|write access|403", str(exc), re.I):
            return "Нет права записи"
        return transmit(project, op, False)
    return ""


INVALID = "Проверьте состав документов управления"


def capture(project: Project) -> Data:
    try:
        return enqueue(project)
    except ERRORS:
        state = state_of(project)
        state["reason"] = INVALID
        save(project, state)
        return {}


def process(project: Project, write: bool) -> bool:
    if project.storage != "remote":
        return True
    with locked(project):
        state = capture(project)
        if not state:
            return False
        if not state["queue"]:
            return True
        op = state["queue"][0]
        send = write and op["phase"] == "ready"
        if send:
            op["phase"] = "sending"
            save(project, state)
    try:
        reason = transmit(project, op, send)
    except ERRORS:
        reason = "Не удалось подтвердить отправку"
    with locked(project):
        state = capture(project)
        if not state:
            return False
        if state["queue"] and all(
            state["queue"][0][k] == op[k] for k in ("id", "generation", "sha")
        ):
            if not send and reason == "Отправка не подтверждена" and state["reason"]:
                reason = state["reason"]
            state["reason"] = reason
            if not reason:
                state["queue"].pop(0)
                state.update(base=op["sha"], last_at=datetime.now().isoformat())
            save(project, state)
        return not state["queue"]


def sync(project: Project) -> bool:
    return process(project, True)


def reconcile_storage(project: Project) -> bool:
    return process(project, False)


def delivery_facts(project: Project, generation: int) -> list[Data]:
    from coordinator import read_queue

    attempts: list[Data] = []
    queue = read_queue(project)
    for ticket, record in queue.distributed.items():
        for job in record["jobs"].values():
            run = job["run"]
            participant = job["repository"]
            materials: list[Data] = []
            for kind, present in (
                ("worktree", "tree" in job and Path(job["tree"]).is_dir()),
                ("draft", (project.common / run).is_file()),
                (
                    "report",
                    any(
                        row.get("report") and row["repository"] == participant
                        for row in record.get("rows", [])
                    ),
                ),
            ):
                if present:
                    token = sha256(encode([ticket, run, participant, kind]).encode()).hexdigest()
                    materials.append(
                        dict(
                            kind=kind,
                            participant=participant,
                            id=token,
                            generation=generation,
                            status="present",
                        )
                    )
            if materials:
                attempts.append(dict(ticket=ticket, run=run, participants=[], materials=materials))
    for path in sorted((project.board / "tickets").glob("*.md")):
        if not project.valid_id(path.stem):
            continue
        raw = fields(path)[0].get("set_delivery")
        if not raw:
            continue
        rows: list[Data] = []
        for source in json.loads(raw)["participants"]:
            status = source["status"]
            row = {
                k: source[k]
                for k in ("id", "sha", "main_sha", "merge_id", "send_id", "role", "run")
                if k in source
            }
            row["merge"] = (
                "confirmed"
                if row.get("main_sha")
                else "unknown"
                if status == "merging"
                else "pending"
            )
            row["push"] = {
                "confirmed": "confirmed",
                "checked": "confirmed",
                "pending": "unknown",
                "rejected": "rejected",
            }.get(status, "pending")
            rows.append(row)
        attempts.append(
            dict(
                ticket=path.stem,
                run=json.loads(raw)["admission"]["run"],
                participants=rows,
                materials=[],
            )
        )
    return attempts


def extract(repo: Path, url: str) -> str:
    git(repo, "init", "--template=", "-b", "main")
    git(repo, "-c", "http.followRedirects=false", "fetch", "--no-tags", url, "refs/heads/main")
    sha = git(repo, "rev-parse", "FETCH_HEAD")
    for line in git(repo, "ls-tree", "-rz", sha).split("\0"):
        if not line:
            continue
        attrs, name = line.split("\t", 1)
        if not re.fullmatch(
            r"board/(?:(?:project|board|recovery)\.json|(?:flow|gates)\.jsonl|tickets/[\w-]+\.md)|docs/epics/[\w-]+/(?:stories/|decisions/)?[\w-]+\.md",
            name,
        ):
            continue
        if not attrs.startswith("100644 blob "):
            raise ValueError
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(git(repo, "cat-file", "blob", attrs.split()[2]) + "\n")
    return sha


def claim(repo: Path, target: Data, sha: str, profile: Data, facts: Data) -> str:
    from set_delivery import remote_tip

    url = target["url"]
    if identity(url) != target or remote_tip(repo, url) != sha:
        raise ValueError
    generation = profile["generation"] + 1
    facts.update(
        generation=generation, released=False, saved_at=datetime.now().astimezone().isoformat()
    )
    profile["generation"] = generation
    git(repo, "read-tree", sha)
    for name, value in (("project", profile), ("recovery", facts)):
        path = f"board/{name}.json"
        (repo / path).write_text(encode(value))
        git(repo, "add", "--", path)
    owner = git(
        repo, "commit-tree", git(repo, "write-tree"), "-p", sha, "-m", "Передача управления"
    )
    git(
        repo,
        "-c",
        "http.followRedirects=false",
        "push",
        "--no-follow-tags",
        url,
        owner + ":refs/heads/main",
    )
    return owner


def ensure_owner(project: Project) -> None:
    if project.storage != "remote":
        return
    if (project.common / "released").exists():
        raise ValueError("Управление передано")
    base = state_of(project)["base"]
    if base and recipient(project)[1] != base:
        raise ValueError("Сверьте владельца управления")
