#!/usr/bin/env python3
"""Журнал потока (VE-321): работа и ожидание по причинам на каждом шаге доски.

Запись: `scripts/flow.py [VE-NNN] start|wait|done [--why …] [--note …] [--step …]`
или из Python — `flow.record("wait", why="machine", note="…")` (модуль импортирует очередь
прогонов `scripts/run_queue.py`).

Журнал — один, `board/flow.jsonl` основной папки (её находит общий `.git`, откуда бы ни звали —
из основной папки или worktree задачи); `VEASY_FLOW_LOG` — другой файл (тесты). Строка — событие
`{ticket, step, event, why, note, at}`: `start` — работа над шагом пошла, `wait` — встала
(`why`: `human` — человек, `machine` — слот очереди, прогон «Стейдж», GitHub; `neighbor` — опорная,
лимит колонки, занятый Merge, необязательное поле `on` — карточка-сосед, по уходу которой из Merge
ожидание снимается, VE-744; `rework` — возврат с ревью, красный гейт; `check` — порция шага
закрыта, ждёт сверки оркестратора), `done` — шаг закончен. `hold`/`release` — удержание карточки
и его снятие (`scripts/hold.py`, VE-740), не состояние шага. Обёртка демона доски ставит
`VEASY_DAEMON_ACTION`: у события её действия — поле `action` с id захвата.
Момент постановки на шаг журнал не пишет: он в git (строка «Сейчас» тикета).
Тревоги доски (VE-741, `scripts/alarms.py`): `alarm` — открыта (поля `kind`, `alarm_id`, `key`,
`tried`; у всей доски задача `board`), `alarm-claim|alarm-release|alarm-resolve|alarm-note` —
взята, возвращена, решена, реакция без закрытия. Будит только `alarm`; работой шага они не являются.

Учёт красных (VE-340): `red` — красный прогон на шаге `green`, `merge:checks`, `hook` или `stage`
и шаг полного гейта `gate:unit`/`gate:e2e` (только `flaky`, пишет `gate.sh`, VE-807)
с первым упавшим тестом `test` (nodeid; не тест — линтер, типы, сборка — пусто) и причиной `why`:
`defect` — код задачи, `old-test` — сломан чужой тест (дефект или устаревший тест, уточняется),
`infra` — база, порт, сеть, нагрузка, тайм-аут, `flaky` — повтор зелёный без правок, `weakened` —
проверка теста ослаблена (`--note` обязателен: кейс или записанное расхождение, VE-444); пустая —
не разобран (пишут хук `pre-push`, `test_run.py green` и `gate.sh --fast` на шаге `code`, разбирает
тот, кто пушил или ведёт шаг, своей записью с тем же тестом). `--if-step S` — записать, только если
шаг тикета — S (гейт не знает, на каком шаге его позвали).
Причина `defect` или `weakened` на `merge:checks` из командной строки у карточки в «Готово к
Merge» или Merge переводит её в Build/`code` той же командой (VE-874): выход из состава поезда,
строка «Сейчас» «красный на слиянии: <тест>», коммит тикета; `old-test`, `infra`, `flaky` и
запись из Python (`record`) карточку не двигают.
Счётчики карточки — `scripts/flow.py card VE-NNN`: возвраты и смерти исполнителя по шагам,
событие оркестратора (VE-752).
Отчёт — `scripts/flow.py reds [--since YYYY-MM-DD]`: доли «тест / код / среда / не разобран» по
шагам, красные по причинам, тестам и файлам, список `weakened` с заметками.

Расход токенов (VE-412): событие `tokens` пишут хуки Claude Code — `scripts/flow_tokens.py`.

Попытка шага (VE-683): необязательные поля `run_id`, `pid`, у `done` — `outcome` (`completed`,
`cancelled`, `interrupted`) и `to` (`<колонка>/<шаг>`, куда идёт карточка). Старые строки их не
имеют: `done` без `outcome` — `completed`, `start` без `run_id` на открытой попытке её продолжает.
Счёт попыток и единая операция перехода — `scripts/attempts.py`.

Задача по умолчанию — из ветки `task/VE-NNN`; шаг — `step:` тикета в основной папке (пустой —
колонка `status:`). Дописывание — под `flock`: одновременные записи не теряют и не рвут строк.
Сбой записи `record` никогда не роняет вызывающего: предупреждение в stderr, код выхода 0; `write`
бросает `OSError` — его зовёт тот, кому нельзя продолжать без записи (выдача задания, П-98).
Только стандартная библиотека: модуль идёт и системным python3.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
from collections import defaultdict
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

LOG_ENV = "VEASY_FLOW_LOG"
TOKENS_DIR_ENV = "VEASY_TOKENS_DIR"  # папка состояния хуков; то же имя — в board/check.py (VE-543)
TOKENS_DIR_REL = ".git/veasy-tokens"
LOG_REL = "board/flow.jsonl"
TICKETS_REL = "board/tickets"
# Тревоги доски (VE-741): `alarm` открывает, остальные — жизненный цикл по `alarm_id`;
# работой шага не являются — попытки, продвижение и сверка их пропускают.
ALARM, ALARM_CLAIM, ALARM_RELEASE, ALARM_RESOLVE, ALARM_NOTE = (
    "alarm",
    "alarm-claim",
    "alarm-release",
    "alarm-resolve",
    "alarm-note",
)
ALARM_EVENTS = (ALARM, ALARM_CLAIM, ALARM_RELEASE, ALARM_RESOLVE, ALARM_NOTE)
ALARM_FIELDS = (
    *("kind", "alarm_id", "key", "owner", "evidence", "next", "until", "tried"),
    *("action_id", "pid_start", "detected_at"),
)
EVENTS = (
    "start",
    "wait",
    "done",
    "red",
    "take",
    "pause",
    "resume",
    "exit",
    "hold",
    "release",
    *ALARM_EVENTS,
    "headless",
    "kill_request",
    "killed",
    "handoff",
    "checked",
    "reserve",
    "unreserve",
    "bypass",
    "env-ready",
    "note",
    "slot",
    "orch",
    "decide",
    *("stall", "unstall"),
)
# Исполнители headless (VE-742): `headless` — флаг вкл/выкл (вся доска), `kill_request`/`killed` —
# остановка из чата, `handoff` — перехват шага сессией; работой шага не являются. `checked` —
# сверка порции закрыта решением: следующий шаг — отдельной попыткой.
HEADLESS, KILL_REQUEST, KILLED, HANDOFF, CHECKED = (
    "headless",
    "kill_request",
    "killed",
    "handoff",
    "checked",
)
# Резерв файлов (VE-748): `reserve` — выданный набор путей карточки (`paths`), `unreserve` — снятие:
# при отмене (`step.py unreserve`, `why` пусто) или кодом (`scripts/release.py`, VE-861) — `why`
# из `CODE_UNRESERVE`: слита (перевод после пуша) или закрыта без работы. Работой шага не являются.
RESERVE, UNRESERVE = "reserve", "unreserve"
CODE_UNRESERVE = ("merged", "closed")  # снятие кодом не будит наблюдателя: будит `done` слияния
# Допуск мимо резерва держателя, ждущего человека без исполнителя (VE-816): `ticket` — сосед,
# `on` — держатель, `paths` — общие пути; связь на случай позднего конфликта, наблюдателя не будит.
BYPASS = "bypass"
# Заметка хода без смены состояния (VE-751): повтор чтения GitHub в слиянии — `note`, не `red`;
# работой шага, попыткой и поводом будить оркестратора не является.
NOTE = "note"
# Отметка вызова Codex (VE-904): пишет импорт с исходным временем, не CLI.
CODEX_PROGRESS = "codex-progress"
# Эпизод удержания цепочкой (VE-802, `stall`/`unstall`): управление, не работа шага и не побудка.
STALL, UNSTALL = "stall", "unstall"
STALL_EVENTS = (STALL, UNSTALL)
CONTROL_EVENTS = (
    *(HEADLESS, KILL_REQUEST, KILLED, HANDOFF, RESERVE, UNRESERVE, BYPASS, NOTE),
    CODEX_PROGRESS,
    *STALL_EVENTS,
)
QUIET_CONTROL = (NOTE, BYPASS, CODEX_PROGRESS, *STALL_EVENTS)
# События оркестратора (VE-752, `board/pull.py`, `orch_events`): `orch` — событие закрытого списка
# выдано (`event_id`, `kind`, `count`; идемпотентно по ID), `decide` — решение по ID (`decision`,
# причина — `why`). Работой шага не являются; `decide` будит наблюдателя, `orch` — нет.
ORCH, DECIDE = "orch", "decide"
ORCH_FIELDS = ("event_id", "kind", "count", "decision")
# Среда готова (VE-751): `scripts/env_check.py check --ticket` после ожидания `wait machine` с
# заметкой «среда: …» — шаг не идёт, `pull.py next` снова выдаёт тот же запуск новой попыткой.
ENV_READY = "env-ready"
# Слоты очереди прогонов взяты (VE-751): `scripts/run_queue.py` — `slot`, а не `start`. Работа шага
# (после `wait machine` «очередь» шаг снова идёт), но не попытка исполнителя: попыток не создаёт и
# не закрывает. Старые записи — `start` без `run_id` с заметкой «слоты взяты: …» — то же самое.
SLOT = "slot"
SLOT_NOTE = "слоты взяты"


def is_slot(e: Any) -> bool:
    """Захват слота очереди: событие `slot` или старый `start` «слоты взяты» без `run_id`.
    `e` — событие с полями `event`, `note`, `run_id` или строка журнала (`dict`)."""
    names = ("event", "note", "run_id")
    if isinstance(e, Mapping):
        row = cast("Mapping[str, Any]", e)
        event, note, run_id = (str(row.get(k) or "") for k in names)
    else:
        event, note, run_id = (str(getattr(e, k, "") or "") for k in names)
    return event == SLOT or (event == "start" and not run_id and note.startswith(SLOT_NOTE))


BOARD = "board"  # «задача» событий всей доски: pause, resume (VE-428), тревоги доски (VE-741)
BOARD_EVENTS = ("pause", "resume", HEADLESS)
ACTOR_ENV = "VEASY_ACTOR"
ACTION_ENV = "VEASY_DAEMON_ACTION"  # захват демона доски: у события — поле `action` (VE-740)
DAEMON = "daemon"  # `actor` действий демона доски
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
HUMAN = "человек"
CLI = "cli"
CLAIM_LOCK = "veasy-claim.lock"  # замок захвата действия, в `.git/` основной папки (VE-428)
# `paused` — карточка «На паузе» (VE-688): пишет только сервер доски, шаг — `paused`.
# `check` — порция шага закрыта, ждёт сверки оркестратора (VE-725): исполнитель ушёл.
# Коды причин — ключи словаря `scripts/reasons.py` (VE-802): второго списка нет; `REASONS` —
# через `reason_codes()` (модульный `__getattr__` ниже).
# Удержание действия цепочкой (VE-802): `stall` — эпизод открыт (новый отказ или смена причины),
# `unstall` — снят. Поля: `op` — текст действия, `why` — код словаря, `by` — держатель (у `stall`).
# `action` из окружения обёртки у них не пишется: эпизод — не свидетельство захвата.
PLAN_CONFLICT = "plan-conflict"  # `wait` резерва с кодом 3: сосед — `--on` (VE-802)
ON_REASONS = ("neighbor", PLAN_CONFLICT)
COMPLETED, CANCELLED, INTERRUPTED = "completed", "cancelled", "interrupted"
# `skipped` — шаг после возврата закрыт без модели: входы те же или код в ветке есть (VE-782)
SKIPPED = "skipped"
OUTCOMES = (COMPLETED, CANCELLED, INTERRUPTED, SKIPPED)  # исход попытки у `done` (VE-683)
GATE_PREFIX = "gate:"  # шаги гейта: `gate:lint`, `gate:unit` — не попытки шага доски
RED = "red"
EXIT = "exit"  # исполнитель остановился, попытка открыта: пишет хук, не работа шага (VE-704)
WEAKENED = "weakened"  # проверка теста ослаблена — только со ссылкой на кейс или расхождение
RED_CAUSES = ("defect", "old-test", "infra", "flaky", WEAKENED)
# Красный на слиянии (VE-874): причина-код уводит карточку из «Готово к Merge» и Merge в Build/code.
MERGE_CHECKS = "merge:checks"
CODE_CAUSES = ("defect", WEAKENED)
MERGE_COLUMNS = ("ready-merge", "merge")
# Доли отчёта (VE-444): что починили после красного — тест, код или среду.
RED_SHARES = (
    ("тест", ("old-test", "flaky", WEAKENED)),
    ("код", ("defect",)),
    ("среда", ("infra",)),
    ("не разобран", ("",)),
)
RED_STEPS = ("green", "merge:checks", "hook", "stage", "gate:unit", "gate:e2e")
# Команда записи причины красного `green`, `{n}` — задача: текст отказа `test_run.py green` до
# запуска и `step.py done` (VE-799).
GREEN_RED_HINT = (
    "python3 scripts/flow.py {n} red --step green --why defect|old-test|infra|flaky|weakened"
    " --test <nodeid> [--note <кейс или расхождение — у weakened обязательно>]"
)
WEAKENED_NOTE = (
    "`red --why weakened` — только с --note: кейс, который так требует, или записанное расхождение"
)
UNSORTED = "не разобран"  # `red` без причины: хук не знает, дефект это или мигание
# Строка журнала, на которую наблюдатель пересчитывает план (П-NN): шаги гейта и слияния — нет.
QUIET_DONE_STEPS = ("sync", "checks", "merge", "push")
WAKE_EVENTS = (
    "take",
    "pause",
    "resume",
    EXIT,
    "hold",
    "release",
    ALARM,
    *(e for e in CONTROL_EVENTS if e not in QUIET_CONTROL),
    CHECKED,
    ENV_READY,
    DECIDE,
)
WAKE_WAITS = ("human", "rework", "check")
STAGE_RUN = "live"  # шаг ожидания прогона «Стейдж»
TICKET = re.compile(r"^[A-Z]+-\d+$")
FIELD = re.compile(r"^(status|step):[ \t]*(.*?)[ \t]*$", re.MULTILINE)


def warn(text: str) -> None:
    print(f"журнал потока: {text}", file=sys.stderr)


def _git(*args: str, cwd: Path | None = None) -> str:
    try:
        done = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, check=False, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def main_folder(cwd: Path | None = None) -> Path | None:
    """Основная папка репозитория — родитель общего `.git`; вне git — None."""
    common = _git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=cwd)
    return Path(common).parent if common else None


def log_path(cwd: Path | None = None) -> Path | None:
    """Файл журнала: `VEASY_FLOW_LOG` или `<основная папка>/board/flow.jsonl`."""
    explicit = os.environ.get(LOG_ENV, "").strip()
    if explicit:
        return Path(explicit)
    main = main_folder(cwd)
    return main / LOG_REL if main else None


def tokens_dir(cwd: Path | None = None) -> Path | None:
    """Папка хуков и `hooks.log`: `VEASY_TOKENS_DIR` или `<основная папка>/.git/veasy-tokens`."""
    explicit = os.environ.get(TOKENS_DIR_ENV, "").strip()
    if explicit:
        return Path(explicit)
    main = main_folder(cwd)
    return main / TOKENS_DIR_REL if main else None


def task_from_branch(cwd: Path | None = None) -> str:
    """Задача по ветке `task/VE-NNN` (как `run_queue.task_label()`); не ветка задачи — пусто."""
    branch = _git("branch", "--show-current", cwd=cwd)
    task = branch.removeprefix("task/") if branch.startswith("task/") else ""
    return task if TICKET.match(task) else ""


def board_step(ticket: str, cwd: Path | None = None) -> str:
    """Шаг тикета в основной папке: `step:`, пустой — `status:`; тикета нет — пусто."""
    main = main_folder(cwd)
    if main is None:
        return ""
    try:
        text = (main / TICKETS_REL / f"{ticket}.md").read_text(encoding="utf-8")
    except OSError:
        return ""
    head = text.split("\n---", 1)[0]
    fields = dict(FIELD.findall(head))
    return fields.get("step") or fields.get("status", "")


def actor() -> str:
    """Кто пишет событие: `VEASY_ACTOR`, иначе id сессии Claude Code, иначе `cli` (VE-428)."""
    return os.environ.get(ACTOR_ENV) or os.environ.get(SESSION_ENV) or CLI


_held = threading.local()  # замки захвата, которые держит этот поток: {путь: глубина}


@contextmanager
def claim(root: Path) -> Generator[None]:
    """Замок захвата действия: «пересчитал план → записал start/тикет → закоммитил» под одним
    `flock` на `.git/veasy-claim.lock` основной папки — две сессии не берут одну карточку
    (VE-428). `root` — основная папка (её `.git` — каталог). Вложенный вызов в том же потоке
    проходит сразу: `flock` на новом дескрипторе ждал бы сам себя вечно (VE-683)."""
    git_dir = root / ".git"
    lock = git_dir / CLAIM_LOCK if git_dir.is_dir() else root / CLAIM_LOCK
    held: dict[str, int] = _held.__dict__.setdefault("depth", {})
    key = str(lock)
    if held.get(key):
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held[key] = 1
        yield
    finally:
        held[key] = 0
        os.close(fd)


def reason_codes() -> tuple[str, ...]:
    """Коды причин — ключи словаря `scripts/reasons.py` (VE-802). Словарь берётся при первой
    нужде, не при импорте: копия `flow.py` без соседа (гейт во временном репозитории) пишет
    события без причины; причина без словаря — ImportError, громко."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import reasons

    return tuple(reasons.REASONS)


