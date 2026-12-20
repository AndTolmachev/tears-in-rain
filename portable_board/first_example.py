"""Первый пример через чат. На stdin пара [заявка, доверенный контекст подключения]."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from project import is_object, publish, replace

Data = dict[str, Any]


def name(value: str) -> str:
    if not re.fullmatch(r"[\w-][\w.-]*", value):
        raise ValueError
    return value


def inspect(root: Path, components: Data, sources: dict[str, list[str]]) -> tuple[str, str, str]:
    ambiguous = None
    for component, directory in components.items():
        name(component)
        if Path(directory).is_absolute() or ".." in Path(directory).parts:
            raise ValueError
        folder = (root / directory).resolve(strict=True)
        if not folder.is_relative_to(root) or not folder.is_dir():
            raise ValueError
        if all((folder / file).is_file() for file in ("pyproject.toml", "package.json")):
            ambiguous = component
    if ambiguous:
        return (
            "needs_stack",
            f"В {ambiguous} есть pyproject.toml и package.json.",
            "Какой стек использовать для компонента?",
        )
    for schema, owners in sources.items():
        if type(owners) is not list or not set(owners) <= components.keys():
            raise ValueError
        if len(set(owners)) > 1:
            return (
                "needs_owner",
                f"Схему {name(schema)} описывают {', '.join(owners)}.",
                "Кто владеет схемой ответа?",
            )
    return "needs_architecture", "Состав сохранён.", "Согласуйте стек и границы компонентов."


def prepare(
    request: Data, context: Data, data: Data, root: Path, result: Data
) -> tuple[str, str, str]:
    if (
        not data.get("goal")
        or request.get("goal_id") != data.get("goal_id")
        or request.get("architecture_approved") is not True
        or request.get("stack") != "Python"
        or request["components"] != {"books": "."}
        or result["resource"] != "books"
    ):
        return (
            "needs_architecture",
            "Нет согласованного примера.",
            "Уточните цель, стек и границы books.",
        )
    isbn = request["isbn"]
    if not re.fullmatch(r"[0-9]{13}", isbn):
        raise ValueError
    data["components"] = request["components"]
    if context.get("write_root") != str(root) or not os.access(root, os.W_OK):
        return (
            "needs_write",
            "Нет права записи.",
            "Разрешите запись books.py и test_books.py в books.",
        )
    if context.get("execute") is not True or context.get("isolated") is not True:
        return "blocked", "Нет разрешения или изоляции.", "Разрешите изолированный запуск."
    path = context["path"]
    if not all(Path(part).is_absolute() for part in path.split(os.pathsep)) or not shutil.which(
        "python3", path=path
    ):
        return (
            "blocked",
            "В окружении проекта нет python3.",
            "Предоставьте python3 и повторите запрос.",
        )
    return launch(root, path, isbn, result)


def launch(root: Path, path: str, isbn: str, result: Data) -> tuple[str, str, str]:
    catalog = f'''"""Поиск книги в локальном каталоге."""

import sys

BOOKS = {{"{isbn}": "Оптика"}}


def find(isbn: str) -> str | None:
    return BOOKS.get(isbn)


if __name__ == "__main__":
    print(find(sys.argv[1]))
'''
    test = f'''import unittest

from books import find


class CatalogTest(unittest.TestCase):
    def test_isbn(self):
        self.assertEqual(find("{isbn}"), "Оптика")
'''
    if any(entry.name != ".git" for entry in root.iterdir()):
        return "blocked", "Папка books не пуста.", "Сверьте существующие файлы."
    try:
        for filename, text in (("books.py", catalog), ("test_books.py", test)):
            target = root / filename
            publish(target, text)
            if target.is_symlink() or target.read_text(encoding="utf-8") != text:
                return "blocked", "Файл изменился.", "Сверьте содержимое books."
        run = subprocess.run(
            ["python3", "books.py", isbn],
            cwd=root,
            env={"PATH": path, "PYTHONUTF8": "1"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return "blocked", "Истекло время запуска.", "Проверьте окружение books."
    except OSError:
        return (
            "blocked",
            "Не удалось создать или запустить пример.",
            "Проверьте доступ к books и python3.",
        )
    if run.returncode or run.stdout.strip() != "Оптика".encode():
        return "blocked", "Поиск не подтвердил результат.", "Сверьте запуск books.py."
    result["check"] = dict(
        cwd=".", argv=["python3", "-m", "unittest", "test_books"], input=isbn, expected="Оптика"
    )
    return "prepared", f"Для {isbn} найдена «Оптика».", "Проверим поиск подготовленным тестом?"


def apply(request: Data, context: Data, data: Data, root: Path) -> Data:
    action = request["action"]
    result: Data = dict(resource=name(request["resource"]), admitted=False, link=None)
    if action == "goal":
        goal = request["goal"].strip()
        if not goal:
            raise ValueError
        # В управлении остаются только логические имена подключённых корней.
        for field, label in (("root", result["resource"]), ("management", "управление")):
            goal = re.sub(re.escape(context[field]) + r"(?=$|[\s.,;:!?)»])", label, goal)
        if re.search(r"(?<!\w)/|\\|[A-Za-z]:/|~/", goal):
            raise ValueError
        # Только первая цель допускает прежний формат prepare без ключа цели.
        if "goal" in data and goal != data["goal"]:
            data["goal_id"] = request["request_id"]
        data["goal"] = goal
        result["goal_id"] = data.get("goal_id")
        state, reason, step = (
            "needs_architecture",
            "Цель сохранена.",
            "Каковы стек и границы проекта?",
        )
    else:
        components = request["components"]
        if not is_object(components) or not components:
            raise ValueError
        if action == "inspect":
            state, reason, step = inspect(root, components, request.get("schema_sources", {}))
            data["components"] = components
        elif action == "prepare":
            state, reason, step = prepare(request, context, data, root, result)
        else:
            raise ValueError
    return dict(
        result, state=state, reason=reason, next=step, components=data.get("components", {})
    )


def first_example(request: Data, *, context: Data) -> Data:
    """Сверить подключение до чтения. Повтор ключа возвращает сохранённый ответ без действий."""
    if not is_object(request) or not is_object(context):
        raise ValueError
    if any(request[k] != context[k] for k in ("product", "version", "management", "root")):
        raise ValueError
    product = name(request["product"])
    key = name(request["request_id"])
    version = request["version"]
    if type(context["version"]) is not int or type(version) is not int or version < 1:
        raise ValueError
    management = Path(context["management"]).resolve(strict=True)
    root = Path(context["root"]).resolve(strict=True)
    if not root.is_dir() or root.is_relative_to(management) or management.is_relative_to(root):
        raise ValueError
    board = management / "board"
    path = board / "first-example.json"
    lock_path = management / ".git" / "portable-board.lock"
    if any(item.is_symlink() for item in (board, path, lock_path.parent, lock_path)):
        raise ValueError
    board.mkdir(exist_ok=True)
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data: Data = {"product": product, "version": version, "requests": {}}
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["product"] != product or data["version"] > version:
                raise ValueError
        previous = data["requests"].get(key)
        if previous:
            if previous["digest"] != digest:
                raise ValueError
            return previous["result"]
        if data["version"] != version:
            data.pop("components", None)
            data["version"] = version
        result = apply(request, context, data, root)
        data["requests"][key] = dict(digest=digest, result=result)
        replace(path, json.dumps(data, ensure_ascii=False))
        return result


def main() -> int:
    try:
        request, context = json.load(sys.stdin)
        print(json.dumps(first_example(request, context=context), ensure_ascii=False))
    except (ValueError, KeyError, TypeError, AttributeError, OSError):
        print(
            json.dumps({"reason": "Проверьте заявку, ключ и доступ к проекту."}, ensure_ascii=False)
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
