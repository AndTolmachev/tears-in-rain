#!/usr/bin/env python3
"""Попытки шага доски (VE-683): счёт по журналу потока и единая операция перехода под замком.

Попытка — от `start` шага до его `done`: свой `run_id`, исход `completed`, `cancelled` или
`interrupted`. Старый журнал не переписывается и читается как есть: `done` без `outcome` —
`completed`, `start` без `run_id` на открытой попытке её продолжает (очередь, снятие ожидания),
без открытой — открывает попытку без номера. `wait` без `start` — не попытка, а ожидание шага:
открытым шагом считается (`open_steps`), задание не держит (`current`).

Модуль зовут `scripts/step.py`, `scripts/merge.py`, `scripts/code_review.py`, `scripts/ticket.py`,
`board/server.py`, `board/pull.py`, `board/check.py`; `scripts/flow_report.py` и `board/flowview.py`
берут конец интервала из `known_end`. Только стандартная библиотека: идёт и системным python3.
"""

from __future__ import annotations

import json
import re
import secrets
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flow  # noqa: E402 — журнал потока рядом, scripts/flow.py
import hold  # noqa: E402 — удержание карточки, scripts/hold.py (VE-740)
import liveness  # noqa: E402 — живость исполнителя, scripts/liveness.py

COMPLETED, CANCELLED, INTERRUPTED = flow.COMPLETED, flow.CANCELLED, flow.INTERRUPTED
DONE = "done"  # колонка Done: у карточки в ней открытых шагов не остаётся
MERGE_STOP = "merge-stop"  # разбор остановки слияния субагентом, `board/pull.py stop` (VE-743)
END = ("stage-check", DONE)  # конец карточки: дальше время не копится (flow_report, flowview)
WORK = "work"
UNKNOWN = "unknown"  # незавершённая попытка после последнего свидетельства работы
LATE_WAIT = 86400.0  # более поздний `wait` не подтверждает предыдущую работу
OLD_START_HOURS = 2  # `start` без `run_id` из старого журнала держит шаг по прежнему правилу
RUN_SITE = re.compile(  # команда закрытия в задании: сюда встаёт `--run` (VE-683)
    r"((?:step\.py (?:done|route|wait)|code_review\.py route) VE-\d+[^`]*)`"
)
HISTORY_DAYS = 30  # срок шага — по завершённым попыткам за столько дней
HISTORY_MIN = 5  # попыток меньше — запасной срок
FALLBACK_MINUTES = 30
MIN_MINUTES = 10  # срок короче не бывает: шаг на минуты не отвлекает оркестратора
DEADLINE_FACTOR = 2  # срок — столько p90
FIELDS = (
    "ticket",
    "step",
    "event",
    "why",
    "note",
    "actor",
    "run_id",
    "outcome",
    "to",
    "tip",
    "head",
)


@dataclass(frozen=True)
class Event:
    """Строка журнала, нужная счёту попыток."""

    ticket: str
    step: str
    event: str
    why: str
    note: str
    at: float
    actor: str = ""
    run_id: str = ""
    outcome: str = ""
    to: str = ""
    pid: int = 0
    tip: str = ""  # у `done` шагов слияния: вершина ветки круга (VE-776)
    head: str = ""  # у `done` вперёд: коммит ветки на конце шага (VE-782)


@dataclass
class Attempt:
    """Попытка шага; `started` — был `start`, иначе это только ожидание шага (`wait`)."""

    ticket: str
    step: str
    run_id: str
    at: float
    actor: str
    pid: int = 0
    started: bool = True
    last_event: str = "start"
    last_why: str = ""
    last_at: float = 0.0
    outcome: str = ""  # пусто — открыта
    to: str = ""
    ended_at: float = 0.0
    evidence: float = 0.0  # последнее свидетельство работы: `start` этого шага
    note: str = ""  # заметка первого `start`: у `merge-stop` — какая остановка разбиралась

    @property
    def open(self) -> bool:
        return not self.outcome


