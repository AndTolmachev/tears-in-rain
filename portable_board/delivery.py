"""Доставка конкретного слияния в разрешённую ветку проекта."""

import secrets
import subprocess
from hashlib import sha256
from pathlib import Path

from project import environment, git, origin_main, push_target


def destination(common: Path, expected: str, *, interrupted: bool) -> str:
    url = origin_main(common) if interrupted else push_target(common)
    if sha256(url.encode()).hexdigest() != expected:
        raise ValueError("Изменился адрес origin. Проверьте назначение отправки")
    return url


def send(root: Path, url: str, head: str) -> str:
    try:
        result = subprocess.run(
            [
                "git",
                "push",
                "--porcelain",
                "--no-follow-tags",
                "--recurse-submodules=no",
                "--",
                url,
                f"{head}:refs/heads/main",
            ],
            cwd=root,
            env=environment() | {"LC_ALL": "C"},
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if not result.returncode:
        return "done"
    if any(
        line.startswith(b"!\t")
        and any(
            marker in line
            for marker in (b":refs/heads/main\t[remote rejected]", b":refs/heads/main\t[rejected]")
        )
        for line in result.stdout.splitlines()
    ):
        return "stop"
    return "unknown"


def confirmed(root: Path, url: str, head: str) -> bool:
    result = history(root, url, head)
    return result is not None and result[1]


def history(root: Path, url: str, head: str) -> tuple[str, bool] | None:
    """Вершина и наличие head в её истории. При ошибке чтения результат неизвестен."""
    ref = f"refs/portable-board/{secrets.token_hex(12)}"
    try:
        git(
            root,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--",
            url,
            f"refs/heads/main:{ref}",
        )
        try:
            tip = git(root, "rev-parse", "--verify", ref)
            if tip == head:
                return tip, True
            result = subprocess.run(
                ["git", "--no-optional-locks", "merge-base", "--is-ancestor", head, tip],
                cwd=root,
                env=environment(),
                capture_output=True,
                timeout=30,
            )
            if result.returncode not in (0, 1):
                return None
            return tip, result.returncode == 0
        finally:
            git(root, "update-ref", "-d", ref)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