def __getattr__(name: str) -> tuple[str, ...]:
    if name == "REASONS":  # `flow.REASONS` у потребителей — ключи словаря
        return reason_codes()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def make_event(
    ticket: str,
    step: str,
    event: str,
    why: str = "",
    note: str = "",
    at: datetime | None = None,
    test: str = "",
    actor_: str = "",
    run_id: str = "",
    outcome: str = "",
    to: str = "",
    pid: int = 0,
    alarm: dict[str, str] | None = None,
    on: str = "",
    paths: Sequence[str] = (),
    retry_of: str = "",
    evidence: str = "",
    orch: Mapping[str, str] | None = None,
    tip: str = "",
    from_: str = "",
    rework_run: str = "",
    head: str = "",
    op: str = "",
    by: str = "",
) -> dict[str, Any]:
    """Событие журнала; неверное — ValueError с причиной. `orch` — поля событий `orch`/`decide`
    (`ORCH_FIELDS`, VE-752): нужен `event_id`, у `decide` — `decision`, `why` свободный.
    `alarm` — поля тревоги (`ALARM_FIELDS`): у событий `alarm*` обязателен `alarm_id`, задача —
    карточка или вся доска, `why` свободный.
    `on` — сосед вида VE-NNN, только у `wait --why neighbor|plan-conflict` (VE-744, VE-802).
    `op`, `by` — действие и держатель, только у `stall`/`unstall` (VE-802). `paths` — пути резерва:
    у `reserve`/`unreserve`, `bypass` и у ожидания резерва `wait neighbor` (VE-748, VE-816); у
    `bypass` нужны и `on` — держатель, и `paths`. `tip` — вершина ветки
    круга слияния у `done` шагов слияния (VE-776). `from_` и `rework_run` — шаг и попытка, с
    которых вернули, только у `wait --why rework`; у пропуска `done skipped` `rework_run` — попытка
    возврата. `head` — коммит ветки на конце шага, только у `done` (VE-782)."""
    if tip and event != "done":
        raise ValueError("вершина tip — только у done")
    if head and event != "done":
        raise ValueError("коммит ветки head — только у done")
    if from_ and (event != "wait" or why != "rework"):
        raise ValueError("шаг возврата from — только у `wait --why rework`")
    if rework_run and (event != "wait" or why != "rework") and outcome != SKIPPED:
        raise ValueError("попытка возврата rework_run — только у `wait --why rework` и пропуска")
    if (
        paths
        and event not in (RESERVE, UNRESERVE, BYPASS)
        and (event != "wait" or why != "neighbor")
    ):
        raise ValueError("пути --paths — только у reserve, unreserve, bypass и `wait neighbor`")
    if event == RESERVE and not paths:
        raise ValueError("у `reserve` нужны пути")
    if event == BYPASS and not (on and paths):
        raise ValueError("у `bypass` нужны держатель --on и пути --paths")
    if on and event != BYPASS and (event != "wait" or why not in ON_REASONS):
        raise ValueError("сосед --on — только у bypass и `wait --why neighbor|plan-conflict`")
    if (op or by) and event not in STALL_EVENTS:
        raise ValueError("действие op и держатель by — только у stall и unstall")
    if event in STALL_EVENTS:
        if why not in (codes := reason_codes()):
            raise ValueError(f"у `{event}` причина — одна из {', '.join(codes)}, а не {why!r}")
        if not op:
            raise ValueError(f"у `{event}` нужно действие op")
        if event == STALL and not by:
            raise ValueError("у `stall` нужен держатель by")
    if on and not TICKET.match(on):
        raise ValueError(f"сосед --on — номер вида VE-NNN, а не {on!r}")
    if event not in EVENTS:
        raise ValueError(f"событие — одно из {', '.join(EVENTS)}, а не {event!r}")
    if event in ALARM_EVENTS:
        return _alarm_event(ticket, step, event, why, note, at, actor_, run_id, pid, alarm or {})
    if alarm:
        raise ValueError("поля тревоги — только у событий alarm*")
    if event in (ORCH, DECIDE):
        return _orch_event(ticket, step, event, why, note, at, actor_, orch or {})
    if orch:
        raise ValueError("поля события оркестратора — только у orch и decide")
    if event == "resume" and TICKET.match(ticket):
        pass  # ответ человека у карточки: `step.py resume` (VE-708)
    elif event in BOARD_EVENTS:
        if ticket not in ("", BOARD):
            raise ValueError(f"у `{event}` задача — вся доска ({BOARD!r}), а не {ticket!r}")
        ticket = BOARD
    elif not TICKET.match(ticket):
        raise ValueError(f"задача — номер вида VE-NNN, а не {ticket!r}")
    if event == RED:
        if step not in RED_STEPS:
            raise ValueError(f"шаг `red` — один из {', '.join(RED_STEPS)}, а не {step!r}")
        if why and why not in RED_CAUSES:
            raise ValueError(f"причина `red` — одна из {', '.join(RED_CAUSES)}, а не {why!r}")
        if why == WEAKENED and not note.strip():
            raise ValueError(WEAKENED_NOTE)
    elif retry_of or evidence:
        raise ValueError("повтор --retry-of и свидетельство --evidence — только у события `red`")
    else:
        if why and why not in (codes := reason_codes()):
            raise ValueError(f"причина — одна из {', '.join(codes)}, а не {why!r}")
        if test:
            raise ValueError("тест --test — только у события `red`")
    if event == "wait" and not why:
        raise ValueError("у `wait` нужна причина --why")
    if outcome and (event != "done" or outcome not in OUTCOMES):
        raise ValueError(f"исход — у `done`, один из {', '.join(OUTCOMES)}, а не {outcome!r}")
    if to and event != "done":
        raise ValueError("`to` — только у `done`")
    when = (at or datetime.now()).astimezone().isoformat(timespec="seconds")
    rec: dict[str, Any] = {"ticket": ticket, "step": step, "event": event, "why": why}
    rec |= {"note": note, "at": when}
    if event == RED:
        rec["test"] = test
        rec.update({k: v for k, v in (("retry_of", retry_of), ("evidence", evidence)) if v})
    rec["actor"] = actor_ or actor()
    extra = {"run_id": run_id, "outcome": outcome, "to": to, "pid": str(pid) if pid else ""}
    extra["on"] = on
    extra["tip"] = tip
    extra |= {"from": from_, "rework_run": rework_run, "head": head}
    if event not in STALL_EVENTS:  # эпизод цепочки не свидетельство захвата (VE-802)
        extra["action"] = os.environ.get(ACTION_ENV, "")  # исполнено обёрткой демона (VE-740)
    extra |= {"op": op, "by": by}
    rec.update({k: v for k, v in extra.items() if v})
    if paths:
        rec["paths"] = sorted(set(paths))
    return rec


