"""Проверка правил подключённого проекта на контрольном примере."""

import base64
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from project import Project, is_object, locked, replace
from stack_report import (
    EMPTY,
    INVALID,
    MODES,
    SCOPE,
    WRONG,
    Stop,
    is_array,
    validate_phase,
    validate_report,
)


def rules(root: Path, component: str) -> dict[str, Any]:
    return json.loads((root / ".board/checks.json").read_bytes())[component]


def describe_rules(root: Path, component: str) -> str:
    config = rules(root, component)
    lines = [f"Источник {config['source']}, порог покрытия {config['coverage']}%"]
    for mode, purpose in (("red", "для примера"), ("fast", "до ревью"), ("full", "до слияния")):
        argv = config["modes"][mode]["argv"]
        lines.append(
            f"{mode} {purpose} — {' '.join(argv[1:] if argv[1:3] == ['-m', 'pytest'] else argv)}"
        )
    return "\n".join(lines)


IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,100}")
MISSING = "pytest не установлен"
ERROR = "Ошибка запуска или отчёта pytest"
MISSED = "пропустил дефект"
TIMEOUT = "Истекло время проверки"


def inside(tree: Path, name: str) -> Path:
    path = (tree / name).resolve()
    if Path(name).is_absolute() or not path.is_relative_to(tree):
        raise Stop(INVALID)
    return path


def snapshot(root: Path, sha: str) -> bytes:
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise Stop(INVALID)
    return subprocess.run(
        ["git", "--no-replace-objects", "archive", "--format=tar", sha],
        cwd=root,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
        timeout=30,
        check=True,
        capture_output=True,
    ).stdout


def isolated(argv: list[str], tree: Path) -> list[str]:
    """Доступ только к снимку, системным библиотекам и среде Python."""
    if argv[1:3] != ["-m", "pytest"] or not Path(argv[0]).is_absolute():
        raise Stop(INVALID)
    env = Path(argv[0]).parent.parent.resolve()
    if not (env / "pyvenv.cfg").is_file() or env == Path("/"):
        raise Stop(INVALID)
    profile = """
    (version 1)
    (deny default)
    (allow process-exec sysctl-read file-read-metadata)
    (allow file-read* (literal "/") (subpath "/usr") (subpath "/System") (subpath "/Library")
        (subpath "/dev") (subpath "/private/etc")
        (subpath (param "ENV")) (subpath (param "BASE")))
    (allow file-write* (literal "/dev/null"))
    (allow file-read* file-write* (subpath (param "TREE")))
    """
    base = Path(argv[0]).resolve().parent.parent
    if base == Path("/") or not (base / "lib").is_dir():
        raise Stop(INVALID)
    return [
        "/usr/bin/sandbox-exec",
        "-D",
        f"ENV={env}",
        "-D",
        f"BASE={base}",
        "-D",
        f"TREE={tree}",
        "-p",
        profile,
        *argv,
    ]


def execute(tree: Path, command: dict[str, Any], phase: dict[str, Any], target: str) -> list[str]:
    output = tree / ".probe.xml"
    output.unlink(missing_ok=True)
    process = subprocess.run(
        [*isolated(command["argv"], tree), "-p", "no:cacheprovider", "--junitxml", str(output)],
        cwd=inside(tree, command["cwd"]),
        env=dict(
            HOME=str(tree),
            TMPDIR=str(tree),
            PATH="/usr/bin:/bin",
            PYTHONDONTWRITEBYTECODE="1",
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            LANG="en_US.UTF-8",
        ),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )
    phase["exit_code"] = process.returncode
    if b"No module named pytest" in process.stderr:
        raise Stop(MISSING)
    if output.is_symlink() or not output.is_file():
        raise Stop(ERROR)
    xml = ET.parse(output).getroot()
    suite = xml.find("testsuite")
    if (
        xml.tag != "testsuites"
        or len(xml) != 1
        or suite is None
        or suite.findall(".//error")
        or suite.get("errors") != "0"
        or suite.get("tests") != str(len(suite.findall("testcase")))
        or suite.get("failures") != str(len(suite.findall("testcase/failure")))
    ):
        raise Stop(ERROR)
    cases = [c for c in suite.iter("testcase") if c.find("skipped") is None]
    phase["count"] = len(cases)
    if not cases:
        raise Stop(EMPTY)
    failed = [c for c in cases if c.find("failure") is not None]
    if len(failed) == 1:
        case = failed[0]
        facts = {prop.attrib["name"]: prop.attrib["value"] for prop in case.iter("property")}
        failure = dict(
            test=case.attrib["name"].removeprefix("test_"),
            input=facts.get("input"),
            check=facts.get("check"),
        )
        message = case.find("failure")
        # Первая строка может быть пояснением автора. Требуем также точный diff pytest.
        if message is not None and (
            match := re.fullmatch(
                r"AssertionError: assert '([^'\r\n]*)' == '([^'\r\n]*)'"
                r"\n *\n  - \2\n  \+ \1",
                message.get("message", ""),
            )
        ):
            failure.update(actual=match[1], expected=match[2])
        phase["failure"] = failure
        if case.attrib["name"] != f"test_{target}":
            raise Stop(WRONG)
    if len(failed) > 1 or bool(failed) != (process.returncode == 1):
        raise Stop(ERROR)
    return sorted(c.attrib["classname"] + "::" + c.attrib["name"] for c in cases)


