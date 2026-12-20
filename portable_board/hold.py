#!/usr/bin/env python3
"""Удержание карточки (VE-740): события `hold`/`release` журнала потока.

`pull.py hold VE-NNN --why …` пишет `hold`, `pull.py release VE-NNN` — `release`. Удержанная
карточка не получает новых автоматических захватов — ни у демона доски, ни у сессий: `plan()`
уводит её в «Ждёт человека», а `pull.py take`, `attempts.begin` и `attempts.capture_run`
перепроверяют удержание под замком захвата. Удержание не останавливает уже работающего
исполнителя (остановка — VE-742). Состояние — последнее из `hold`/`release` карточки в журнале:
переживает перезапуск, снимается только явным `release`.

Только стандартная библиотека: модуль идёт и системным python3.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import flow

HOLD, RELEASE = "hold", "release"
HANDOFF = "handoff:"  # удержание `step.py run --here` (VE-742): владелец — сессия, её действия идут


@dataclass(frozen=True)
class Hold:
    """Почему, кем и когда удержана карточка."""

    why: str
    actor: str
    at: float

    @property
    def text(self) -> str:
        when = datetime.fromtimestamp(self.at).strftime("%Y-%m-%d %H:%M")
        return f"удержана: {self.why}, {self.actor or '—'}, {when}"


def own(found: Hold | None, me: str) -> bool:
    """Удержание — перехват этой сессией: её действия по карточке пропускаются, остальным нет."""
    return found is not None and found.why.startswith(HANDOFF) and bool(me) and found.actor == me


def held(flows: Iterable[Any]) -> dict[str, Hold]:
    """Удержанные карточки по событиям журнала (`check.FlowEvent` и подобные) — последнее решает."""
    out: dict[str, Hold] = {}
    for e in sorted((e for e in flows if e.event in (HOLD, RELEASE)), key=lambda e: e.at):
        if e.event == HOLD:
            out[e.ticket] = Hold(str(e.note or ""), str(getattr(e, "actor", "") or ""), e.at)
        else:
            out.pop(e.ticket, None)
    return out


def read(root: Path | None) -> dict[str, Hold]:
    """Удержания прямо из журнала: `attempts.read_events` строк `hold` не читает."""
    path = flow.log_path(root)
    if path is None:
        return {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    out: dict[str, Hold] = {}
    for line in lines:
        if f'"event": "{HOLD}"' not in line and f'"event": "{RELEASE}"' not in line:
            continue
        try:
            rec: Any = json.loads(line)
            at = datetime.fromisoformat(rec["at"]).timestamp()
            ticket = str(rec["ticket"])
        except (ValueError, KeyError, TypeError):
            continue
        if rec.get("event") == HOLD:
            out[ticket] = Hold(str(rec.get("note") or ""), str(rec.get("actor") or ""), at)
        elif rec.get("event") == RELEASE:
            out.pop(ticket, None)
    return out
