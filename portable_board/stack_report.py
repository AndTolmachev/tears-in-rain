"""Доказательства выполнения контрольного примера в адаптерах проекта."""

from typing import Any, TypeGuard

EMPTY = "Не выполнено ни одного теста"
WRONG = "Отказ не совпал с примером"
INVALID = "Проверьте ревизию, правила и контрольную замену"


class Stop(Exception):
    """Безопасная причина для карточки."""


def is_array(value: object) -> TypeGuard[list[Any]]:
    return isinstance(value, list)


MODES = ("fast", "red", "fast", "full")
SCOPE = (
    "ticket",
    "repository",
    "component",
    "run_id",
    "base_sha",
    "candidate_sha",
    "settings_version",
    "command_fingerprint",
    "example",
    "replacement",
    "modes",
)


def validate_phase(
    example: dict[str, str], phase: dict[str, Any], mode: str, baseline: list[str]
) -> None:
    tests = phase["tests"]
    if not is_array(tests) or not all(isinstance(t, str) and t.strip() for t in tests):
        raise Stop(INVALID)
    if not tests:
        raise Stop(EMPTY)
    red = mode == "red"
    if (
        len(set(tests)) != len(tests)
        or type(phase["count"]) is not int
        or phase["count"] != len(tests)
        or example["test"] not in tests
        or (red and set(tests) != set(baseline))
        or type(phase["exit_code"]) is not int
        or phase["exit_code"] != int(red)
        or phase.get("failure") != (example if red else None)
        or phase.get("error")
    ):
        raise Stop(WRONG)


def validate_report(request: dict[str, Any], report: dict[str, Any]) -> None:
    try:
        example = request["example"]
        phases = report["phases"]
        if (
            any(report[k] != request[k] for k in SCOPE)
            or request["base_sha"] != request["candidate_sha"]
            or report["test"] != example["test"]
            or set(example) != {"test", "input", "check", "expected", "actual"}
            or not all(isinstance(v, str) and v for v in example.values())
            or example["expected"] == example["actual"]
            or not is_array(phases)
            or len(phases) != len(MODES)
        ):
            raise Stop(INVALID)
        for mode, phase in zip(MODES, phases, strict=True):
            command = request["modes"][mode]
            if phase["mode"] != mode or any(phase[k] != command[k] for k in ("argv", "cwd")):
                raise Stop(INVALID)
            validate_phase(example, phase, mode, phases[0]["tests"])
    except (KeyError, TypeError, AttributeError) as exc:
        raise Stop(INVALID) from exc
