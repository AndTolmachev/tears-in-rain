"""Один ведущий на продукт. Маршрутом управляет координатор."""

import fcntl
import json
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .coordinator import ApprovalChanged, Next, queue
    from .project import Project
    from .workflow import SnapshotChanged
else:
    from coordinator import ApprovalChanged, Next, queue
    from project import Project
    from workflow import SnapshotChanged


def follow(project: Project, ticket: str, run: str, action: str, value: str) -> None:
    with (project.common / "portable-follow.lock").open("a") as leader:
        try:
            fcntl.flock(leader, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps(dict(state="waiting", reason="leader")))
            return
        while True:
            try:
                result = queue(
                    project, ticket, run, action, value, False, None, False, None, following=True
                )
            except SnapshotChanged as exc:
                notice = ApprovalChanged(f"Требуется новое одобрение. {exc}", exc.parent, exc.owner)
                print(json.dumps(notice.waiting, ensure_ascii=False))
                return
            ticket = run = action = value = ""
            if result is None:
                return
            if result == Next.POLL:
                time.sleep(1)