def unpack(archive: bytes, tree: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        if any(not (m.isfile() or m.isdir()) for m in tar):
            raise Stop(INVALID)
        tar.extractall(tree, filter="data")


def check(root: Path, request: dict[str, Any], phases: list[dict[str, Any]]) -> None:
    sha = request["base_sha"]
    if sha != request["candidate_sha"]:
        raise Stop(INVALID)
    archive = snapshot(root, sha)
    example = request["example"]
    change = request["replacement"]
    target = example["test"]
    if (
        any(
            not isinstance(example.get(key), str) or not example[key]
            for key in ("test", "input", "check", "expected", "actual")
        )
        or example["expected"] == example["actual"]
    ):
        raise Stop(INVALID)
    baseline = []
    for mode in ("fast", "red", "fast"):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            unpack(archive, tree)
            if (
                hashlib.sha256((tree / ".board/checks.json").read_bytes()).hexdigest()
                != request["settings_version"]
            ):
                raise Stop(INVALID)
            command = rules(tree, request["component"])["modes"][mode]
            if mode == "red":
                path = inside(tree, change["path"])
                source = path.read_text()
                if (
                    path.suffix != ".py"
                    or path.name.startswith("test_")
                    or path.name.endswith("_test.py")
                    or path.name == "conftest.py"
                    or "tests" in path.relative_to(tree).parts
                    or source.count(change["before"]) != 1
                    or change["before"] == change["after"]
                ):
                    raise Stop(INVALID)
                path.write_text(source.replace(change["before"], change["after"]))
            phase: dict[str, Any] = dict(mode=mode, count=0, exit_code=None)
            phases.append(phase)
            tests = execute(tree, command, phase, target)
            if sum(t.endswith("::test_" + target) for t in tests) != 1 or (
                baseline and tests != baseline
            ):
                raise Stop(ERROR)
            baseline = tests
            if mode == "fast" and phase["exit_code"] != 0:
                raise Stop(ERROR)
            if mode == "red":
                if phase["exit_code"] == 0:
                    raise Stop(f"{target} {MISSED}" if IDENTIFIER.fullmatch(target) else MISSED)
                if phase["exit_code"] != 1 or phase.get("failure") != example:
                    raise Stop(WRONG)


def verify(project: Project, root: Path, request: dict[str, object]) -> dict[str, object]:
    ticket, repo, component, run = (
        str(request[k]) for k in ("ticket", "repository", "component", "run_id")
    )
    if not project.valid_id(ticket) or not all(
        IDENTIFIER.fullmatch(k) for k in (repo, component, run)
    ):
        raise ValueError(INVALID)
    folder = project.board.parent / ".runs" / "checks" / ticket / repo / component
    current = folder / "current"
    report = folder / f"{run}.json"
    phases: list[dict[str, Any]] = []
    result: dict[str, Any] = {
        k: request[k]
        for k in (
            "ticket",
            "repository",
            "component",
            "run_id",
            "base_sha",
            "candidate_sha",
            "settings_version",
        )
    }
    example = request.get("example")
    if isinstance(example, dict) and "test" in example:
        result["test"] = example["test"]
    with locked(project):
        if folder.resolve() != folder:
            raise ValueError(INVALID)
        folder.mkdir(parents=True, exist_ok=True)
        report.touch(exist_ok=False)
        replace(current, run)
    reason = ""
    try:
        check(root, request, phases)
    except Stop as exc:
        reason = str(exc)
    except subprocess.TimeoutExpired:
        reason = TIMEOUT
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        ET.ParseError,
        tarfile.TarError,
        subprocess.CalledProcessError,
    ):
        reason = ERROR
    with locked(project):
        if not current.exists() or current.read_text() != run:
            reason = "Есть более новая попытка"
        result.update(
            phases=phases,
            admitted=not reason,
            red_confirmed=not reason,
            reason=reason,
            checked_at=datetime.now().astimezone().isoformat(),
            next_actor=f"Исполнитель проекта {repo}" if reason else "Координатор",
        )
        replace(report, json.dumps(result, ensure_ascii=False))
    return result


