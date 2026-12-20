"""Распределение одобренной истории по физическим Git."""

import fcntl
import io
import json
import secrets
import subprocess
import tarfile
import tempfile
import unicodedata
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from bootstrap import repository, separate
from project import PACKAGE, Project, command, environment, git, replace

if TYPE_CHECKING:
    from . import local_delivery, probe, workflow
else:
    import local_delivery
    import probe
    import workflow

Data = dict[str, Any]


def relative(name: str) -> Path:
    path = Path(name)
    if (
        not name
        or path.is_absolute()
        or ".." in path.parts
        or any(part.casefold() == ".git" for part in path.parts)
        or str(path) != name
    ):
        raise ValueError(f"Недопустимый путь {name}")
    return path


def by_id(items: list[Data]) -> dict[str, Data]:
    result = {item["id"]: item for item in items}
    if len(result) != len(items) or not all(result):
        raise ValueError("Нужны уникальные идентификаторы")
    return result


def load(project: Project, ticket: str, meta: dict[str, str]) -> Data:
    try:
        return validated_plan(project, ticket, meta)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"Некорректный план или привязка участника: {exc}") from exc


def validated_plan(project: Project, ticket: str, meta: dict[str, str]) -> Data:
    readme, approved = workflow.check_approval(project, ticket, meta)
    control = project.board.parent
    source = control / relative(readme)
    path = control / relative(meta["distribution"])
    if (
        source.resolve() != source
        or source.read_bytes() != approved
        or path.resolve() != path
        or not path.is_relative_to(source.parent)
        or path.suffix != ".json"
    ):
        raise ValueError("Изменились требования или путь плана")
    plan = json.loads(path.read_text())
    digest = sha256(approved).hexdigest()
    if (
        plan["requirements"] != digest
        or type(plan["requirements_version"]) is not int
        or plan["requirements_version"] < 1
    ):
        raise ValueError("Не совпадает версия требований")
    profile = json.loads((project.board / "project.json").read_text())
    key = sha256(profile["product"].encode()).hexdigest()
    binding = Path.home().resolve() / ".portable-board" / f"{key}.json"
    if not binding.exists() or binding.resolve() != binding:
        raise ValueError("Подключите продукт")
    saved = json.loads(binding.read_text())
    owner = saved["plan"]
    if (
        saved.get("confirmed") is not True
        or saved["installation"] != str(PACKAGE.parent)
        or saved["management_common"] != str(project.common)
        or owner["management_root"] != str(control)
        or owner["product"] != profile["product"]
        or owner.get("generation", 1) != profile["generation"]
        or repository(control) != project.common
    ):
        raise ValueError("Подключите продукт заново")
    repos = by_id(profile["participants"])
    rights = by_id(owner["participants"])
    works = by_id(plan["works"])
    remaining = set(works)
    while remaining:
        ready = {i for i in remaining if set(works[i]["after"]) <= works.keys() - remaining}
        if not ready:
            raise ValueError("Цикл или неизвестная зависимость работ")
        remaining -= ready
    seen: dict[Path, str] = {}
    for work in works.values():
        name = work["repository"]
        if name not in repos or name not in rights:
            raise ValueError(f"Подключите {name}")
        repo, access = repos[name], rights[name]
        root = Path(access.get("root", saved.get("root", "")))
        if name not in seen.values():
            separate(root, control)
            common = repository(root)
            separate(common, control)
            if (
                root.resolve() != root
                or str(common) != access.get("common", saved.get("common"))
                or common in seen
                or repo["branch"] != "main"
            ):
                raise ValueError("Изменился Git участника")
            seen[common] = name
        write = work["mode"] == "change"
        if (
            access.get("execute") is not True
            or work["mode"] not in ("change", "check")
            or access.get("code") not in ("read", "write")
            or write
            and (access["code"] != "write" or owner.get("code") != "write")
        ):
            raise ValueError("Нет разрешения участника")
        components = repo.get("components") or [
            dict(
                id=repo.get("component"), path=repo.get("path", "."), checks=repo.get("checks", [])
            )
        ]
        spec = by_id(components).get(work["component"])
        if not spec or not work["role"] or not work["reason"] or bool(work["paths"]) != write:
            raise ValueError("Проверьте компонент и область работы")
        scope = relative(spec["path"])
        for item in work["paths"]:
            target = relative(item)
            if (
                not target.parts
                or not target.is_relative_to(scope)
                or (root / target).resolve() != root / target
            ):
                raise ValueError("Путь вне компонента")
        commands = {c["name"]: c for c in spec["checks"]}
        if not work["checks"] or not set(work["checks"]) <= commands.keys():
            raise ValueError("Неизвестная проверка")
        for check in work["checks"]:
            entry = commands[check]
            relative(entry["cwd"])
            if not command(entry["argv"]):
                raise ValueError("Неверная команда")
        work.update(
            root=str(root),
            common=access.get("common", saved.get("common")),
            commands=[commands[c] for c in work["checks"]],
            allow_merge=project.storage == "local"
            and not project.stage
            and access.get("merge") is True
            and repo.get("push") == "local"
            and repo.get("stage") == "disabled",
        )
    snapshot = Path(".runs", "requirements", digest)
    target = control / snapshot
    if target.resolve() != target:
        raise ValueError("Подмена снимка")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        replace(target, approved.decode())
    if target.read_bytes() != approved:
        raise ValueError("Изменён снимок")
    return dict(
        ticket=ticket,
        snapshot=str(snapshot),
        requirements=digest,
        requirements_version=plan["requirements_version"],
        works=works,
    )


