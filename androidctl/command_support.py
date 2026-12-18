"""Diagnostics shared by device commands."""

import json


class CommandError(RuntimeError):
    """A command that could not do what it was asked, with nothing left to try."""


def quote(value: str) -> str:
    """Quote a value for an error message, with JSON's escaping rules."""
    return json.dumps(value, ensure_ascii=False)