def repositories(project: Project, ticket: str) -> list[dict[str, object]]:
    """Под блокировкой проекта читаем только завершённые текущие попытки."""
    rows: list[dict[str, object]] = []
    root = project.board.parent / ".runs" / "checks" / ticket
    if root.resolve() != root:
        return rows
    for pointer in sorted(root.glob("*/*/current")):
        folder = pointer.parent
        repo, component = folder.relative_to(root).parts
        try:
            if pointer.resolve() != pointer:
                continue
            run = pointer.read_text()
            if not all(IDENTIFIER.fullmatch(k) for k in (repo, component, run)):
                continue
            path = folder / f"{run}.json"
            if path.is_symlink():
                continue
            data = json.loads(path.read_bytes())
            if (data["ticket"], data["repository"], data["component"], data["run_id"]) != (
                ticket,
                repo,
                component,
                run,
            ):
                continue
            sha = data["candidate_sha"]
            if not re.fullmatch("[0-9a-f]{40}", sha):
                continue
            reason = data["reason"]
            if reason not in (
                "",
                MISSING,
                ADAPTER_ERROR,
                EMPTY,
                ERROR,
                WRONG,
                INVALID,
                TIMEOUT,
                MISSED,
            ) and not re.fullmatch(r"[a-zA-Z0-9_-]+ пропустил дефект", reason):
                reason = ERROR
            admitted = data["admitted"] is True and data["red_confirmed"] is True and not reason
            rows.append(
                dict(
                    repository=repo,
                    component=component,
                    candidate_sha=sha,
                    admitted=admitted,
                    reason=reason,
                    checked_at=datetime.fromisoformat(data["checked_at"]).strftime("%H:%M"),
                    next_actor="Координатор" if admitted else f"Исполнитель проекта {repo}",
                )
            )
        except (ValueError, TypeError, KeyError, OSError):
            continue
    return rows


ADAPTER_ERROR = "Ошибка запуска или отчёта адаптера"


# npm запускает тест в дочернем Node. Снимаем место сравнения до того,
# как адаптер проекта перехватит AssertionError и напечатает свой отчёт.
ASSERT_TRACE = """
import assert from 'node:assert/strict';
import {syncBuiltinESMExports} from 'node:module';
import {getCallSites} from 'node:util';
import {fileURLToPath} from 'node:url';
for (const key of ['equal', 'strictEqual']) {
    const compare = assert[key];
    assert[key] = function(actual, expected, ...args) {
        if (typeof actual === 'string' && typeof expected === 'string') {
            const frames = getCallSites(200);
            const sites = frames.length === 200 ? [] : frames.slice(1)
                .filter(site => !site.scriptName.startsWith('node:'))
                .map(({scriptName, lineNumber, columnNumber}) => [
                    scriptName.startsWith('file:') ? fileURLToPath(scriptName) : scriptName,
                    lineNumber, columnNumber]);
            console.error('probe-assert:' + JSON.stringify([sites, actual, expected]));
        }
        return compare(actual, expected, ...args);
    };
}
syncBuiltinESMExports();
"""


def assertion_stack(
    tree: Path, trace: bytes, example: dict[str, str], red: bool
) -> list[tuple[Path, int, int]]:
    stack: list[tuple[Path, int, int]] = []
    for line in trace.splitlines():
        if not line.startswith(b"probe-assert:"):
            continue
        frames, actual, expected = json.loads(line.removeprefix(b"probe-assert:"))
        if expected != example["expected"] or actual != example["actual" if red else "expected"]:
            continue
        if stack or not frames:
            raise Stop(INVALID)
        for filename, row, column in frames:
            path = Path(filename).resolve()
            if not path.is_relative_to(tree) or not path.is_file():
                raise Stop(INVALID)
            stack.append((path.relative_to(tree), row, column))
    if not stack:
        raise Stop(INVALID)
    return stack