class Taken(Exception):
    """Шаг уже идёт: новая попытка не начинается."""

    def __init__(self, attempt: Attempt, alive: str = "") -> None:
        when = datetime.fromtimestamp(attempt.at).strftime("%Y-%m-%d %H:%M")
        tail = f", {alive}" if alive else ""
        super().__init__(
            f"уже идёт: {attempt.run_id or 'без номера'}, {attempt.actor or '—'}, {when}{tail}"
        )
        self.attempt = attempt


class Held(Taken):
    """Карточка удержана (`pull.py hold`): новая попытка не начинается, своя продолжается."""

    def __init__(self, ticket: str, found: hold.Hold) -> None:
        Exception.__init__(self, f"{found.text} — снять: `python3 board/pull.py release {ticket}`")
        self.ticket = ticket
        self.hold = found


class NotCurrent(Exception):
    """Завершение от попытки, которая уже не текущая: ничего не записано, карточка на месте."""


@dataclass(frozen=True)
class Finished:
    """Итог `finish`: `closed` — событие записано, `repeat` — повтор без действий, `brought` —
    событие было раньше, карточка доведена до места."""

    kind: str
    run_id: str
    to: str = ""


def new_run_id() -> str:
    return secrets.token_hex(6)


def read_events(root: Path | None) -> list[Event]:
    """Старт, ожидание, завершение и выход из журнала в порядке записи; нет файла — пусто."""
    path = flow.log_path(root)
    if path is None:
        return []
    try:
        lines = flow.read_lines(path)
    except OSError:
        return []
    out: list[Event] = []
    for line in lines:
        if '"event": "tokens"' in line:  # расход токенов — большая часть журнала, не работа шага
            continue
        try:
            rec: Any = json.loads(line)
            if rec["event"] not in ("start", "wait", "done", flow.EXIT, flow.SLOT):
                continue
            ticket, step, event, why, note, actor, run_id, outcome, to, tip, head = (
                str(rec.get(name, "")) for name in FIELDS
            )
            at = datetime.fromisoformat(rec["at"]).timestamp()
            fields = (ticket, step, event, why, note, at, actor, run_id, outcome, to)
            out.append(Event(*fields, _pid(rec), tip, head))
        except (ValueError, KeyError, TypeError):
            continue
    return out


