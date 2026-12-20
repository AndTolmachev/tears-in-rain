"""Словарь причин ожидания карточки (VE-802, П-126): код → короткая фраза → чей ход → что снимет.

Один на доску: `flow.REASONS` — ключи словаря (закрытый список журнала), доска, трассировка
`board/why.py` и `pull.py next` берут фразу отсюда. Второго списка причин нет.
Только stdlib, совместим с Python 3.9 (`scripts/flow.py` зовут системным `python3`).
"""

from __future__ import annotations

from typing import NamedTuple

HUMAN, MACHINE, NEIGHBOR, DEFECT = "human", "machine", "neighbor", "defect"
WHOSE = (HUMAN, MACHINE, NEIGHBOR, DEFECT)


class Reason(NamedTuple):
    phrase: str
    whose: str  # один из WHOSE
    clears: str = ""  # что снимет ожидание — строка «снимет:» блока «Сейчас» (VE-877)


REASONS: dict[str, Reason] = {
    # прежние причины `wait`
    "human": Reason("ждёт вас", HUMAN, "ответ человека, `step.py resume`"),
    "machine": Reason("машина занята", MACHINE, "машина освободится"),
    "neighbor": Reason("ждёт соседа", NEIGHBOR, "слияние или ответ держателя"),
    "rework": Reason("доработка", MACHINE, "шаг доработки начнётся"),
    "paused": Reason("пауза", HUMAN, "человек вернёт карточку"),
    "check": Reason("сверка порции", MACHINE, "сверка порции человеком"),
    # отказы цепочки (`chain.refusal`)
    "check-error": Reason("сверка", DEFECT, "✗ сверки исправлен"),
    "main-red": Reason("красный main", DEFECT, "зелёный `main`"),
    "stage-red": Reason("красный «Стейдж»", DEFECT, "зелёный прогон «Стейдж»"),
    "held": Reason("удержана", HUMAN, "снятие удержания"),
    "tried": Reason("повтор после неудачи", DEFECT, "решение оркестратора"),
    "claim-failed": Reason("захват не удался", DEFECT, "повтор захвата"),
    "env": Reason(
        "среда", HUMAN, "`uv sync` в основной папке"
    ),  # нет python основной папки — `uv sync` (VE-828)
    # модельные шаги плана без попытки
    "no-runner": Reason("нет исполнителя", HUMAN, "слушатель доски запущен"),
    "not-started": Reason("ждёт запуска шага", MACHINE, "запуск шага"),
    # резерв файлов
    "plan-conflict": Reason("конфликт планов", DEFECT, "решение конфликта планов"),
    "reserve-human": Reason(
        "резерв у ждущего человека", NEIGHBOR, "ответ человека держателю"
    ),  # VE-816, выводится
    # снятие резерва кодом (VE-861, `scripts/release.py`): `why` события `unreserve`, не ожидание
    "merged": Reason("резерв снят: слита", MACHINE, "—"),
    "closed": Reason("резерв снят: закрыта без работы", HUMAN, "—"),
    # остановки слияния (VE-813): `merge.py` в `stop.json` или `pull.py stop-done --reason`
    "main-conflict": Reason("конфликт с main", DEFECT, "разбор конфликта с main"),
    "red-test": Reason("красный тест", DEFECT, "исправление теста"),
    "github": Reason("сеть GitHub", MACHINE, "сеть GitHub"),
    "push-rejected": Reason("пуш отклонён", DEFECT, "разбор отказа пуша"),
    "clean": Reason("уборка", DEFECT, "уборка закончена"),
    "other": Reason("прочее", DEFECT, "разбор остановки"),
    # выводит доска, события нет
    "gate": Reason("гейт", HUMAN, "человек переведёт карточку"),
    "test-queue": Reason("очередь тестов", MACHINE, "слот тестов освободится"),  # VE-877
    "base": Reason("ждёт слияния опорной", NEIGHBOR, "опорная слита в main"),
    "stage-wait": Reason("ждёт прогон «Стейдж»", MACHINE, "ответ прогона «Стейдж»"),
    "merge-stop": Reason("разбор остановки", DEFECT, "разбор остановки слияния, `merge.py`"),
    "queue": Reason("очередь", NEIGHBOR, "место в колонке освободится"),
    "unexplained": Reason("без причины", DEFECT, "разбор: события в журнале нет"),
}

# Причины, которые выводит доска по колонке и очереди: в журнал их не пишут. `reserve-human` —
# ожидание резерва, чей держатель в это время ждал человека (VE-816): выводит учёт по журналу.
# VE-877: `test-queue` и `stage-wait` — из заметки `wait machine`, `base` — из `after:` и
# «Зависит от», `merge-stop` — из `stop.json` запуска слияния.
DERIVED = (
    *("gate", "queue", "unexplained", "reserve-human"),
    *("test-queue", "base", "stage-wait", "merge-stop"),
)

# Коды причины остановки слияния (VE-813): закрытый список `stop.json` и `stop-done --reason`.
STOP_CAUSES = (
    "main-conflict",
    "red-test",
    "github",
    "stage-red",
    "check-error",
    "push-rejected",
    "clean",
    "other",
)


def phrase(code: str) -> str:
    """Фраза кода; неизвестный код — KeyError: причина вне словаря — дефект."""
    return REASONS[code].phrase


def whose(code: str) -> str:
    return REASONS[code].whose


def clears(code: str) -> str:
    return REASONS[code].clears