def execute_adapter(tree: Path, phase: dict[str, Any], name: str) -> bytes:
    argv = phase["argv"]
    if argv[0] != "npm":
        raise Stop(INVALID)
    npm = shutil.which("npm")
    node = shutil.which("node")
    if not npm or not node:
        raise Stop(ADAPTER_ERROR)
    profile = """
    (version 1)
    (deny default)
    (allow process-fork sysctl-read file-read-metadata)
    (allow process-exec (literal (param "NODE")) (literal "/bin/sh") (literal "/bin/bash"))
    (allow file-read* (literal "/") (subpath "/usr/lib") (subpath "/System")
        (literal "/bin/sh") (literal "/bin/bash") (literal "/dev/null") (literal "/dev/urandom")
        (subpath (param "NPM")) (literal (param "NODE"))
        (regex #"^/opt/homebrew/Cellar/.*/lib/.*[.]dylib$"))
    (allow file-write* (literal "/dev/null"))
    (allow file-read* file-write* (subpath (param "TREE")))
    """
    cli = Path(npm).resolve()
    process = subprocess.run(
        [
            "/usr/bin/sandbox-exec",
            "-D",
            f"TREE={tree}",
            "-D",
            f"NODE={Path(node).resolve()}",
            "-D",
            f"NPM={cli.parent.parent}",
            "-p",
            profile,
            node,
            str(cli),
            *argv[1:],
        ],
        cwd=inside(tree, phase["cwd"]),
        env=dict(
            HOME=str(tree),
            TMPDIR=str(tree),
            PATH=f"{Path(node).parent}:/bin",
            npm_config_cache=str(tree / ".npm"),
            npm_config_offline="true",
            npm_config_node_options="--import=data:text/javascript;base64,"
            + base64.b64encode(ASSERT_TRACE.encode()).decode(),
            OPENSSL_CONF="/dev/null",
            npm_config_loglevel="silent",
            npm_config_update_notifier="false",
            PROBE_PHASE=name,
            LANG="en_US.UTF-8",
        ),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )
    phase["exit_code"] = process.returncode
    try:
        data = json.loads(process.stdout)
    except ValueError as exc:
        raise Stop(ADAPTER_ERROR) from exc
    if not is_object(data) or set(data) != {"tests", "failures"}:
        raise Stop(ADAPTER_ERROR)
    tests = data["tests"]
    failures = data["failures"]
    if not is_array(tests) or not is_array(failures) or len(failures) > 1:
        raise Stop(ADAPTER_ERROR)
    phase.update(tests=tests, count=len(tests))
    if failures:
        phase["failure"] = failures[0]
        if not isinstance(failures[0], dict):
            raise Stop(WRONG)

    return process.stderr


def check_entrypoints(tree: Path, modes: dict[str, Any], implementation: Path) -> None:
    """Разрешаем только прямой запуск Node с однозначным путём к тесту."""
    for mode in set(MODES):
        command = modes[mode]
        match command["argv"]:
            case ["npm", "test"]:
                name = "test"
            case ["npm", "run", str(name)] if IDENTIFIER.fullmatch(name):
                pass
            case _:
                raise Stop(INVALID)
        cwd = inside(tree, command["cwd"])
        scripts = json.loads((cwd / "package.json").read_bytes())["scripts"]
        entry = re.fullmatch(r"node +([a-zA-Z0-9_./-]+)", scripts[name])
        if not entry or "pre" + name in scripts or "post" + name in scripts:
            raise Stop(INVALID)
        target = inside(tree, str(cwd.relative_to(tree) / entry[1]))
        if not target.is_file() or target.samefile(implementation):
            raise Stop(INVALID)


# Замкнутая грамматика чистого модуля. Никаких импортов, вызовов или
# исполняемых инструкций. После await стек сравнения может потерять тест.
_STRING_LITERAL = r"""(?:"[^"\\\r\n]*"|'[^'\\\r\n]*')"""
_RESULT_MODULE = re.compile(
    r"\s*export\s+const\s+[a-zA-Z_$][\w$]*\s*=\s*"
    r"\(\s*(?P<arg>[a-zA-Z_$][\w$]*)\s*:\s*string\s*\)\s*(?::\s*string\s*)?=>\s*"
    rf"(?:(?P=arg)\s*===\s*(?P<key>{_STRING_LITERAL})\s*\?\s*"
    rf"(?P<yes>{_STRING_LITERAL})\s*:\s*)?(?P<other>{_STRING_LITERAL})\s*;?\s*",
    re.ASCII,
)


