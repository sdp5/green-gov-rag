"""Check that automation only uses CLI commands and options that exist."""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

import click
import pytest
import yaml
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
    assert len(CALLERS) >= 7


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


CHAINED = [
    path
    for path in CALLERS
    if path.suffix != ".py" and "db load-chunks" in path.read_text(encoding="utf-8")
]


def test_chained_callers_are_found():
    """Two ETL workflows and the Azure template chain every stage."""
    assert len(CHAINED) == 3


@pytest.mark.parametrize("path", CHAINED, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_chained_stages_continue_after_a_failure_and_report_it(path, tmp_path):
    """One bad document must not stop the index update, nor look like success."""
    [line] = [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if "db load-chunks" in line
    ]
    script = line[line.index("s=0;") :].strip()
    script = script.rstrip("\\\"'").replace("\\$", "$")

    log = tmp_path / "log"
    cli = tmp_path / "greengovrag-cli"
    cli.write_text(f'#!/bin/sh\necho "$1 $2" >> {log}\n[ "$2" != "$FAIL" ]\n')
    cli.chmod(0o755)
    stages = ["etl ingest", "etl parse", "etl chunk", "db load-chunks", "rag index"]

    for fail, code in (("none", 0), ("ingest", 1), ("load-chunks", 1), ("index", 1)):
        log.write_text("")
        result = subprocess.run(
            ["sh", "-c", script],
            env={"PATH": f"{tmp_path}:/usr/bin:/bin", "FAIL": fail},
            check=False,
        )
        assert result.returncode == code
        assert log.read_text().splitlines() == stages


@pytest.mark.parametrize(
    "path",
    [p for p in CALLERS if "dags" in p.parts and "load-chunks" in p.read_text()],
    ids=lambda p: str(p.relative_to(REPO_ROOT)),
)
def test_airflow_stages_continue_after_a_failure(path):
    """Every stage after ingest must run even if an earlier one failed."""
    rules = {}
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            args = {
                kw.arg: kw.value.value
                for kw in node.keywords
                if isinstance(kw.value, ast.Constant)
            }
            if "bash_command" in {kw.arg for kw in node.keywords}:
                rules[args["task_id"]] = args.get("trigger_rule")
    assert rules == {
        "ingest_documents": None,
        "parse_documents": "all_done",
        "chunk_documents": "all_done",
        "load_chunks_to_db": "all_done",
        "build_vector_index": "all_done",
        "test_rag_query": None,
    }


def test_legislation_links_match_their_entry():
    """A download link must be for the same title as the entry's source page."""
    config = yaml.safe_load(
        (REPO_ROOT / "backend/configs/documents_config.yml").read_text(encoding="utf-8")
    )
    register_id = re.compile(
        r"legislation\.gov\.au/(?:Series/|Details/)?([CF]\d{4}\w+)"
    )
    mismatched = [
        (entry["title"], url)
        for entry in config["documents"]
        if (source := register_id.search(entry["source_url"]))
        for url in entry["download_urls"]
        if (target := register_id.search(url)) and target[1] != source[1]
    ]
    assert mismatched == []


def test_federal_legislation_is_not_pinned_to_a_date():
    """A dated link keeps serving the old law after an amendment."""
    config = (REPO_ROOT / "backend/configs/documents_config.yml").read_text("utf-8")
    links = re.findall(r"- (https://www\.legislation\.gov\.au/\S+)", config)
    assert links
    assert [link for link in links if "/latest/text/original/pdf" not in link] == []


def test_state_legislation_is_not_pinned_to_an_old_version():
    """As-made and dated links serve law without its later amendments."""
    config = (REPO_ROOT / "backend/configs/documents_config.yml").read_text("utf-8")
    links = re.findall(
        r"- (https://\S*legislation\.(?:nsw|qld|sa)\.gov\.au/\S+)", config
    )
    assert links
    pinned = [x for x in links if re.search(r"/asmade/|/\d{4}[-.]\d\d[-.]\d\d/", x)]
    assert pinned == []
    assert len(links) == len(set(links))