def _pid(rec: dict[str, Any]) -> int:
    try:
        return int(rec.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def history(events: Iterable[Any], ticket: str, step: str) -> list[Attempt]:
    """Все попытки пары (задача, шаг) по порядку; последняя может быть открытой."""
    out: list[Attempt] = []
    cur: Attempt | None = None
    for e in events:
        if e.ticket != ticket or e.step != step:
            continue
        run_id = str(getattr(e, "run_id", "") or "")
        if flow.is_slot(e):
            # слоты очереди (VE-751): не попытка — открытая снова идёт после `wait machine`
            if cur is not None and cur.started:
                cur.last_event, cur.last_why, cur.last_at, cur.evidence = "start", "", e.at, e.at
            continue
        if e.event == "start":
            if cur is not None and cur.started and run_id and run_id != cur.run_id:
                cur.outcome, cur.ended_at = INTERRUPTED, e.at  # новая вместо брошенной
                out.append(cur)
                cur = None
            if cur is None or not cur.started:
                pid = int(getattr(e, "pid", 0) or 0)
                cur = Attempt(ticket, step, run_id, e.at, str(getattr(e, "actor", "")), pid)
                cur.note = str(getattr(e, "note", "") or "")
            cur.last_event, cur.last_why, cur.last_at, cur.evidence = "start", "", e.at, e.at
        elif e.event == "wait":
            if cur is None:
                cur = Attempt(ticket, step, "", e.at, str(getattr(e, "actor", "")), started=False)
            cur.last_event, cur.last_why, cur.last_at = "wait", e.why, e.at
        elif e.event == "done":
            if cur is not None and run_id and cur.run_id and run_id != cur.run_id:
                continue  # поздний ответ старого исполнителя текущую попытку не закрывает
            closed = cur or Attempt(ticket, step, run_id, e.at, str(getattr(e, "actor", "")))
            closed.outcome = str(getattr(e, "outcome", "") or COMPLETED)
            closed.to, closed.ended_at = str(getattr(e, "to", "") or ""), e.at
            closed.last_event, closed.last_at = "done", e.at
            closed.run_id = closed.run_id or run_id
            out.append(closed)
            cur = None
    if cur is not None:
        out.append(cur)
    return out


def current(events: Iterable[Any], ticket: str, step: str) -> Attempt | None:
    """Открытая попытка шага; только `wait` без `start` — не попытка."""
    tail = history(events, ticket, step)[-1:]
    return tail[0] if tail and tail[0].open and tail[0].started else None


def expected_minutes(
    events: Iterable[Any], step: str, now: float, factor: float = DEADLINE_FACTOR
) -> tuple[int, str]:
    """Ожидаемый срок шага: `max(MIN_MINUTES, factor×p90)` завершённых попыток за `HISTORY_DAYS`,
    меньше `HISTORY_MIN` попыток — запасной; шаг без срока не бывает. Итог и откуда он."""
    mine = [e for e in events if e.step == step]
    since = now - HISTORY_DAYS * 86400
    spans: list[float] = []
    for ticket in dict.fromkeys(e.ticket for e in mine):
        for a in history(mine, ticket, step):
            if a.outcome == COMPLETED and a.started and since <= a.ended_at <= now:
                spans.append((a.ended_at - a.at) / 60)
    if len(spans) < HISTORY_MIN:
        return FALLBACK_MINUTES, f"запасной, попыток {len(spans)}"
    spans.sort()
    p90 = spans[min(len(spans) - 1, int(0.9 * len(spans)))]
    return max(MIN_MINUTES, round(factor * p90)), f"p90 {round(p90)} мин, попыток {len(spans)}"


def deadline(attempt: Attempt, moved_at: float | None, expected: int) -> float:
    """Срок попытки: продвижение новее половины срока от старта удваивает его один раз. Условие
    монотонно: состояния писать не нужно (UC-3a)."""
    half = attempt.at + expected * 30
    return attempt.at + expected * 60 * (2 if moved_at is not None and moved_at > half else 1)


def exits_in_a_row(events: Iterable[Any], ticket: str, step: str) -> int:
    """Сколько разных попыток шага подряд вышли без отчёта: новый счёт — только после успешного
    `done` шага (VE-752: `wait human`, `recover` с `interrupted` и решение продолжить не
    сбрасывают; было — и `wait human`, VE-704). Дубли `exit` одной попытки — одна смерть."""
    return exits_known(events, ticket, step)[0]


def exits_known(events: Iterable[Any], ticket: str, step: str) -> tuple[int, bool]:
    """`exits_in_a_row` и признак неоднозначности: среди выходов есть запись без `run_id` —
    старые строки не различают попытки, число смертей неизвестно точно (VE-752)."""
    runs: set[str] = set()
    for e in events:
        if e.ticket != ticket or e.step != step:
            continue
        if e.event == flow.EXIT:
            runs.add(str(getattr(e, "run_id", "") or ""))
        elif e.event == "done" and (str(getattr(e, "outcome", "")) or COMPLETED) == COMPLETED:
            runs.clear()
    return len(runs), "" in runs


def exited(events: Iterable[Any], attempt: Attempt, marks: Iterable[liveness.Mark]) -> bool:
    """Исполнитель попытки вышел: есть её `exit`, и на тот момент и позже по тикету не работает
    субагент — помощник той же сессии или продолжение через `SendMessage` (VE-704)."""
    if not attempt.run_id:
        return False
    times = [
        e.at
        for e in events
        if e.event == flow.EXIT and str(getattr(e, "run_id", "")) == attempt.run_id
    ]
    return bool(times) and not liveness.other_at_work(marks, attempt.ticket, max(times))


def open_steps(events: Iterable[Any], ticket: str) -> list[str]:
    """Шаги карточки с незакрытым интервалом — работа или ожидание, включая `gate:*`."""
    mine = [e for e in events if e.ticket == ticket]
    steps = list(dict.fromkeys(e.step for e in mine if e.event in ("start", "wait", "done")))
    return [s for s in steps if (h := history(mine, ticket, s)) and h[-1].open]


def taken(root: Path | None, attempt: Attempt) -> Taken:
    """Отказ с живостью исполнителя: отметки читать не удалось — без неё."""
    try:
        return Taken(attempt, liveness.life(attempt, liveness.read_marks(root)).text)
    except OSError:
        return Taken(attempt)


def holds(attempt: Attempt | None, now: float | None = None, me: str = "") -> bool:
    """Держит ли попытка шаг: с номером — всегда, пока не закрыта, чья бы ни была и сколько бы ни
    шла; без номера (старый журнал) — чужой `start` моложе `OLD_START_HOURS`."""
    if attempt is None or not attempt.open:
        return False
    if attempt.run_id:
        return True
    age = (time.time() if now is None else now) - attempt.last_at
    return (
        attempt.last_event == "start"
        and attempt.actor != (me or flow.actor())
        and age < OLD_START_HOURS * 3600
    )


def begin(
    root: Path,
    ticket: str,
    step: str,
    *,
    retry: str | None = None,
    pid: int | None = None,
    note: str = "",
) -> str:
    """Новая попытка: под замком проверка и `start` с новым `run_id`. Шаг занят — `Taken`,
    запись не удалась — `OSError`: задание без записи в журнале не выдаётся."""
    with flow.claim(root):
        found = hold.read(root).get(ticket)
        if found is not None and not hold.own(found, flow.actor()):  # перехват сессией (VE-742)
            raise Held(ticket, found)
        cur = current(read_events(root), ticket, step)
        if holds(cur):
            assert cur is not None
            raise taken(root, cur)
        run_id = new_run_id()
        text = note or (f"повтор после {retry}" if retry else "")
        flow.write(
            flow.make_event(ticket, step, "start", note=text, run_id=run_id, pid=pid or 0), root
        )
        return run_id


AGENT_LINE = (  # в stderr: первая строка промпта — строка stdout, по ней `flow_tokens` узнаёт шаг
    "Оркестратору: Agent, subagent_type `step`, промпт — строка задания как есть, своё — дописка"
    " после неё; сессия такого типа не знает — один раз `general-purpose`, затем перезапусти её."
)
BRIEF_DIR = ".runs/brief"  # задания субагентам в основной папке: у задачи может не быть worktree


def stamp_brief(text: str, run_id: str) -> str:
    """Задание несёт свою попытку: номер в первой строке и `--run` в командах закрытия."""
    first, newline, rest = text.partition("\n")
    return RUN_SITE.sub(rf"\1 --run {run_id}`", f"{first} · попытка {run_id}{newline}{rest}")


def deliver_brief(root: Path, number: str, step: str, text: str, run_id: str) -> str:
    """Записать задание со штампом файлом и вернуть строку для Agent; не записалось — весь текст.
    Номер, шаг и попытка в строке: `flow_tokens.task_of` и `step_digest.find_run` читают её."""
    path = root / BRIEF_DIR / f"{number}-{step}-{run_id}.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    except OSError:
        return text
    return f"Agent: {number} шаг `{step}` · попытка {run_id} — прочитай `{path}` и выполни"


def live_holder(events: Iterable[Any], ticket: str, step: str, pid: int) -> Attempt | None:
    """Открытая попытка шага живым другим процессом либо по `holds`; мёртвый процесс не держит."""
    cur = current(events, ticket, step)
    if cur is None or not cur.open or cur.pid == pid:
        return None
    if cur.pid:
        alive = liveness.pid_alive(cur.pid) or liveness.group_alive(cur.pid)
        return cur if alive else None  # сирота-гейт после `kill -9` держит worktree
    return cur if holds(cur) else None


def run_holder(
    events: Iterable[Any], numbers: Iterable[str], steps: Iterable[str], pid: int
) -> Attempt | None:
    """Чужая живая попытка любого шага запуска у любой карточки; нет — None."""
    listed = list(events)
    for number in numbers:
        for step in steps:
            holder = live_holder(listed, number, step, pid)
            if holder is not None:
                return holder
    return None


def capture_run(
    root: Path, numbers: Iterable[str], step: str, steps: Iterable[str], pid: int
) -> None:
    """Захват запуска: под одним замком проверка всех `steps` у всех карточек и захват `step`.
    Иначе два запуска с разных шагов прошли бы мимо друг друга (VE-705)."""
    names = list(numbers)
    with flow.claim(root):
        events = read_events(root)
        held = hold.read(root)
        for number in names:
            own = current(events, number, step)
            if number in held and (own is None or own.pid != pid):  # своя попытка — продолжение
                raise Held(number, held[number])
        holder = run_holder(events, names, steps, pid)
        if holder is not None:
            raise taken(root, holder)
        for number in names:
            capture(root, number, step, pid)


def capture(root: Path, ticket: str, step: str, pid: int, *, note: str = "") -> str:
    """Захват шага процессом (`merge.py`): чужой живой — `Taken`, свой — продолжение той же
    попытки, мёртвый — закрыт `interrupted` и новая попытка."""
    with flow.claim(root):
        events = read_events(root)
        holder = live_holder(events, ticket, step, pid)
        if holder is not None:
            raise taken(root, holder)
        cur = current(events, ticket, step)
        if cur is not None and cur.open and cur.pid == pid:
            flow.write(flow.make_event(ticket, step, "start", note=note, run_id=cur.run_id), root)
            return cur.run_id
        if cur is not None and cur.open and cur.pid:
            flow.write(
                flow.make_event(
                    ticket,
                    step,
                    "done",
                    note=f"процесс {cur.pid} завершился",
                    run_id=cur.run_id,
                    outcome=INTERRUPTED,
                ),
                root,
            )
        run_id = new_run_id()
        flow.write(flow.make_event(ticket, step, "start", note=note, run_id=run_id, pid=pid), root)
        return run_id


def card_place(root: Path, ticket: str) -> tuple[str, str]:
    """Колонка и шаг карточки из тикета основной папки; тикета нет — пусто."""
    try:
        text = (root / flow.TICKETS_REL / f"{ticket}.md").read_text(encoding="utf-8")
    except OSError:
        return "", ""
    fields = dict(flow.FIELD.findall(text.split("\n---", 1)[0]))
    return fields.get("status", ""), fields.get("step", "")


def place_text(status: str, step: str) -> str:
    return f"{status}/{step}"


def on_step(status: str, card_step: str, step: str) -> bool:
    return (card_step or status) == step


def find(events: Iterable[Any], ticket: str, run_id: str) -> Attempt | None:
    """Попытка карточки по номеру, на каком бы шаге она ни шла."""
    mine = [e for e in events if e.ticket == ticket]
    for name in dict.fromkeys(e.step for e in mine):
        for attempt in history(mine, ticket, name):
            if attempt.run_id == run_id:
                return attempt
    return None


def run_of(root: Path, ticket: str, step: str, run: str = "") -> str:
    """Попытка, которую закрывает команда: названная `--run` или текущая открытая шага (VE-782)."""
    if run:
        return run
    cur = current(read_events(root), ticket, step)
    return cur.run_id if cur is not None else ""


def start_of(events: Iterable[Any], run_id: str) -> Any | None:
    """Событие `start` попытки по номеру: чья она и на каком шаге, что бы ни стояло на карточке."""
    return next((e for e in events if e.event == "start" and e.run_id == run_id), None)


def finish(
    root: Path,
    ticket: str,
    step: str,
    run_id: str | None,
    outcome: str = COMPLETED,
    *,
    to: str | None = None,
    move: Callable[[], None] | None = None,
    note: str = "",
    head: str = "",
    before: Sequence[dict[str, Any]] = (),
    rework_run: str = "",
    why: str = "",
) -> Finished:
    """Завершение попытки одной операцией под замком: проверка, `done`, перевод карточки.
    `head` — коммит ветки на конце шага вперёд (VE-782); `before` — готовые события пропусков
    следующих шагов (`done skipped`), пишутся после `done` шага и до перевода.

    Завершает только текущая. `run_id` позднего исполнителя или прерванной попытки —
    `NotCurrent`, без записи. Повтор завершённой — без записи: карточка на прежнем шаге и после
    `done` шага ничего не было (сбой между событием и карточкой) — `move()` доводит её; иначе
    она уже ушла, и повтор ничего не трогает. Без `run_id` закрывает текущую, какая есть."""
    with flow.claim(root):
        events = read_events(root)
        mine = history(events, ticket, step)
        last = mine[-1] if mine else None
        if run_id:
            known = next((a for a in mine if a.run_id == run_id), None)
            if known is None:
                raise NotCurrent(f"попытка {run_id} не текущая: на шаге {step} такой нет")
            if not known.open:
                return _repeat(root, known, mine, move, to)
        else:
            run_id = last.run_id if last is not None and last.open else ""
        flow.write(
            flow.make_event(
                ticket,
                step,
                "done",
                why=why,
                note=note,
                run_id=run_id,
                outcome=outcome,
                to=to or "",
                head=head,
                rework_run=rework_run,
            ),
            root,
        )
        for rec in before:
            flow.write(rec, root)
        if move is not None:
            move()
        return Finished("closed", run_id, to or "")


def replay(root: Path, ticket: str, run_id: str) -> tuple[bool, str]:
    """Что значит `--run` до всякой работы команды: `(уладено, шаг попытки)`. Неизвестная или
    поздняя — `NotCurrent`; завершённая и карточка ушла — уладено, повторять нечего, а тикет на
    месте попытки без коммита (сбой коммита перевода) дописывается; завершённая и карточка на
    месте — не уладено: команда идёт дальше, и `finish` доведёт карточку."""
    known = find(read_events(root), ticket, run_id)
    if known is None:
        raise NotCurrent(f"попытка {run_id} не текущая: у {ticket} такой нет")
    if known.open:
        return False, known.step
    finish(root, ticket, known.step, run_id)
    status, card_step = card_place(root, ticket)
    here = on_step(status, card_step, known.step)
    stuck = here and (
        place_text(status, card_step) != known.to
        if known.to
        else _soft(known, history(read_events(root), ticket, known.step))
    )
    if place_text(status, card_step) == known.to:
        _commit_landed(root, ticket, known.step)
    return not stuck, known.step


def _commit_landed(root: Path, number: str, step: str) -> None:
    """Коммит тикета, который `move()` записал и не закоммитил: иначе перехода нет в истории мест,
    а сверка молчит — место совпало. git занят — ошибка наружу, а не «уже завершено»."""
    from ticket import Ticket, git  # ticket импортирует этот модуль

    t = Ticket(root, number)
    with flow.claim(root):
        if git(root, "status", "--porcelain", "--", str(t.path.relative_to(root))):
            sha = t.commit(f"{step}: переход дописан при повторе")
            print(f"{number}: коммит перехода дописан, {sha}", file=sys.stderr)


def _soft(known: Attempt, mine: Sequence[Attempt]) -> bool:
    """Попытку закрыл чужой `done` без номера и без места (прогон `test_run.py`, `flow.py done`
    навыка), карточку никто не переводил, а после неё шли только попытки без номера: закрывающая
    команда исполнителя с `--run` ещё своя (VE-725)."""
    if known.outcome != COMPLETED or known.to or known not in mine:
        return False
    return all(not a.run_id for a in mine[mine.index(known) + 1 :])


def _repeat(
    root: Path,
    known: Attempt,
    mine: Sequence[Attempt],
    move: Callable[[], None] | None,
    to: str | None = None,
) -> Finished:
    last = mine[-1] if mine else None
    status, card_step = card_place(root, known.ticket)
    if on_step(status, card_step, known.step) and _soft(known, mine):
        if not to or move is None:  # проверка `replay`: команда пойдёт дальше и доведёт
            return Finished("repeat", known.run_id)
        if last is not None and last.open:  # хвост без номера после чужого `done` — закрыть
            flow.write(flow.make_event(known.ticket, known.step, "done", to=to), root)
        move()
        return Finished("brought", known.run_id, to)
    if known.outcome != COMPLETED:
        raise NotCurrent(f"попытка {known.run_id} не текущая: она уже {known.outcome}")
    if last is not known:
        now = last.run_id if last is not None and last.open else "другая"
        raise NotCurrent(f"попытка {known.run_id} не текущая: идёт {now or 'другая'}")
    if known.to and move is not None and on_step(status, card_step, known.step):
        if place_text(status, card_step) != known.to:
            move()
            return Finished("brought", known.run_id, known.to)
    return Finished("repeat", known.run_id, known.to)


def place_key(place: Any) -> str:
    """Имя места как шага журнала: `step` карточки, без него — колонка."""
    return str(place.step or place.status)


def card_end(places: Sequence[Any], at: float) -> float | None:
    """Конец карточки для интервала с начала `at`: конечная колонка, где она стоит в `at`, иначе
    первая после него; вернулась в работу — считается следующий конец."""
    before = [p for p in places if p.at <= at]
    if before and before[-1].status in END:
        return before[-1].at
    return next((p.at for p in places if p.at > at and p.status in END), None)


def next_transition(places: Sequence[Any], step: str, at: float) -> float | None:
    """Ближайший уход карточки с шага после `at`. Шаг не на доске (`gate:*`, `hook`) — любая смена
    места: он шёл там, где стояла карточка. Ждёт шаг, на который ещё не встала, — уход с него."""
    later = [p for p in places if p.at > at]
    if not any(place_key(p) == step for p in places):
        return later[0].at if later else None
    before = [p for p in places if p.at <= at]
    on = bool(before) and place_key(before[-1]) == step
    for place in later:
        if place_key(place) == step:
            on = True
        elif on:
            return place.at
    return None


def known_end(start: float, evidence: Iterable[float], end: float) -> float:
    """До какого момента незавершённая попытка точно работала: последнее свидетельство работы в
    `[start, end]`; нет — её начало. Дальше до `end` время неизвестно, а не работа."""
    return max((x for x in evidence if start <= x <= end), default=start)


def work_evidence(events: Sequence[Any]) -> dict[tuple[str, str, str], list[float]]:
    """Свидетельства по (тикет, шаг, попытка) для шкалы и отчёта."""
    marks: dict[tuple[str, str, str], list[float]] = defaultdict(list)
    gates: list[Any] = []
    by_step: dict[tuple[str, str], list[Any]] = defaultdict(list)
    run_steps: dict[tuple[str, str], set[str]] = defaultdict(set)
    for event in events:
        ticket, step, run_id = event.ticket, event.step, event.run_id
        if event.event == flow.CODEX_PROGRESS and run_id:
            marks[ticket, step, run_id].append(event.at)
        elif step.startswith(flow.GATE_PREFIX):
            if event.event in ("start", "done", flow.SLOT):
                gates.append(event)
        elif event.event in ("start", "wait", "done", flow.SLOT):
            by_step[ticket, step].append(event)
            if event.event == "start" and run_id:
                run_steps[ticket, run_id].add(step)

    legacy = {gate.ticket for gate in gates if not gate.run_id}
    owners: dict[str, list[tuple[Attempt, bool]]] = defaultdict(list)
    for (ticket, step), items in by_step.items():
        if ticket in legacy:
            ordered = sorted(items, key=lambda e: e.at)
            runs = [a for a in history(ordered, ticket, step) if a.started]
            owners[ticket].extend((a, first == 0) for first, a in enumerate(runs))

    legacy_starts: dict[tuple[str, str], tuple[float, int]] = {}
    for gate in sorted(gates, key=lambda e: e.at):
        if gate.run_id:
            steps = run_steps.get((gate.ticket, gate.run_id), set())
            if len(steps) == 1:
                marks[gate.ticket, next(iter(steps)), gate.run_id].append(gate.at)
        else:
            # Завершения одного гейта без ID могут прийти не по порядку. Пока старты
            # пересекаются, проверяем интервал от самого раннего старта группы.
            key = gate.ticket, gate.step
            since, pending = legacy_starts.get(key, (gate.at, 0))
            if gate.event == "start":
                legacy_starts[key] = since, pending + 1
                since = gate.at
            elif gate.event == "done":
                if pending > 1:
                    legacy_starts[key] = since, pending - 1
                else:
                    legacy_starts.pop(key, None)
            active = [
                (a, first)
                for a, first in owners[gate.ticket]
                if a.at <= gate.at and (a.open or a.at < a.ended_at and since <= a.ended_at)
            ]
            if len(active) == 1 and active[0][1]:
                owner = active[0][0]
                if owner.at <= since and (owner.open or gate.at <= owner.ended_at):
                    marks[owner.ticket, owner.step, owner.run_id].append(gate.at)
    return marks


def spans_of(
    state: str,
    a: float,
    b: float,
    ended: bool,
    places: Sequence[Any],
    step: str,
    evidence: Iterable[float],
) -> list[tuple[str, float, float]]:
    """Интервал `[a, b]` состояния `state`: `ended` — конец записан событием шага, иначе он
    обрезан уходом с шага, а работа делится на подтверждённую и неизвестную."""
    limits = [b, card_end(places, a)]
    if not ended:
        limits.append(next_transition(places, step, a))
    end = min(x for x in limits if x is not None)
    if end <= a:
        return []
    if state != WORK or ended:
        return [(state, a, end)]
    worked = known_end(a, evidence, end)
    spans = [(WORK, a, worked), (UNKNOWN, worked, end)]
    return [x for x in spans if x[2] > x[1]]


def close_open(
    root: Path,
    ticket: str,
    *,
    steps: Sequence[str] | None = None,
    outcome: str = CANCELLED,
    actor: str = "",
    note: str = "",
) -> list[str]:
    """Закрыть открытые интервалы карточки: все или названные шаги. Сбой записи не бросает:
    страховка не должна мешать переходу, а отчёт оборвёт такой интервал сам."""
    with flow.claim(root):
        events = read_events(root)
        closed: list[str] = []
        for step in open_steps(events, ticket):
            if steps is not None and step not in steps:
                continue
            tail = history(events, ticket, step)[-1]
            flow.record(
                "done",
                ticket=ticket,
                step=step,
                note=note,
                cwd=root,
                actor_=actor,
                run_id=tail.run_id,
                outcome=outcome,
            )
            closed.append(step)
        return closed


def close_moved(
    root: Path,
    ticket: str,
    old_step: str,
    new_step: str,
    new_status: str,
    *,
    actor: str = "",
    note: str = "",
) -> list[str]:
    """Страховка смены места: интервал прежнего шага закрывается как `cancelled`; в Done — все
    открытые шаги карточки, а разбор остановки `merge-stop` — как `completed`: слияние дошло.
    Тот же шаг в другой колонке (очередь → Merge) не закрывается."""
    if new_status == DONE:
        done = close_open(
            root,
            ticket,
            steps=[MERGE_STOP],
            outcome=COMPLETED,
            actor=actor,
            note="слияние дошло до Done",
        )
        return done + close_open(root, ticket, actor=actor, note=note)
    if old_step and old_step != new_step:
        return close_open(root, ticket, steps=[old_step], actor=actor, note=note)
    return []
