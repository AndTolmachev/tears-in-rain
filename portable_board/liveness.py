#!/usr/bin/env python3
"""Отметки живости исполнителя (VE-683): ставит обвязка, а не агент.

Хуки `.claude/settings.json`: `PreToolUse`, `PostToolUse` (async), `SubagentStop`, `SessionEnd` →
файл `<общий .git>/veasy-alive/<agent_id или session_id>.json` — последняя отметка исполнителя,
запись атомарная. Тикет, шаг и попытка — из первой строки задания в транскрипте субагента; задание
лежит в файле — из его первой строки; транскрипт ещё пуст — повтор на следующей отметке. В журнал
потока отметки `pre` и `post` не попадают: Monitor на них не просыпается. Сбой молчит и пишется в
`hooks.log`.

Исполнитель остановился, а попытка открыта — событие `exit` журнала потока (VE-704): отметка пишется
первой, сбой записи её не теряет. Субагент с незавершённой фоновой задачей не вышел: он проснётся на
её уведомлении, `SubagentStop` тут — конец хода, а не конец работы.

Возраст отметки — по `time.monotonic()`: сон ноутбука не считается, уменьшение значит перезагрузку.
Пропуск отметки — не смерть исполнителя: за порогом вердикт «неизвестно», и его разбирает
`step.py recover`. Только стандартная библиотека: хук идёт и системным python3.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flow  # noqa: E402 — основная папка, scripts/flow.py

ALIVE_MINUTES = 60  # отметки нет дольше — живость не подтверждена: дольше идут только сквозные
KEEP_DAYS = 7  # отметки старше убираются
ALIVE_DIR_ENV = "VEASY_ALIVE_DIR"
ALIVE_REL = ".git/veasy-alive"
MARK_MARGIN = 1  # секунды: время события журнала округлено вниз до секунды, отметки — нет
COMMAND_CHARS = 160  # команда в отметке и строке «идёт» — обрезается
TICKET = re.compile(r"\bVE-\d+\b")
STEP = re.compile(r"шаг `([\w:-]+)`")
RUN = re.compile(r"попытка ([0-9a-f]+)")
BRIEF_FILE = re.compile(r"(/\S+)")
NOTICE_ID = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")  # уведомление о фоновой задаче
BACKGROUND_TOOLS = ("Monitor", "Agent")  # всегда идут в фоне: своего `run_in_background` нет
ASYNC_AGENT = "Async agent launched"  # результат `Agent`, ушедшего в фон
HANDBACK = "SubagentHandback"  # отчёт вызывающему: ход субагента кончен
WAITS_BACKGROUND = "ждёт фоновую задачу"
SUBAGENT_STOP, SESSION_END = "subagent-stop", "session-end"
TRANSCRIPT_HEAD = 50  # строк транскрипта: первое задание — в самом начале

ALIVE, STOPPED, UNKNOWN, NEW = "alive", "stopped", "unknown", "new"
# окружение запуска headless (VE-742, scripts/headless.py): основная сессия — исполнитель шага
HEADLESS_TICKET_ENV, HEADLESS_STEP_ENV, HEADLESS_ATTEMPT_ENV = (
    "VEASY_HEADLESS_TICKET",
    "VEASY_HEADLESS_STEP",
    "VEASY_HEADLESS_ATTEMPT",
)


@dataclass(frozen=True)
class Mark:
    """Последняя отметка исполнителя."""

    at: float = 0.0
    mono: float = 0.0
    session: str = ""
    agent: str = ""
    ticket: str = ""
    step: str = ""
    run: str = ""
    stopped: bool = False
    command: str = ""  # идёт команда: отметка `pre` без `post`
    transcript: str = ""  # транскрипт исполнителя: его хвост читает оркестратор на вышедшем сроке
    execution: str = ""  # запись запуска Codex; содержит свидетельства о группе процессов


@dataclass(frozen=True)
class Life:
    """Вердикт по живости попытки."""

    state: str
    minutes: int
    text: str


def alive_dir(cwd: Path | None = None) -> Path | None:
    explicit = os.environ.get(ALIVE_DIR_ENV, "").strip()
    if explicit:
        return Path(explicit)
    project = os.environ.get("CLAUDE_PROJECT_DIR", "").strip()
    main = flow.main_folder(cwd or (Path(project) if project else None))
    return main / ALIVE_REL if main else None


def _read(path: Path) -> Mark | None:
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    fields = cast("dict[str, Any]", raw)
    try:
        return Mark(
            float(fields.get("at", 0.0)),
            float(fields.get("mono", 0.0)),
            str(fields.get("session", "")),
            str(fields.get("agent", "")),
            str(fields.get("ticket", "")),
            str(fields.get("step", "")),
            str(fields.get("run", "")),
            bool(fields.get("stopped", False)),
            str(fields.get("command", "")),
            str(fields.get("transcript", "")),
            str(fields.get("execution", "")),
        )
    except (TypeError, ValueError):
        return None


def read_marks(root: Path | None = None) -> list[Mark]:
    """Все отметки; папки нет — пусто."""
    directory = alive_dir(root)
    if directory is None or not directory.is_dir():
        return []
    return [m for m in (_read(p) for p in sorted(directory.glob("*.json"))) if m is not None]


def _write(path: Path, mark: Mark) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(asdict(mark), fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise


def put_execution(root: Path, ticket: str, step: str, run: str, path: Path) -> None:
    """Связывает отметку живости с записью запуска до старта исполнителя Codex."""
    directory = alive_dir(root)
    if directory is None:
        raise OSError("папка отметок живости неизвестна")
    directory.mkdir(parents=True, exist_ok=True)
    mark = Mark(
        at=time.time(),
        mono=time.monotonic(),
        ticket=ticket,
        step=step,
        run=run,
        execution=str(path),
    )
    _write(directory / f"codex-{run}.json", mark)


def prune(directory: Path, now: float) -> None:
    """Отметки старше `KEEP_DAYS` — вон; зовётся на первой отметке исполнителя, не на каждой."""
    for path in directory.glob("*.json"):
        if now - path.stat().st_mtime > KEEP_DAYS * 86400:
            path.unlink(missing_ok=True)


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


def _task_of(path: Path) -> tuple[str, str, str]:
    """(тикет, шаг, попытка) из первой строки задания; задание в файле — из его первой строки."""
    from transcript_reader import is_prompt, records, text_of

    with path.open(encoding="utf-8", errors="replace") as fh:
        lines = list(islice(fh, TRANSCRIPT_HEAD))
    line = _first_line(next((text_of(r) for r in records(lines) if is_prompt(r)), ""))
    if not TICKET.search(line):
        named = BRIEF_FILE.search(line)
        target = Path(named[1]) if named else None
        if target is not None and target.is_file():
            line = _first_line(target.read_text(encoding="utf-8", errors="replace"))
    ticket, step, run = TICKET.search(line), STEP.search(line), RUN.search(line)
    return (ticket[0] if ticket else "", step[1] if step else "", run[1] if run else "")


def _agent_transcript(data: dict[str, Any], agent: str) -> Path | None:
    named = str(data.get("agent_transcript_path") or "")
    if named:
        return Path(named)
    main = str(data.get("transcript_path") or "")
    if not main or not agent:
        return None
    path = Path(main)
    if path.stem.startswith("agent-"):
        return path
    return path.parent / path.stem / "subagents" / f"agent-{agent}.jsonl"


def _command(kind: str, data: dict[str, Any]) -> str:
    if kind != "pre":
        return ""
    tool = data.get("tool_input")
    if not isinstance(tool, dict):
        return ""
    text = cast("dict[str, Any]", tool).get("command")
    return " ".join(text.split())[:COMMAND_CHARS] if isinstance(text, str) else ""


def pending_background(path: Path) -> list[str]:
    """Фоновые вызовы транскрипта без признака конца: id по порядку; нет файла — пусто.

    Вызовы берутся только из `assistant`: записи `api-request-blob` копируют те же вызовы. Конец —
    `SubagentHandback` (исполнитель отчитался, ждать нечего) или более поздняя запись любого вида с
    `<tool-use-id>`: уведомление приходит и сообщением, и вложением. `Agent` с настоящим результатом
    вместо `ASYNC_AGENT` шёл не в фоне. `Monitor` уведомляет по id задачи, а не вызова: держит до
    отчёта или порога живости — ошибка в безопасную сторону."""
    pending: list[str] = []
    agents: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            rec: Any = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        fields = cast("dict[str, Any]", rec)
        message: Any = fields.get("message")
        content: Any = (
            cast("dict[str, Any]", message).get("content") if isinstance(message, dict) else None
        )
        blocks = cast("list[Any]", content) if isinstance(content, list) else []
        if fields.get("type") != "assistant":
            noticed = NOTICE_ID.findall(line) + _finished_agents(blocks, agents)
            pending = [x for x in pending if x not in noticed]
            continue
        if any(_tool_name(b) == HANDBACK for b in blocks):
            return []
        for block in blocks:
            found = _background_id(block)
            pending += found
            if found and _tool_name(block) == "Agent":
                agents.update(found)
    return pending


def _tool_name(block: Any) -> str:
    return str(cast("dict[str, Any]", block).get("name")) if isinstance(block, dict) else ""


def _finished_agents(blocks: list[Any], agents: set[str]) -> list[str]:
    """Вызовы `Agent`, вернувшие настоящий результат, а не отметку запуска в фоне."""
    out: list[str] = []
    for block in blocks:
        result = cast("dict[str, Any]", block) if isinstance(block, dict) else {}
        used = str(result.get("tool_use_id"))
        if used in agents and ASYNC_AGENT not in json.dumps(result.get("content")):
            out.append(used)
    return out


def _background_id(block: Any) -> list[str]:
    if not isinstance(block, dict):
        return []
    use = cast("dict[str, Any]", block)
    if use.get("type") != "tool_use":
        return []
    tool: Any = use.get("input")
    flag = isinstance(tool, dict) and bool(cast("dict[str, Any]", tool).get("run_in_background"))
    return [str(use.get("id"))] if flag or use.get("name") in BACKGROUND_TOOLS else []


def other_at_work(marks: Iterable[Mark], ticket: str, at: float) -> bool:
    """На момент `at` по тикету работает субагент: не остановлен, отметка не старше порога живости
    или новее. Исполнитель в долгой команде новых отметок не ставит, поэтому остановка соседа той
    же сессии — ещё не выход; мёртвый без `SubagentStop` разбирается как «неизвестно» (UC-4)."""
    return any(
        m.ticket == ticket and m.agent and not m.stopped and m.at > at - ALIVE_MINUTES * 60
        for m in marks
    )


def _write_exits(kind: str, mark: Mark, before: list[Mark], root: Path | None, at: float) -> None:
    """`exit` на открытые попытки остановившегося: субагент с шагом в задании — его тикета, конец
    сессии — все её. Субагент без шага — помощник, а не исполнитель.

    Кандидат — попытка этой сессии, идёт `start`, без живого процесса, не `gate:*`; по тикету не
    работает другой субагент; выход той же попытки без отметки после него не повторяется — хук
    зовут и на дубле одного конца."""
    import attempts  # лениво: attempts импортирует liveness

    events: list[Any] = attempts.read_events(root)
    tickets = [mark.ticket] if kind == SUBAGENT_STOP else sorted({e.ticket for e in events})
    if kind == SUBAGENT_STOP and not (mark.ticket and mark.step):
        return
    marks = read_marks(root)
    newest = max((m.at for m in before), default=0.0)
    for ticket in tickets:
        if other_at_work(marks, ticket, at):
            continue
        mine = [e for e in events if e.ticket == ticket]
        for step in dict.fromkeys(e.step for e in mine):
            cur = attempts.current(mine, ticket, step)
            if (
                cur is None
                or step.startswith("gate:")
                or cur.actor != mark.session
                or cur.last_event != "start"
                or (cur.pid and pid_alive(cur.pid))
            ):
                continue
            exits = [e.at for e in mine if e.event == flow.EXIT and e.run_id == cur.run_id]
            if exits and newest <= max(exits) + MARK_MARGIN:
                continue
            flow.write(
                flow.make_event(
                    ticket,
                    step,
                    flow.EXIT,
                    note=kind,
                    at=datetime.fromtimestamp(at),
                    actor_=mark.session,
                    run_id=cur.run_id,
                ),
                root,
            )


def put(
    kind: str,
    data: dict[str, Any],
    cwd: Path | None = None,
    *,
    now: float | None = None,
    mono: float | None = None,
) -> None:
    """Отметка `pre`, `post`, `subagent-stop` или `session-end`."""
    directory = alive_dir(cwd)
    if directory is None:
        return
    session = str(data.get("session_id") or "")
    named = str(data.get("agent_transcript_path") or "")
    agent = str(data.get("agent_id") or "") or Path(named).stem.removeprefix("agent-")
    key = agent or session
    if not key:
        return
    directory.mkdir(parents=True, exist_ok=True)
    at = time.time() if now is None else now
    tick = time.monotonic() if mono is None else mono
    path = directory / f"{key}.json"
    old = _read(path)
    if old is None:
        prune(directory, at)
    ticket, step, run = (old.ticket, old.step, old.run) if old else ("", "", "")
    if not agent and os.environ.get(HEADLESS_TICKET_ENV):  # сессия headless (VE-742)
        ticket = os.environ[HEADLESS_TICKET_ENV]
        step = os.environ.get(HEADLESS_STEP_ENV, "")
        run = os.environ.get(HEADLESS_ATTEMPT_ENV, "")
    if agent and not ticket:
        transcript = _agent_transcript(data, agent)
        if transcript is not None and transcript.is_file():
            ticket, step, run = _task_of(transcript)
    stops = kind in (SUBAGENT_STOP, SESSION_END)
    command = _command(kind, data)
    if kind == SUBAGENT_STOP and agent:
        transcript = _agent_transcript(data, agent)
        if transcript is not None and pending_background(transcript):
            stops, command = False, WAITS_BACKGROUND
    before = [old] if old and kind == SUBAGENT_STOP else []
    if kind == SESSION_END:
        before = [m for m in read_marks(cwd) if m.session == session]
    trail = _agent_transcript(data, agent) if agent else data.get("transcript_path")
    trail = str(trail or (old.transcript if old else ""))
    mark = Mark(at, tick, session, agent, ticket, step, run, stops, command, trail)
    _write(path, mark)
    if kind == SESSION_END:
        for other in directory.glob("*.json"):
            sibling = _read(other)
            if (
                other != path
                and sibling is not None
                and sibling.session == session
                and not sibling.stopped
            ):
                _write(other, replace(sibling, stopped=True, command=""))
    if stops:  # отметка уже на диске: сбой журнала её не теряет
        try:
            _write_exits(kind, mark, before, cwd, at)
        except Exception as exc:  # noqa: BLE001 — хук не останавливает ход исполнителя
            from flow_tokens import hook_log

            hook_log(None, f"liveness {kind} exit", data, f"сбой: {exc}")


def mark_for(
    marks: Iterable[Mark], ticket: str, step: str, run: str, actor: str, since: float
) -> Mark | None:
    """Отметка исполнителя попытки, начатой в `since`: субагент этого шага и этой попытки; чужая
    попытка — не его отметка, отметка без номера старше начала — исполнитель прошлого запуска, а не
    этого. Субагента нет — основная сессия, начавшая шаг (шаг без субагента)."""
    pool = list(marks)
    mine = [m for m in pool if m.ticket == ticket and m.step == step and _of_run(m, run, since)]
    if not mine:
        mine = [m for m in pool if actor and m.session == actor and not m.agent]
    return max(mine, key=lambda m: m.at) if mine else None


def _of_run(mark: Mark, run: str, since: float) -> bool:
    if run and mark.run == run:
        return True
    return (not run or not mark.run) and mark.at >= since


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def group_alive(pid: int) -> bool:
    """Есть ли группа процессов `pid`: дети запуска `merge.py` живут дольше него (`setsid`). На
    macOS группа из одних зомби отвечает EPERM, поэтому любая ошибка — «группы нет»."""
    if pid <= 0:
        return False
    try:
        os.killpg(pid, 0)
    except OSError:
        return False
    return True


def process_start(pid: int) -> str:
    """Штамп процесса для проверки PID, который мог достаться новому процессу."""
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return " ".join(result.stdout.split()) if result.returncode == 0 else ""


def execution_life(mark: Mark) -> Life:
    """Состояние запуска Codex по записи и группе, в том числе после выхода обёртки."""
    try:
        record = json.loads(Path(mark.execution).read_text(encoding="utf-8"))
        if tuple(record[k] for k in ("ticket", "step", "run_id")) != (
            mark.ticket,
            mark.step,
            mark.run,
        ):
            raise ValueError("чужая попытка")
        pid = int(record["pid"])
        stamp = str(record["process_start"])
        state = record["state"]
    except (OSError, TypeError, ValueError, KeyError):
        return Life(UNKNOWN, 0, "запись запуска Codex недоступна")
    if state == "launch-failed":
        return Life(STOPPED, 0, "исполнитель Codex не запустился")
    if pid <= 0:
        return Life(UNKNOWN, 0, "Codex: запуск без подтверждённого PID")
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return Life(STOPPED, 0, f"группа Codex {pid} завершилась")
    except PermissionError:
        return Life(UNKNOWN, 0, f"Codex: нет доступа для проверки группы {pid}")
    current = process_start(pid)
    if current and stamp and current == stamp:
        return Life(ALIVE, 0, f"процесс Codex {pid} жив")
    if not current and not pid_alive(pid):
        return Life(ALIVE, 0, f"лидер Codex {pid} завершился, группа жива")
    return Life(UNKNOWN, 0, f"Codex: личность процесса {pid} не подтверждена")


def life(
    attempt: Any,
    marks: Iterable[Mark],
    now: float | None = None,
    mono: float | None = None,
) -> Life:
    """Вердикт по попытке (`attempts.Attempt`): процесс команды, затем отметка, затем старт."""
    at = time.time() if now is None else now
    tick = time.monotonic() if mono is None else mono
    if attempt.pid:
        if pid_alive(attempt.pid):
            return Life(ALIVE, 0, f"процесс {attempt.pid} жив")
        if group_alive(attempt.pid):
            return Life(ALIVE, 0, f"процесс {attempt.pid} завершился, группа жива")
        return Life(STOPPED, 0, f"процесс {attempt.pid} завершился")
    mark = mark_for(marks, attempt.ticket, attempt.step, attempt.run_id, attempt.actor, attempt.at)
    if mark is None:
        minutes = int((at - attempt.at) / 60)
        if minutes <= ALIVE_MINUTES:
            return Life(NEW, minutes, f"отметки ещё нет (старт {minutes} мин)")
        return Life(UNKNOWN, minutes, f"живость не подтверждена: {minutes} мин")
    if tick < mark.mono:
        return Life(STOPPED, 0, "перезагрузка после отметки")
    if mark.execution:
        return execution_life(mark)
    minutes = int((tick - mark.mono) / 60)
    if mark.stopped:
        return Life(STOPPED, minutes, f"исполнитель остановлен (отметка {minutes} мин)")
    if minutes > ALIVE_MINUTES:
        return Life(UNKNOWN, minutes, f"живость не подтверждена: {minutes} мин")
    if mark.command:
        return Life(ALIVE, minutes, f"команда жива (отметка {minutes} мин): {mark.command}")
    return Life(ALIVE, minutes, f"исполнитель жив (отметка {minutes} мин)")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    kind = args[0] if args else ""
    data: dict[str, Any] = {}
    try:
        raw: Any = json.load(sys.stdin)
        if isinstance(raw, dict):
            data = cast("dict[str, Any]", raw)
        put(kind, data)
    except Exception as exc:  # noqa: BLE001 — хук не останавливает ход исполнителя
        from flow_tokens import hook_log

        hook_log(None, f"liveness {kind}", data, f"сбой: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