def _orch_event(
    ticket: str,
    step: str,
    event: str,
    why: str,
    note: str,
    at: datetime | None,
    actor_: str,
    fields: Mapping[str, str],
) -> dict[str, Any]:
    """Событие оркестратора (VE-752): карточка VE-NNN, поля — из `ORCH_FIELDS`."""
    if not TICKET.match(ticket):
        raise ValueError(f"событие оркестратора — у карточки VE-NNN, а не {ticket!r}")
    unknown = sorted(set(fields) - set(ORCH_FIELDS))
    if unknown:
        raise ValueError(f"поля — из {', '.join(ORCH_FIELDS)}, а не {', '.join(unknown)}")
    if not fields.get("event_id"):
        raise ValueError(f"у `{event}` нужен event_id")
    if event == DECIDE and not fields.get("decision"):
        raise ValueError("у `decide` нужно решение decision")
    when = (at or datetime.now()).astimezone().isoformat(timespec="seconds")
    rec: dict[str, Any] = {"ticket": ticket, "step": step, "event": event, "why": why}
    rec |= {"note": note, "at": when, "actor": actor_ or actor()}
    rec.update({k: str(v) for k, v in fields.items() if v})
    return rec


def _alarm_event(
    ticket: str,
    step: str,
    event: str,
    why: str,
    note: str,
    at: datetime | None,
    actor_: str,
    run_id: str,
    pid: int,
    alarm: dict[str, str],
) -> dict[str, str]:
    """Событие тревоги (VE-741): `ticket` — карточка или `board`, поля — из `ALARM_FIELDS`."""
    if ticket not in (BOARD, "") and not TICKET.match(ticket):
        raise ValueError(f"тревога — у карточки VE-NNN или всей доски ({BOARD!r}), а не {ticket!r}")
    unknown = sorted(set(alarm) - set(ALARM_FIELDS))
    if unknown:
        raise ValueError(f"поля тревоги — из {', '.join(ALARM_FIELDS)}, а не {', '.join(unknown)}")
    if not alarm.get("alarm_id"):
        raise ValueError(f"у `{event}` нужен alarm_id")
    if event == ALARM and not (alarm.get("kind") and alarm.get("key")):
        raise ValueError("у `alarm` нужны kind и key")
    when = (at or datetime.now()).astimezone().isoformat(timespec="seconds")
    rec = {"ticket": ticket or BOARD, "step": step, "event": event, "why": why, "note": note}
    rec["at"] = when
    rec["actor"] = actor_ or actor()
    extra = {"run_id": run_id, "pid": str(pid) if pid else "", **alarm}
    rec.update({k: str(v) for k, v in extra.items() if v})
    return rec


