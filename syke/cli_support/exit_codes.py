"""Shared semantic CLI exit codes and self-healing JSON error envelopes."""

from __future__ import annotations

from typing import Any

import click

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_AUTH = 3
EXIT_RUNTIME = 4
EXIT_HUMAN_REQUIRED = 5
EXIT_DATA = 6
EXIT_PENDING = 20
EXIT_PEER_UNAVAILABLE = 21

EXIT_CODE_DOCS: dict[str, str] = {
    "0": "Completed synchronously",
    "1": "General execution failure",
    "2": "Invalid usage, unknown peer, hop limit, or staged public approval",
    "3": "Missing or invalid provider auth / revoked device key",
    "4": "Daemon, Pi runtime, or relay unreachable",
    "5": "Human-gated action blocked in AI agent harness",
    "6": "Missing local file/DB/memex or blocked secret path",
    "20": "Async peer job queued (check later with `syke ask --job <id>`)",
    "21": "Live-only peer request failed because target peer is asleep/offline (never SSH)",
}


class SykeClickException(click.ClickException):
    """Click exception with an explicit Syke exit code."""

    def __init__(self, message: str, *, exit_code: int = EXIT_FAILURE) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class SykeAuthException(SykeClickException):
    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=EXIT_AUTH)


class SykeRuntimeException(SykeClickException):
    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=EXIT_RUNTIME)


class SykeDataException(SykeClickException):
    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=EXIT_DATA)


def provider_resolution_exit_code(exc: Exception) -> int:
    if isinstance(exc, ValueError):
        return EXIT_USAGE
    if isinstance(exc, RuntimeError):
        return EXIT_AUTH
    return EXIT_FAILURE


def build_error_envelope(
    *,
    code: str,
    message: str,
    command: str = "",
    target_field: str | None = None,
    allowed_values: list[str] | None = None,
    do_not_do: str | None = None,
    recovery_hint: str | None = None,
    corrected_command: str | None = None,
    human_command: str | None = None,
    next_actions: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Build a standardized self-healing JSON error envelope for agents."""
    err_obj: dict[str, Any] = {
        "code": code,
        "message": message,
    }
    if target_field:
        err_obj["target_field"] = target_field
    if allowed_values is not None:
        err_obj["allowed_values"] = allowed_values
    if do_not_do:
        err_obj["do_not_do"] = do_not_do
    if recovery_hint:
        err_obj["recovery_hint"] = recovery_hint
    if corrected_command:
        err_obj["corrected_command"] = corrected_command
    if human_command:
        err_obj["human_command"] = human_command

    return {
        "schema": "syke.error.v1",
        "ok": False,
        "command": command,
        "data": None,
        "error": err_obj,
        "next_actions": next_actions or [],
    }
