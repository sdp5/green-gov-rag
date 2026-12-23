"""Check that automation only uses CLI commands and options that exist."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import click
import pytest
from typer.main import get_command

from green_gov_rag.cli import app

REPO_ROOT = Path(__file__).resolve().parents[2]
CALLERS = sorted(
    path
    for pattern in (
        ".github/workflows/*.yml",
        "deploy/azure/*.bicep",
        "deploy/docker/airflow/dags/*.py",
        "backend/green_gov_rag/airflow/dags/*.py",
        "backend/green_gov_rag/rag/agent_tools.py",
    )
    for path in REPO_ROOT.glob(pattern)
    if "greengovrag-cli" in path.read_text(encoding="utf-8")
)

# A command runs until the shell chains another one, the line ends or it is quoted.
COMMAND = re.compile(r"greengovrag-cli\s+([^&|;\n]*)")


def _strings(path: Path) -> list[str]:
    """Return the text to search, joining implicitly concatenated Python strings."""
    source = path.read_text(encoding="utf-8")
    if path.suffix != ".py":
        return [source]
    strings = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            strings.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            strings.append(
                "".join(
                    str(part.value) if isinstance(part, ast.Constant) else "VALUE"
                    for part in node.values
                )
            )
    return strings


def _invalid_usages(command_line: str) -> list[str]:
    """Return the unknown subcommands and options in one CLI call."""
    command: click.Command = get_command(app)
    words = command_line.split()
    while isinstance(command, click.Group) and words:
        name = words.pop(0).strip("'\"")
        if name not in command.commands:
            return [f"unknown command '{name}'"]
        command = command.commands[name]

    known = {
        option
        for param in command.params
        for option in (*param.opts, *param.secondary_opts)
    }
    options = re.findall(r"(?<!\S)(--[a-z][a-z-]*)", " ".join(words))
    return [option for option in options if option not in known]


def test_callers_are_found():
    """Guard against the globs silently matching nothing."""
    assert len(CALLERS) >= 8


@pytest.mark.parametrize("path", CALLERS, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_automation_uses_existing_cli_options(path):
    """An unknown option makes the CLI exit 2, which stops the pipeline mid-run."""
    problems = [
        f"{line.strip()[:80]}: {invalid}"
        for text in _strings(path)
        for line in COMMAND.findall(text)
        if re.match(r"(etl|rag|db)\s", line) and (invalid := _invalid_usages(line))
    ]
    assert problems == []