def wake_candidate(line: str) -> bool:
    """Может ли строка журнала разбудить оркестратора: строка `gates.jsonl` и нечитаемая — да."""
    try:
        rec: Any = json.loads(line)
    except ValueError:
        return True
    if not isinstance(rec, dict):
        return True
    fields: dict[str, Any] = rec  # pyright: ignore[reportUnknownVariableType]
    event, step = fields.get("event"), str(fields.get("step", ""))
    if event == UNRESERVE and fields.get("why") in CODE_UNRESERVE:
        return False
    if event is None or event in WAKE_EVENTS:
        return True
    if event == "wait":  # `wait machine` шага `live`: карточка вышла из Merge, слот свободен
        return fields.get("why") in WAKE_WAITS or (fields.get("why"), step) == (
            "machine",
            STAGE_RUN,
        )
    if event == "done":
        return not step.startswith(GATE_PREFIX) and step not in QUIET_DONE_STEPS
    return False


def human_line(line: str) -> bool:
    """Ожидание человека: `wait human` или ответ `resume` у карточки — будит сама (UC-1 1b)."""
    try:
        rec: Any = json.loads(line)
    except ValueError:
        return False
    if not isinstance(rec, dict):
        return False
    fields: dict[str, Any] = rec  # pyright: ignore[reportUnknownVariableType]
    if fields.get("event") == "wait":
        return fields.get("why") == "human"
    return fields.get("event") == "resume" and fields.get("ticket") not in ("", BOARD, None)


