"""Shared patches for Codex command-building tests."""

from contextlib import contextmanager
from unittest import mock


@contextmanager
def codex_command_platform(platform: str):
    """Pin ``sys.platform`` and stub codex discovery for command building."""
    with mock.patch("sys.platform", platform), mock.patch(
        "agy_task.backends.codex._locate_codex_cmd", return_value=["codex"]
    ):
        yield
