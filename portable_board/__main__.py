"""Локальная доска проекта."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import parse_qs, urlsplit

from cards import board_view, fields, histories, is_story, read_card, worktrees
from checks import gate, merge
from coordinator import queue
from project import PACKAGE, Project, git, is_object, load, locked, prepare
from timeline import timeline
from workflow import approve, brief, claude, codex, create, done

if TYPE_CHECKING:
    from . import set_delivery
    from .compatibility import read_compatibility
    from .probe import repositories
else:
    import set_delivery
    from compatibility import read_compatibility
    from probe import repositories


def stage_view(mode: str, check: set_delivery.Data) -> dict[str, object]:
    return dict(
        mode=mode,
        expected=check.get("expected", {}),
        actual=check.get("actual", {}),
        result=check.get("result", "pending"),
        stopped=check.get("stopped", False),
        reason=check.get("reason", ""),
    )


def add_set_result(
    project: Project, rows: list[dict[str, object]], meta: dict[str, str], ticket: str
) -> None:
    try:
        record = json.loads(meta["set_admission"])
        state = set_delivery.snapshot(record, meta["set_delivery"])
        if record["ticket"] != ticket or record["common"] != dict(
            status="green", set_id=record["set_id"]
        ):
            return
        profile = json.loads((project.board / "project.json").read_text())
        names = {r["id"]: r.get("name") for r in profile.get("participants", [])}
        common = state.get("settings", [{"mode": "disabled"}])[0]
        first = True
        for item in state["participants"]:
            key = item["id"]
            address = item.get("address", "")
            if not re.fullmatch(r"[\w.-]*", address):
                address = ""
            matches = [r for r in rows if r["repository"] == key]
            if not matches:
                matches.append({"repository": key})
                rows.extend(matches)
            for row in matches:
                row.update(
                    id=key,
                    common_check="green",
                    delivery=dict(
                        name=names.get(key) or key,
                        remote="origin",
                        branch="main",
                        address=address,
                        status=item["status"],
                        reason=item.get("reason", ""),
                    ),
                )
                row["stage"] = stage_view(item["stage"], state.get("stages", {}).get(key, {}))
                if first:
                    row["common_stage"] = stage_view(common["mode"], state.get("common_stage", {}))
                    first = False
                if item.get("main_sha"):
                    row["main_sha"] = item["main_sha"]
    except set_delivery.ERRORS:
        return


def add_local_result(rows: list[dict[str, object]], raw: str, ticket: str) -> None:
    try:
        record = json.loads(raw)
    except ValueError:
        return
    if not is_object(record) or record.get("ticket") != ticket or record.get("phase") != "done":
        return
    repo, head = record.get("participant"), record.get("main_sha")
    if (
        not isinstance(repo, str)
        or not repo
        or not isinstance(head, str)
        or not re.fullmatch("[0-9a-f]{40}", head)
        or record.get("push") != "local"
        or record.get("stage") != "disabled"
    ):
        return
    row: dict[str, object] | None = next((r for r in rows if r["repository"] == repo), None)
    if row is None:
        row = {"repository": repo}
        rows.append(row)
    row.update(id=repo, main_sha=head, push="local", stage="disabled")


def serve(
    project: Project,
    port: int,
    connected: bool = False,
    view: dict[str, Any] | None = None,
    ready: Callable[[str], None] | None = None,
) -> None:
    config = (
        json.loads((project.board / "board.json").read_text()) | {"recovery": view}
        if view
        else prepare(project)
    )
    restored: dict[str, list[dict[str, object]]] = {}
    if view and (project.board / "recovery.json").exists():
        for attempt in json.loads((project.board / "recovery.json").read_text())["attempts"]:
            for row in attempt["participants"]:
                restored.setdefault(attempt["ticket"], []).append(
                    dict(
                        restored=True,
                        repository=row["id"],
                        sha=row["sha"],
                        merge=row.get("merge", "unknown"),
                        push=row.get("push", "unknown"),
                    )
                )
    if project.repository_count:
        config.update(
            revision=project.revision,
            repository_count=project.repository_count,
            storage=project.storage,
        )
    identity = hashlib.sha256(bytes(project.board.parent)).hexdigest()
    html = (PACKAGE / "index.html").read_bytes().replace(b"veasy-board-", identity.encode() + b"-")

    if project.repository_count:
        html = html.replace(b'id="welcome" hidden', b'id="welcome"')

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            try:
                self.read_page()
            except (OSError, ValueError) as exc:
                self.send_json({"error": str(exc)}, 409)

        def read_page(self) -> None:
            url = urlsplit(self.path)
            if url.path == "/":
                self.respond(html, "text/html")
            elif url.path == "/api/board":
                value = parse_qs(url.query).get("done", ["20"])[0]
                if not re.fullmatch("[0-9]{1,9}", value):
                    self.send_error(400)
                    return
                with locked(project):
                    current = config
                    if project.storage == "remote":
                        from storage import status

                        current = config | {"sync": status(project)}
                    board = board_view(project, current, int(value))
                self.send_json(board)
            elif match := re.fullmatch("/api/(ticket|flow)/([^/]+)", url.path):
                route, ticket = match.groups()
                path = project.board / "tickets" / f"{ticket}.md"
                if not project.valid_id(ticket):
                    self.send_error(404)
                    return
                with locked(project):
                    if path.is_symlink() or not path.is_file():
                        result = None
                    else:
                        card = read_card(
                            path, worktrees(project), histories(project).get(ticket), project
                        )
                        result = (
                            timeline(project, card, config)
                            if route == "flow"
                            else {k: card[k] for k in ("id", "version", "body", "linked")}
                        )
                        if route == "ticket" and is_story(fields(path)[0]):
                            rows = (
                                restored.get(ticket, []) if view else repositories(project, ticket)
                            )
                            compatibility = read_compatibility(project, ticket)
                            if compatibility is not None:
                                result["compatibility"] = compatibility
                            meta, _ = fields(path)
                            if meta.get("set_delivery"):
                                add_set_result(project, rows, meta, ticket)
                            elif meta["status"] == "done" and meta.get("local_merge"):
                                add_local_result(rows, meta["local_merge"], ticket)
                            if card.get("repository_story"):
                                result["repositories"] = [*card["repositories"], *rows]
                                result["stage"] = card["stage"]
                            elif rows:
                                result["repositories"] = rows
                if result is None:
                    self.send_error(404)
                else:
                    self.send_json(result)
            else:
                self.send_error(404)

        def do_POST(self) -> None:
            if view:
                self.send_json({"error": "Только просмотр"}, 403)
                return
            host = f"127.0.0.1:{server.server_port}"
            if self.headers.get("Host") != host or self.headers.get("Origin") != "http://" + host:
                self.send_json({"error": "Чужой источник"}, 403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if (
                    self.path != "/api/move"
                    or self.headers.get_content_type() != "application/json"
                    or not 0 < size <= 65536
                ):
                    raise ValueError("Нужен JSON для /api/move")
                match json.loads(self.rfile.read(size)):
                    case {"ids": [str(ticket)], "status": str(status)}:
                        pass
                    case _:
                        raise ValueError("Нужны status и ids одного эпика")
            except ValueError as exc:
                self.send_json({"error": str(exc)}, 400)
                return
            try:
                if status != "todo":
                    raise ValueError("Разрешён только переход в Todo")
                approve(project, ticket)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, 409)
                return
            self.send_json({})

        def send_json(self, data: object, status: int = 200) -> None:
            self.respond(json.dumps(data).encode(), "application/json", status)

        def respond(self, data: bytes, mime: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        link = f"http://127.0.0.1:{server.server_port}/"
        if ready:
            ready(link)
        elif connected:
            print(
                json.dumps(
                    dict(
                        state="ready",
                        resource=str(project.board),
                        next="Откройте доску",
                        reason="",
                        link=link,
                        revision=project.revision,
                        board_id=identity,
                    )
                ),
                flush=True,
            )
        else:
            print(link, flush=True)
        server.serve_forever()


def main() -> None:
    args = argparse.Namespace()

    class BoardParser(argparse.ArgumentParser):
        def error(self, message: str) -> NoReturn:
            if args.command in ("connect", "diagnose") and args.project is not None:
                print(
                    json.dumps(
                        dict(ok=False, error=f"{args.project}: {message}"), ensure_ascii=False
                    )
                )
                raise SystemExit(2)
            super().error(message)

    parser = BoardParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("bootstrap")
    new = commands.add_parser("create")
    for field in ("key", "title", "readme"):
        new.add_argument("--" + field, required=True)
    source = new.add_mutually_exclusive_group(required=True)
    source.add_argument("--epic")
    source.add_argument("--parent")
    commands.add_parser("merge").add_argument("ticket")
    commands.add_parser("gate").add_argument("ticket")
    commands.add_parser("brief").add_argument("ticket")
    for action in ("done", "claude", "codex"):
        command = commands.add_parser(action)
        command.add_argument("ticket")
        command.add_argument("--run", required=True)
    commands.add_parser("diagnose")
    connect = commands.add_parser("connect", allow_abbrev=False)
    connect.add_argument("--run", type=Path, required=True)
    connect.add_argument("--snapshot", required=True)
    connect.add_argument("--pilot", type=Path, required=True)
    connect.add_argument("--writers-stopped", action="store_true")
    upgrade = commands.add_parser("update", allow_abbrev=False)
    upgrade.add_argument("--source", required=True)
    upgrade.add_argument("--revision", required=True)
    work = commands.add_parser("queue")
    work.add_argument("--follow", action="store_true")
    work.add_argument("--ticket")
    work.add_argument("--run")
    choice = work.add_mutually_exclusive_group()
    choice.add_argument("--answer")
    choice.add_argument("--agree-design", action="store_true")
    choice.add_argument("--agree-map", action="store_true")
    choice.add_argument("--return", dest="reason")
    choice.add_argument("--paths", nargs=3, metavar=("ID", "RUN", "JSON"))
    choice.add_argument("--pause", action="store_true")
    choice.add_argument("--resume", nargs="?", const="")
    choice.add_argument("--ready", action="store_true")
    wait = commands.add_parser("wait")
    wait.add_argument("ticket")
    wait.add_argument("--step", required=True)
    wait.add_argument("--why", choices=["machine"], required=True)
    wait.add_argument("--note", default="")
    parser.parse_args(namespace=args)
    if (
        args.command == "queue"
        and args.follow
        and (args.ready or args.paths or args.pause or args.resume is not None)
    ):
        parser.error("--follow несовместим с --ready, --paths, --pause и --resume")
    if args.command in ("diagnose", "connect", "wait"):
        import veasy

        veasy.run(args)
        return
    if args.command == "bootstrap":
        from bootstrap import bootstrap

        bootstrap(args.project, serve)
        return
    if not args.project.is_absolute() or not 0 <= args.port <= 65535:
        parser.error("Нужны абсолютный путь проекта и порт 0–65535")
    try:
        if args.command == "update" and (
            os.environ.get("PORTABLE_WORKER")
            or Path.cwd().is_relative_to(args.project / ".claude/worktrees")
        ):
            raise ValueError("Только владелец обновляет доску")
        project = load(
            args.project,
            queue=args.command == "queue",
            recover_update=args.command in ("queue", "update", None),
        )
        if not args.command:
            serve(project, args.port)
            return
        if args.command == "codex":
            cwd = Path.cwd()
            common = git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if Path(common) != project.common:
                raise ValueError(f"Чужое рабочее дерево: {cwd}")
        if (
            args.command == "update"
            or args.command == "queue"
            and (args.pause or args.resume is not None)
        ):
            if os.environ.get("PORTABLE_WORKER") or Path.cwd().is_relative_to(
                project.board.parent / ".claude/worktrees"
            ):
                raise ValueError("Только владелец управляет паузой")
        if args.command == "update":
            from update import update

            update(project, args.source, args.revision.lower())
            return
        prepare(project)
        if args.command == "queue":
            action = (
                "answer"
                if args.answer is not None
                else "return"
                if args.reason is not None
                else "agree-design"
                if args.agree_design
                else "agree-map"
                if args.agree_map
                else ""
            )
            value = (args.answer or args.reason or "").strip()
            if action:
                if (
                    not args.ticket
                    or not args.run
                    or (action in ("answer", "return") and not value)
                ):
                    raise ValueError("Нужны --ticket, --run и непустое решение")
            elif args.ticket is not None or args.run is not None:
                raise ValueError("Нет решения владельца")
            if args.follow:
                from runner import follow

                follow(project, args.ticket or "", args.run or "", action, value)
                return
            queue(
                project,
                args.ticket or "",
                args.run or "",
                action,
                value,
                args.ready,
                args.paths,
                args.pause,
                args.resume,
            )
            from project import updating

            if updating(project):
                from update import continue_update

                continue_update(project)
            return
        if args.command == "merge":
            merge(project, args.ticket)
            return
        if args.command == "gate":
            raise SystemExit(gate(project, args.ticket))
        if args.command == "create":
            result = create(project, args.key, args.title, args.readme, args.epic, args.parent)
        elif args.command == "brief":
            result = brief(project, args.ticket)
        elif args.command == "done":
            result = done(project, args.ticket, args.run)
        elif args.command == "codex":
            result = codex(project, args.ticket, args.run)
        else:
            result = claude(project, args.ticket, args.run)
        print(json.dumps(result))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