def write_lines(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def encoded_line(rec: Mapping[str, Any]) -> bytes:
    return (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")


def read_lines(path: Path) -> list[str]:
    """Неподдающаяся декодированию строка потока пропускается целиком."""
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        lines: list[str] = []
        for line in path.read_bytes().splitlines():
            try:
                lines.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                continue
        return lines


def separate_tail(fd: int) -> None:
    """Разделяет полные строки и убирает хвост с оборванной последовательностью UTF-8."""
    offset = os.fstat(fd).st_size
    if not offset or os.pread(fd, 1, offset - 1) == b"\n":
        return
    tail: list[bytes] = []
    while offset:
        start = max(0, offset - 4096)
        block = os.pread(fd, offset - start, start)
        newline = block.rfind(b"\n")
        tail.append(block[newline + 1 :])
        offset = start + newline + 1
        if newline != -1:
            break
    try:
        b"".join(reversed(tail)).decode("utf-8")
    except UnicodeDecodeError:
        os.ftruncate(fd, offset)
    else:
        write_lines(fd, b"\n")


def append(path: Path, rec: Mapping[str, Any]) -> None:
    """Дописывает строку под исключительной блокировкой файла: строки не перемешиваются."""
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        separate_tail(fd)
        write_lines(fd, encoded_line(rec))
    finally:
        os.close(fd)  # закрытие снимает блокировку


def append_once(
    path: Path,
    records: Sequence[Mapping[str, Any]],
    fields: tuple[str, str],
    *,
    event: str = "tokens",
) -> int:
    """Дописывает новые пары ключей. Сканирование и запись держат тот же lock, что append."""
    if not records:
        return 0
    seen: set[tuple[str, str]] = set()
    with path.open("a+b") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        for line in log:
            try:
                row: Any = json.loads(line)
                if not isinstance(row, dict):
                    continue
                data = cast("dict[str, Any]", row)
                if data.get("event") != event:
                    continue
                key = (data.get(fields[0]), data.get(fields[1]))
                if isinstance(key[0], str) and isinstance(key[1], str):
                    seen.add((key[0], key[1]))
            except ValueError:
                continue
        separate_tail(log.fileno())
        written = 0
        for rec in records:
            key = (str(rec[fields[0]]), str(rec[fields[1]]))
            if key in seen:
                continue
            write_lines(log.fileno(), encoded_line(rec))
            seen.add(key)
            written += 1
    return written


def write(rec: Mapping[str, Any], cwd: Path | None = None) -> None:
    """Дописать готовое событие; журнала нет или запись не удалась — `OSError` вызывающему."""
    path = log_path(cwd)
    if path is None:
        raise OSError("основная папка не найдена (вне git) — событие не записано")
    append(path, rec)


def record(
    event: str,
    *,
    ticket: str = "",
    step: str | None = None,
    why: str = "",
    note: str = "",
    test: str = "",
    cwd: Path | None = None,
    actor_: str = "",
    run_id: str = "",
    outcome: str = "",
    to: str = "",
    pid: int = 0,
    on: str = "",
    paths: Sequence[str] = (),
    retry_of: str = "",
    evidence: str = "",
    tip: str = "",
    from_: str = "",
    rework_run: str = "",
    head: str = "",
    op: str = "",
    by: str = "",
) -> bool:
    """Записать событие; задача и шаг по умолчанию — из ветки и тикета. Никогда не бросает."""
    try:
        if event in BOARD_EVENTS:
            ticket, step = ticket or BOARD, step or ""
        ticket = ticket or task_from_branch(cwd)
        if not ticket:
            warn("задача не названа и ветка не `task/VE-NNN` — событие не записано")
            return False
        step = board_step(ticket, cwd) if step is None else step
        rec = make_event(
            ticket,
            step,
            event,
            why,
            note,
            test=test,
            actor_=actor_,
            run_id=run_id,
            outcome=outcome,
            to=to,
            pid=pid,
            on=on,
            paths=paths,
            retry_of=retry_of,
            evidence=evidence,
            tip=tip,
            from_=from_,
            rework_run=rework_run,
            head=head,
            op=op,
            by=by,
        )
        path = log_path(cwd)
        if path is None:
            warn("основная папка не найдена (вне git) — событие не записано")
            return False
        if event == RED and run_id and red_recorded(path, rec):
            return True  # тот же красный того же прогона уже учтён (VE-749)
        append(path, rec)
        return True
    except Exception as exc:  # журнал никогда не роняет вызывающего
        warn(f"событие не записано: {exc}")
        return False


# --- учёт красных (VE-340) ---


# Экранирование pytest в id параметра (`ascii_escaped`): `\\` — сам обратный слеш, не начало
# экранирования; `\xHH`, `\uHHHH`, `\UHHHHHHHH` — знак (VE-870).
_ESCAPE = re.compile(r"\\\\|\\x[0-9a-fA-F]{2}|\\u[0-9a-fA-F]{4}|\\U[0-9a-fA-F]{8}")


def _unescape(m: re.Match[str]) -> str:
    text = m.group(0)
    if text == "\\\\":
        return text
    code = int(text[2:], 16)
    return chr(code) if code >= 0x80 else text


def canon_test(nodeid: str) -> str:
    r"""Одно написание nodeid для сверки (VE-870): экранирование pytest не-ASCII знака (`\u0433`)
    — сам знак (`г`), как его пишет shell; ASCII-экранирование (`\x0a`, `\t`) — как есть."""
    return _ESCAPE.sub(_unescape, nodeid) if "\\" in nodeid else nodeid


def red_key(rec: Mapping[str, Any]) -> tuple[str, ...]:
    """Ключ учёта красного (VE-749): задача, шаг, прогон, тест и причина. Разбор того же прогона
    (`--why …`) — новая запись, а повтор той же записи гейтом или `test_run.py` — нет; тест —
    в приведённом написании `canon_test`."""
    key = [str(rec.get(k) or "") for k in ("ticket", "step", "run_id", "test", "why")]
    key[3] = canon_test(key[3])
    return tuple(key)


def red_recorded(path: Path, rec: Mapping[str, Any]) -> bool:
    """Есть ли в журнале `red` с тем же ключом `red_key`; журнала нет — нет."""
    key = red_key(rec)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in reversed(lines):
        if '"red"' not in line or str(rec.get("run_id")) not in line:
            continue
        try:
            old = json.loads(line)
        except ValueError:
            continue
        if old.get("event") == RED and red_key(old) == key:
            return True
    return False


@dataclass(frozen=True)
class Red:
    ticket: str
    step: str
    test: str
    why: str
    at: float
    note: str = ""
    run_id: str = ""  # прогон, давший красный (VE-751)
    retry_of: str = ""  # повтор прогона `run_id` исходного красного после ремонта среды
    evidence: str = ""  # свидетельство env_check у `infra`


def read_reds(path: Path) -> list[Red]:
    """События `red` журнала по времени; нет файла — пусто, испорченная строка пропускается."""
    out: list[Red] = []
    try:
        lines = read_lines(path)
    except OSError:
        return out
    for line in lines:
        try:
            rec: Any = json.loads(line)
            if rec["event"] != RED:
                continue
            at = datetime.fromisoformat(rec["at"]).timestamp()
            fields = (str(rec["ticket"]), str(rec["step"]), str(rec.get("test", "")))
            why, note = str(rec.get("why", "")), str(rec.get("note", ""))
            link = (str(rec.get(k, "")) for k in ("run_id", "retry_of", "evidence"))
            out.append(Red(*fields, why, at, note, *link))
        except (ValueError, KeyError, TypeError):
            continue
    return sorted(out, key=lambda r: r.at)


def sorted_reds(reds: list[Red]) -> list[Red]:
    """Без неразобранных, которые позже разобраны записью той же задачи, шага и теста (написание
    теста — `canon_test`), и без
    исходного красного, чей прогон повторён после ремонта среды (VE-751): исходное и повтор —
    один результат, счёт по повтору."""
    out: list[Red] = []
    for n, r in enumerate(reds):
        later = reds[n + 1 :]
        if r.run_id and any(x.retry_of == r.run_id and x.ticket == r.ticket for x in later):
            continue
        test = canon_test(r.test)
        if not r.why and any(
            x.why and (x.ticket, x.step, canon_test(x.test)) == (r.ticket, r.step, test)
            for x in later
        ):
            continue
        out.append(r)
    return out


def unsorted_reds(reds: list[Red], ticket: str, step: str) -> list[Red]:
    """Неразобранные красные задачи на шаге: без причины и без более поздней записи с ней."""
    return [r for r in sorted_reds(reds) if not r.why and (r.ticket, r.step) == (ticket, step)]


def red_run(reds: Sequence[Any], n: int) -> str:
    """Прогон случая `reds[n]` (VE-870): свой `run_id`; без него — `run_id` последнего более
    раннего красного той же задачи, шага и теста (`canon_test`), у которого он есть; нет такого —
    `@<at>`. Элементы — по времени, с полями `ticket`, `step`, `test`, `run_id`, `at`."""
    r = reds[n]
    if r.run_id:
        return str(r.run_id)
    key = (r.ticket, r.step, canon_test(r.test))
    for x in reversed(reds[:n]):
        if x.run_id and (x.ticket, x.step, canon_test(x.test)) == key:
            return str(x.run_id)
    return f"@{r.at}"


def flaky_streaks(reds: list[Red], least: int) -> dict[str, int]:
    """Тесты, чьи последние `least` и больше разобранных красных подряд — `flaky`. Тест — в
    написании `canon_test`; повтор записи того же случая (задача, шаг, `red_run`) подряд —
    не новый красный (VE-870). `reds` — весь журнал по времени: прогон записи без `run_id`
    берётся с раннего красного, который `sorted_reds` уже выбросил; счёт — по `sorted_reds`."""
    kept = {id(r) for r in sorted_reds(reds)}
    by_test: dict[str, list[str]] = defaultdict(list)
    last: dict[str, tuple[str, str, str, str]] = {}
    for n, r in enumerate(reds):
        if r.test and r.why and id(r) in kept:
            test = canon_test(r.test)
            case = (r.ticket, r.step, red_run(reds, n), r.why)
            if last.get(test) == case:
                continue
            last[test] = case
            by_test[test].append(r.why)
    out: dict[str, int] = {}
    for test, whys in by_test.items():
        streak = 0
        for why in reversed(whys):
            if why != "flaky":
                break
            streak += 1
        if streak >= least:
            out[test] = streak
    return out


FLAKY_STREAK = 3  # тест мигает столько раз подряд — кандидат на починку или удаление


def render_reds(reds: list[Red], since: str = "") -> str:
    """Красные по причинам, по тестам и по файлам — markdown."""
    streaks = flaky_streaks(reds, FLAKY_STREAK)  # по всему журналу: прогон раннего красного
    reds = sorted_reds(reds)
    causes = (*RED_CAUSES, "")
    head = " | ".join(c or UNSORTED for c in causes)
    title = f"# Красные с {since}" if since else "# Красные за всё время журнала"
    out = [title, ""]
    if not reds:
        return "\n".join([*out, "Красных в журнале нет (`board/flow.jsonl`, событие `red`).", ""])

    def count(items: list[Red]) -> str:
        return " | ".join(str(sum(1 for r in items if r.why == c)) for c in causes)

    def share(items: list[Red], whys: tuple[str, ...]) -> str:
        n = sum(1 for r in items if r.why in whys)
        return f"{n} ({round(100 * n / len(items))}%)"

    shares = " | ".join(name for name, _ in RED_SHARES)
    rule = "|---" * (len(RED_SHARES) + 2) + "|"
    out += ["## Что чинили", "", f"| Шаг | {shares} | Всего |", rule]
    for step in RED_STEPS:
        items = [r for r in reds if r.step == step]
        if items:
            cells = " | ".join(share(items, whys) for _, whys in RED_SHARES)
            out.append(f"| {step} | {cells} | {len(items)} |")
    out += [
        "",
        "Тест — `old-test`, `flaky`, `weakened`; код — `defect`; среда — `infra`.",
        "",
        "## По шагам",
        "",
        f"| Шаг | {head} | Всего |",
        "|---" * (len(causes) + 2) + "|",
    ]
    for step in RED_STEPS:
        items = [r for r in reds if r.step == step]
        if items:
            out.append(f"| {step} | {count(items)} | {len(items)} |")
    for title_, whole in (("Тесты", True), ("Файлы", False)):
        groups: dict[str, list[Red]] = defaultdict(list)
        for r in reds:
            name = r.test if whole else r.test.split("::")[0]
            groups[name or "(не тест: линтер, типы, сборка)"].append(r)
        out += ["", f"## {title_}", "", f"| {title_[:-1]} | {head} | Всего |"]
        out.append("|---" * (len(causes) + 2) + "|")
        for name, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            out.append(f"| `{name}` | {count(items)} | {len(items)} |")
    weak = [r for r in reds if r.why == WEAKENED]
    out += ["", "## Проверка ослаблена (`weakened`)", ""]
    out += [f"- {r.ticket} {r.step} `{r.test or '—'}` — {r.note}" for r in weak] or ["- нет"]
    out += ["", "## Среда: подтверждённый отказ и повтор", ""]
    out += [
        f"- {r.ticket} {r.step} `{r.test or '—'}` — {r.note or '—'}"
        + (f"; свидетельство `{r.evidence}`" if r.evidence else "")
        for r in reds
        if r.why == "infra" and r.evidence
    ] + [
        f"- {r.ticket} {r.step} `{r.test or '—'}` — повтор {r.run_id or '?'} прогона "
        f"{r.retry_of} после ремонта красный: {r.why or UNSORTED}"
        for r in reds
        if r.retry_of
    ] or ["- нет"]
    out += ["", f"## Мигают подряд {FLAKY_STREAK} и больше — починить или удалить", ""]
    out += [f"- `{t}` — подряд: {n}" for t, n in sorted(streaks.items())] or ["- нет"]
    out += [
        "",
        "Дефект ловят тесты с `defect` и `old-test`; тест только с `infra` и `flaky` — шум.",
        "",
    ]
    return "\n".join(out)


def reds_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Учёт красных: по причинам, тестам и файлам")
    parser.add_argument("--since", default="", help="с даты YYYY-MM-DD; по умолчанию — весь журнал")
    parser.add_argument("--log", type=Path, default=None, help="журнал; по умолчанию — общий")
    opts = parser.parse_args(argv)
    path: Path | None = opts.log or log_path()
    reds = read_reds(path) if path else []
    if opts.since:
        start = datetime.fromisoformat(opts.since).astimezone().timestamp()
        reds = [r for r in reds if r.at >= start]
    sys.stdout.write(render_reds(reds, opts.since))
    return 0


def card_main(argv: list[str]) -> int:
    """`flow.py card VE-NNN`: счётчики карточки — возвраты и смерти по шагам, событие
    оркестратора (`board/pull.py`, `card_events`, VE-752)."""
    parser = argparse.ArgumentParser(description="Счётчики карточки: возвраты, смерти, событие")
    parser.add_argument("ticket", metavar="VE-NNN")
    parser.add_argument("--log", type=Path, default=None, help="журнал; по умолчанию — общий")
    opts = parser.parse_args(argv)
    path: Path | None = opts.log or log_path()
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "board"))
    import check  # noqa: PLC0415 — доска импортирует этот модуль, обратный импорт — по вызову
    import pull  # noqa: PLC0415

    flows = check.read_flow_log(path) if path else []
    text = pull.card_events_text(pull.card_events(flows, opts.ticket))
    sys.stdout.write(f"{opts.ticket}: {text or 'возвратов и смертей нет'}\n")
    return 0