def result_span(source: str, value: str, expected: str) -> tuple[int, int]:
    """Вычислить выбранную ветвь на входе примера без исполнения кода проекта."""
    module = _RESULT_MODULE.fullmatch(source)
    if not module:
        raise Stop(INVALID)
    key = module["key"]
    branch = "yes" if key and key[1:-1] == value else "other"
    if module[branch][1:-1] != expected:
        raise Stop(INVALID)
    return module.span(branch)


def replace_result(path: Path, change: dict[str, str], example: dict[str, str]) -> None:
    source = path.read_bytes().decode()
    before, after = change["before"], change["after"]
    if path.suffix != ".ts" or source.count(before) != 1 or before == after:
        raise Stop(INVALID)
    start, end = result_span(source, example["input"], example["expected"])
    updated = source.replace(before, after)
    new_start, new_end = result_span(updated, example["input"], example["actual"])
    if source[:start] != updated[:new_start] or source[end:] != updated[new_end:]:
        raise Stop(INVALID)
    path.write_text(updated)


def check_adapter(archive: bytes, request: dict[str, Any], result: dict[str, Any]) -> None:
    change = request["replacement"]
    phases = result["phases"]
    baseline_stack = None
    for index, mode in enumerate(MODES):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp).resolve()
            unpack(archive, tree)
            config = rules(tree, request["component"])
            if mode == "red":
                path = inside(tree, config["implementation"])
                if baseline_stack is None or any(
                    path.samefile(tree / file) for file, _, _ in baseline_stack
                ):
                    raise Stop(INVALID)
                check_entrypoints(tree, config["modes"], path)
                if (
                    path != inside(tree, change["path"])
                    or {"test", "tests", "__tests__", ".board"}.intersection(
                        path.relative_to(tree).parts
                    )
                    or re.search(r"(^test[_.]|[._](test|spec)[.])", path.name)
                    or path.name in ("package.json", ".npmrc")
                    or path in (inside(tree, name) for name in config["lockfiles"])
                ):
                    raise Stop(INVALID)
                replace_result(path, change, request["example"])
            command = config["modes"][mode]
            phase = dict(
                mode=mode, argv=command["argv"], cwd=command["cwd"], count=0, exit_code=None
            )
            phases.append(phase)
            trace = execute_adapter(tree, phase, mode if index else "baseline")
            validate_phase(request["example"], phase, mode, phases[0]["tests"])
            if index == 0:
                baseline_stack = assertion_stack(tree, trace, request["example"], False)
            elif (
                mode == "red"
                and assertion_stack(tree, trace, request["example"], True) != baseline_stack
            ):
                raise Stop(INVALID)
    validate_report(request, result)


def inputs(root: Path, request: dict[str, Any]) -> dict[str, Any]:
    version = hashlib.sha256(inside(root, ".board/checks.json").read_bytes()).hexdigest()
    if version != request["settings_version"]:
        raise Stop(INVALID)
    config = rules(root, request["component"])
    modes = config["modes"]
    for mode in ("red", "fast", "full"):
        command = modes[mode]
        argv = command["argv"]
        if not is_array(argv) or not argv or not all(isinstance(a, str) and a for a in argv):
            raise Stop(INVALID)
        if not inside(root, command["cwd"]).is_dir():
            raise Stop(INVALID)
    locks: dict[str, str] = {}
    if "format" in config:
        if config["format"] != "test-report-v1" or not is_array(config["lockfiles"]):
            raise Stop(INVALID)
        if config["implementation"] != request["replacement"]["path"]:
            raise Stop(INVALID)
        for name in config["lockfiles"]:
            locks[name] = hashlib.sha256(inside(root, name).read_bytes()).hexdigest()
    scope = (
        dict(modes=modes, implementation=config["implementation"]) if "format" in config else modes
    )
    fingerprint = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    return dict(
        modes=modes, command_fingerprint=fingerprint, lockfiles=locks, format=config.get("format")
    )


def confirmed_inputs(root: Path, request: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    if request["base_sha"] != request["candidate_sha"]:
        raise Stop(INVALID)
    archive = snapshot(root, request["base_sha"])
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp).resolve()
        unpack(archive, tree)
        settings = inputs(tree, request)
    if inputs(root, request) != settings:
        raise Stop(INVALID)
    return settings, archive