def start(plan: Data, work: Data, jobs: Data) -> Data:
    root = Path(work["root"])
    ticket = plan["ticket"]
    tree = root / ".claude/worktrees" / ticket
    branch = f"task/{ticket}"
    base = git(root, "rev-parse", "main")
    prior = next(
        (
            j
            for j in reversed(jobs.values())
            if j["common"] == work["common"] and j["mode"] == "change"
        ),
        None,
    )
    if work["mode"] == "check":
        job = dict(
            work,
            ticket=ticket,
            work=work["id"],
            run=secrets.token_hex(12),
            state="coded",
            base_sha=base,
            candidate_sha=base,
        )
        jobs[work["id"]] = job
        return job
    if tree.resolve() != tree:
        raise ValueError("Подмена дерева")
    if not prior:
        git(root, "worktree", "add", "-b", branch, str(tree), base)
    elif (
        prior["base_sha"] != base
        or git(tree, "rev-parse", "HEAD") != prior["candidate_sha"]
        or git(tree, "status", "--porcelain")
        or git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir") != work["common"]
        or git(tree, "branch", "--show-current") != branch
    ):
        raise ValueError("Изменилось дерево истории")
    if any((tree / path).resolve() != tree / path for path in work["paths"]):
        raise ValueError("Подмена пути в дереве истории")
    job = dict(work)
    job.update(
        **{k: v for k, v in plan.items() if k != "works"},
        work=work["id"],
        step="code",
        run=secrets.token_hex(12),
        base_sha=base,
        tree=str(tree),
        before=git(tree, "rev-parse", "HEAD"),
        state="running",
    )
    jobs[work["id"]] = job
    return job


def execute(project: Project, job: Data) -> None:
    requirements = (project.board.parent / job["snapshot"]).read_bytes()
    if sha256(requirements).hexdigest() != job["requirements"]:
        raise ValueError("Изменился снимок требований")
    prompt = (
        "Измени только назначенные пути без коммита. "
        "Верни JSON id=ticket, step, run_id=run, result=ok, files.\n"
        + json.dumps(job, ensure_ascii=False)
        + "\n"
        + requirements.decode()
    )
    with (project.common / (job["run"] + ".live")).open("x") as live:
        fcntl.flock(live, fcntl.LOCK_EX)
        workflow.execute_codex(
            Path(job["tree"]),
            prompt,
            diagnostics=False,
            live=live,
            durable=project.common / job["run"],
        )


def conflict(work: Data, active: list[Data]) -> Data:
    common = Path(work["common"])
    alias = common / "head"
    folded = alias.exists() and alias.samefile(common / "HEAD")

    def key(path: str) -> Path:
        return Path(unicodedata.normalize("NFD", path.casefold()) if folded else path)

    for other in active:
        if other["common"] != work["common"]:
            continue
        for path in sorted(work["paths"]):
            if any(
                key(path).is_relative_to(key(p)) or key(p).is_relative_to(key(path))
                for p in other["paths"]
            ):
                return dict(blocker=other["run"], path=path)
        if other["ticket"] == work["ticket"] and other["mode"] == work["mode"] == "change":
            return dict(blocker=other["run"], reason="Общее дерево")
    return {}


def verify_answer(job: Data, answer: Data) -> None:
    if (answer.get("id"), answer.get("run_id"), answer.get("step"), answer.get("result")) != (
        job["ticket"],
        job["run"],
        job["step"],
        "ok",
    ):
        raise ValueError("Ответ не соответствует назначению")