def cli_run_id(ticket: str, step: str | None) -> str:
    """Номер попытки для `start` из командной строки (скилы зовут `flow.py` напрямую): шаг доски
    без открытой попытки — новый, иначе `start` её продолжает. Рядом нет `attempts.py` (гейт в
    копии репозитория в тестах) или шаг гейта — без номера."""
    ticket = ticket or task_from_branch()
    root = main_folder()
    if not ticket or root is None:
        return ""
    step = board_step(ticket) if step is None else step
    if step.startswith(GATE_PREFIX):
        return ""
    try:
        import attempts
    except ImportError:
        return ""
    cur = attempts.current(attempts.read_events(root), ticket, step)
    return "" if cur is not None and cur.open else attempts.new_run_id()


def red_target(ticket: str, step: str | None, why: str, test: str) -> tuple[str, str] | int:
    """Разбор `red --why W --test T` без `--run-id` из командной строки (VE-870): неразобранный
    красный задачи на шаге с тем же тестом (`canon_test`) — его написание теста и прогон (несколько
    — самый поздний); нет, а та же причина того же теста уже записана — 0 без записи; иначе — 2,
    отказ с перечнем неразобранных."""
    step = board_step(ticket) if step is None else step
    path = log_path()
    reds = read_reds(path) if path is not None else []
    want = canon_test(test)
    open_ = unsorted_reds(reds, ticket, step)
    hits = [r for r in open_ if canon_test(r.test) == want]
    if hits:
        return hits[-1].test, hits[-1].run_id
    if any(
        (r.ticket, r.step, r.why, canon_test(r.test)) == (ticket, step, why, want) for r in reds
    ):
        print(f"журнал потока: причина {why} `{test}` на шаге {step} уже записана")
        return 0
    listed = ", ".join(dict.fromkeys(f"`{r.test or '(не тест)'}`" for r in open_)) or "—"
    print(
        f"нет неразобранного красного `{test}` на шаге {step}; неразобранные: {listed}",
        file=sys.stderr,
    )
    return 2