INPUT_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    ET.ParseError,
    tarfile.TarError,
    subprocess.CalledProcessError,
)


def readiness(project: Project, root: Path, request: dict[str, object]) -> dict[str, object]:
    ticket, repo, component, run = (
        str(request[k]) for k in ("ticket", "repository", "component", "run_id")
    )
    action = request["action"]
    if (
        not project.valid_id(ticket)
        or not all(IDENTIFIER.fullmatch(k) for k in (repo, component, run))
        or action not in ("inspect", "approve", "run")
    ):
        raise ValueError(INVALID)
    folder = project.board.parent / ".runs" / "checks" / ticket / repo / component
    current = folder / "current"
    consent = folder / "consent"
    report = folder / f"{run}.json"
    root = root.resolve()
    result: dict[str, Any] = {
        k: request[k] for k in SCOPE if k not in ("command_fingerprint", "modes")
    }
    result.update(
        state="failed",
        admitted=False,
        red_confirmed=False,
        phases=[],
        reason=INVALID,
        next_actor=f"Исполнитель проекта {repo}",
    )
    with locked(project):
        if folder.resolve() != folder or current.is_symlink() or consent.is_symlink():
            raise ValueError(INVALID)
        folder.mkdir(parents=True, exist_ok=True)
        try:
            settings, archive = confirmed_inputs(root, request)
            result.update(settings, test=result["example"]["test"])
        except (Stop, subprocess.TimeoutExpired, *INPUT_ERRORS):
            current.unlink(missing_ok=True)
            return result
        fingerprint = settings["command_fingerprint"]
        modes = settings["modes"]
        proposal = ", ".join(
            f"{m}: {' '.join(modes[m]['argv'])} ({modes[m]['cwd']})"
            for m in ("red", "fast", "full")
        )
        if settings["format"]:
            proposal += f", файл реализации для подмены — {result['replacement']['path']}"
        agreement = fingerprint if settings["format"] else json.dumps(modes, sort_keys=True)
        if not consent.exists() or consent.read_text() != agreement:
            current.unlink(missing_ok=True)
            if action != "approve" or request.get("command_fingerprint") != fingerprint:
                result.update(
                    state="consent_required",
                    reason=f"Нужно согласие владельца на {proposal}",
                    next_actor="Владелец",
                )
                return result
            replace(consent, agreement)
        if current.exists():
            previous = current.read_text()
            path = folder / f"{previous}.json"
            if (
                IDENTIFIER.fullmatch(previous)
                and not path.is_symlink()
                and path.is_file()
                and path.stat().st_size
            ):
                old = json.loads(path.read_bytes())
                if (
                    old.get("run_id") == previous
                    and (old.get("state") == "passed" or action == "inspect")
                    and all(
                        old.get(k) == result[k]
                        for k in (*SCOPE, "lockfiles", "format")
                        if k != "run_id"
                    )
                ):
                    return old
            current.unlink(missing_ok=True)
        if action != "run":
            result.update(
                state="evidence_required", reason=f"Нужно доказательство запуска {proposal}"
            )
            return result
        report.touch(exist_ok=False)
        pending = dict(result, state="evidence_required", reason=f"Выполняется {proposal}")
        replace(report, json.dumps(pending, ensure_ascii=False))
        replace(current, run)
    reason = ""
    try:
        if settings["format"]:
            check_adapter(archive, dict(request, **settings), result)
        else:
            check(root, request, result["phases"])
    except Stop as exc:
        reason = str(exc)
    except subprocess.TimeoutExpired:
        reason = TIMEOUT
    except INPUT_ERRORS:
        reason = ADAPTER_ERROR if settings["format"] else ERROR
    with locked(project):
        try:
            if not current.exists() or current.read_text() != run:
                reason = "Есть более новая попытка"
            elif consent.read_text() != agreement or inputs(root, request) != settings:
                reason = INVALID
        except (Stop, *INPUT_ERRORS):
            reason = INVALID
        result.update(
            state="failed" if reason else "passed",
            reason=reason,
            admitted=not reason,
            red_confirmed=not reason,
            checked_at=datetime.now().astimezone().isoformat(),
            next_actor=f"Исполнитель проекта {repo}" if reason else "Координатор",
        )
        replace(report, json.dumps(result, ensure_ascii=False))
    return result