def collect(project: Project, job: Data) -> bool:
    marker = project.common / (job["run"] + ".live")
    if marker.is_file():
        with marker.open() as live:
            try:
                fcntl.flock(live, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
    output = project.common / job["run"]
    if not output.is_file() or output.is_symlink():
        raise ValueError(f"Нет подтверждения {job['run']}, резерв сохранён")
    answer = json.loads(output.read_text())
    verify_answer(job, answer)
    tree = Path(job["tree"])
    if (
        tree.resolve() != tree
        or git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir") != job["common"]
        or git(tree, "branch", "--show-current") != "task/" + job["ticket"]
        or git(tree, "rev-parse", "HEAD") != job["before"]
    ):
        raise ValueError("Изменилось дерево попытки")
    names = set(
        git(tree, "diff", "--name-only", "--no-renames", "-z", "HEAD").strip("\0").split("\0")
    )
    names.update(
        git(tree, "ls-files", "--others", "--exclude-standard", "-z").strip("\0").split("\0")
    )
    names.discard("")
    if (
        not names
        or names != set(answer["files"])
        or any(
            not any(relative(name).is_relative_to(path) for path in job["paths"]) for name in names
        )
    ):
        raise ValueError("Изменения вне назначения")
    git(tree, "--literal-pathspecs", "add", "--", *sorted(names))
    git(tree, "commit", "-m", job["ticket"] + " " + job["run"])
    job.update(state="coded", candidate_sha=git(tree, "rev-parse", "HEAD"))
    return True


def candidate(job: Data) -> str:
    tree = Path(job["tree"])
    if (
        tree.resolve() != tree
        or git(tree, "rev-parse", "HEAD") != job["candidate_sha"]
        or git(tree, "status", "--porcelain")
        or git(tree, "branch", "--show-current") != "task/" + job["ticket"]
        or git(tree, "rev-parse", "--path-format=absolute", "--git-common-dir") != job["common"]
    ):
        raise ValueError("Изменился кандидат")
    return git(tree, "rev-parse", "HEAD^{tree}")


def check(project: Project, record: Data, live: TextIO, publish: Callable[[], None]) -> None:
    jobs = record["jobs"]
    changes = {job["common"]: job for job in jobs.values() if job["mode"] == "change"}
    rows: list[Data] = record.setdefault("rows", [])
    tasks: list[tuple[Data, Data]] = []
    for work in record["plan"]["works"]:
        job = jobs[work]
        sha = changes.get(job["common"], job)["candidate_sha"]
        for entry in job["commands"]:
            if len(rows) == len(tasks):
                row = {k: job[k] for k in ("repository", "component", "role", "reason", "mode")}
                row.update(
                    candidate_sha=sha,
                    check_name=entry["name"],
                    check_status="pending",
                    merge="pending" if job["mode"] == "change" else "disabled",
                    push="disabled",
                    branch="main",
                    stage="disabled",
                    next_actor="исполнитель " + job["component"],
                )
                rows.append(row)
            tasks.append((job, entry))
    for row, (job, entry) in zip(rows, tasks, strict=True):
        if row["check_status"] in ("passed", "failed"):
            continue
        row["check_status"] = "running"
        publish()
        sha = row["candidate_sha"]
        archive = probe.snapshot(Path(job["root"]), sha)
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(tree, filter="data")
            cwd = tree / entry["cwd"]
            if cwd.resolve() != cwd:
                raise ValueError("Каталог проверки вне снимка")
            result = subprocess.run(
                entry["argv"],
                cwd=cwd,
                env=environment(),
                capture_output=True,
                timeout=300,
                pass_fds=(live.fileno(),),
            )
        row.update(
            check_status="passed" if not result.returncode else "failed",
            report=f"{entry['name']} {sha}\n"
            + (result.stdout + result.stderr).decode(errors="replace"),
            next_actor="ревьюер",
        )
        publish()
    if any(row["check_status"] != "passed" for row in rows):
        record["phase"] = "failed"
        return
    if len(changes) != 1 or not next(iter(changes.values()))["allow_merge"]:
        record["phase"] = "checked"
        return
    job = next(iter(changes.values()))
    tree_sha = candidate(job)
    if "review_run" not in record:
        record["review_run"] = secrets.token_hex(12)
        publish()
    review = dict(
        job,
        step="code-review",
        run=record["review_run"],
        works=list(record["plan"]["works"].values()),
    )
    prompt = (
        "Проверь все изменения от base_sha. Верни JSON id=ticket, step, run_id=run, "
        "result=ok, sha, verdict (accept/reject), report.\n"
    )
    output = project.common / review["run"]
    if not output.exists():
        workflow.execute_codex(
            Path(job["tree"]),
            prompt + json.dumps(review),
            diagnostics=False,
            live=live,
            durable=output,
        )
    answer = json.loads(output.read_text())
    verify_answer(review, answer)
    record["review"] = answer
    if (
        answer.get("sha") != job["candidate_sha"]
        or answer.get("verdict") != "accept"
        or not answer.get("report")
    ):
        record["phase"] = "failed"
        return
    record["operation"] = dict(
        run=review["run"],
        base_sha=job["base_sha"],
        sha=job["candidate_sha"],
        tree=tree_sha,
        work=job["work"],
    )
    record["phase"] = "merging"


def merge(record: Data) -> None:
    op = record["operation"]
    job = record["jobs"][op["work"]]
    root = Path(job["root"])
    head = git(root, "rev-parse", "main")
    if any(
        git(Path(item["root"]), "rev-parse", "main") != item["base_sha"]
        for item in record["jobs"].values()
        if item["common"] != job["common"]
    ):
        raise ValueError("Изменился проверенный потребитель")
    if head == op["base_sha"]:
        if candidate(job) != op["tree"]:
            raise ValueError("Изменилось дерево после ревью")
        head = local_delivery.merge(root, op)
    if (
        not head
        or git(root, "show", "-s", "--format=%P%n%T%n%B", head)
        != f"{op['base_sha']} {op['sha']}\n{op['tree']}\nPortable-Board-Run: {op['run']}"
        or git(root, "status", "--porcelain")
    ):
        raise ValueError("Не подтверждено слияние")
    for row in record["rows"]:
        if row["mode"] == "change":
            row.update(main_sha=head, merge="confirmed", next_actor="владелец")
    record["phase"] = "done"