def merge_red_to_code(ticket: str, test: str) -> None:
    """Причина `defect`/`weakened` красного `merge:checks` (VE-874): карточка в «Готово к Merge»
    или Merge — в Build/`code` той же командой. Сперва выход из состава поезда: у члена поле
    `train_of` убрано и он вычеркнут из `train:` ведущей, у ведущей остальные теряют `train_of`;
    метка роспуска `dissolved` снимается. Коммит тикетов и журнала — в основной папке под
    замком доски. Иная колонка — без перевода; сбой — предупреждение, код выхода прежний."""
    root = main_folder()
    if root is None or not ticket:
        return
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import flow as board_flow  # noqa: PLC0415 — замок того же модуля, что у `ticket`/`attempts`
    import ticket as tickets  # noqa: PLC0415 — `ticket` импортирует этот модуль

    shown = test or "не тест"
    try:
        with board_flow.claim(root):
            card = tickets.Ticket(root, ticket)
            if card.field("status") not in MERGE_COLUMNS:
                return
            touched = [card]
            lead = card.field("train_of")
            if lead and (root / TICKETS_REL / f"{lead}.md").is_file():
                head = tickets.Ticket(root, lead)
                listed = [n.strip() for n in head.field("train").split(",") if n.strip()]
                if ticket in listed:
                    head.set_fields(train=", ".join(n for n in listed if n != ticket))
                    touched.append(head)
            for other in card.field("train").split(","):
                other = other.strip()
                if other and other != ticket and (root / TICKETS_REL / f"{other}.md").is_file():
                    member = tickets.Ticket(root, other)
                    if member.field("train_of") == ticket:
                        member.set_fields(train_of=None)
                        touched.append(member)
            card.set_fields(train=None, train_of=None, dissolved=None)
            card.set_state("build", "code", f"красный на слиянии: {shown}")
            paths = [str(t.path.relative_to(root)) for t in touched]
            if (root / LOG_REL).exists():
                paths.append(LOG_REL)
            tickets.git(root, "add", "--", *paths)
            if tickets.git(root, "status", "--porcelain", "--", *paths):
                message = f"{ticket}: красный на слиянии — в Build/code"
                tickets.git(root, "commit", "-q", "-m", message, "--", *paths)
    except tickets.TicketError as exc:
        warn(f"{ticket} не переведена в Build/code: {exc}")
        return
    print(f"{ticket}: красный на слиянии — в Build/code ({shown})")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["reds"]:
        return reds_main(argv[1:])
    if argv[:1] == ["card"]:
        return card_main(argv[1:])
    parser = argparse.ArgumentParser(description="Событие журнала потока board/flow.jsonl")
    parser.add_argument("args", nargs="+", metavar="[VE-NNN] start|wait|done|red")
    parser.add_argument(
        "--why",
        default="",
        help=f"причина: у wait — код словаря scripts/reasons.py; у red — {', '.join(RED_CAUSES)}"
        "; у red --step merge:checks причина defect|weakened переводит карточку слияния в "
        "Build/code",
    )
    parser.add_argument("--note", default="", help="пояснение: кто в слотах, чего ждёт")
    parser.add_argument(
        "--on", default="", help="у wait --why neighbor|plan-conflict — карточка-сосед VE-NNN"
    )
    parser.add_argument("--step", default=None, help="шаг; по умолчанию — step: тикета")
    parser.add_argument("--test", default="", help="у red — первый упавший тест (nodeid)")
    parser.add_argument("--outcome", default="", help=f"у done — {', '.join(OUTCOMES)}")
    parser.add_argument(
        "--if-step", default="", help="записать, только если шаг тикета — этот (гейт на `code`)"
    )
    parser.add_argument("--run-id", default="", help="у red — прогон, давший красный (VE-751)")
    parser.add_argument("--retry-of", default="", help="у red — прогон, повтором которого он был")
    parser.add_argument("--evidence", default="", help="у red infra — свидетельство env_check")
    parser.add_argument(
        "--actor", default="", help=f"кто пишет; по умолчанию — ${ACTOR_ENV}, ${SESSION_ENV}, {CLI}"
    )
    opts = parser.parse_args(argv)
    args: list[str] = opts.args
    if len(args) > 2:
        parser.error("лишние аргументы: нужно [VE-NNN] start|wait|done|red")
    ticket, event = (args[0], args[1]) if len(args) == 2 else ("", args[0])
    if event == RED and opts.why == WEAKENED and not opts.note.strip():
        parser.error(WEAKENED_NOTE)
    if opts.on and (event != "wait" or opts.why not in ON_REASONS):
        parser.error("сосед --on — только у `wait --why neighbor|plan-conflict`")
    if opts.on and not TICKET.match(opts.on):
        parser.error(f"сосед --on — номер вида VE-NNN, а не {opts.on!r}")
    if opts.if_step and board_step(ticket or task_from_branch()) != opts.if_step:
        return 0
    test, run_id = opts.test, opts.run_id
    if event == RED and opts.why and opts.test and not opts.run_id:
        found = red_target(ticket or task_from_branch(), opts.step, opts.why, opts.test)
        if isinstance(found, int):
            return found
        test, run_id = found
    written = record(
        event,
        ticket=ticket,
        step=opts.step,
        why=opts.why,
        note=opts.note,
        test=test,
        actor_=opts.actor,
        outcome=opts.outcome,
        on=opts.on,
        run_id=cli_run_id(ticket, opts.step) if event == "start" else run_id,
        retry_of=opts.retry_of,
        evidence=opts.evidence,
    )
    if written and event == RED and opts.step == MERGE_CHECKS and opts.why in CODE_CAUSES:
        merge_red_to_code(ticket or task_from_branch(), test)
    return 0


if __name__ == "__main__":
    sys.exit(main())
