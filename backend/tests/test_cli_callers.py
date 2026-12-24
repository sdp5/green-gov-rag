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
        "deploy/docker/*.sh",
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
    assert len(CALLERS) >= 5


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


ETL_SCRIPT = REPO_ROOT / "deploy/docker/run-etl.sh"
STAGES = ["etl ingest", "etl parse", "etl chunk", "db load-chunks", "rag index"]


def _run_etl(tmp_path, fail="none", parsers=True, store="pgvector"):
    """Run the ETL script with stand-ins for Python and the CLI."""
    log = tmp_path / "log"
    log.write_text("")
    for name, body in {
        "greengovrag-cli": f'echo "$*" >> {log}\n[ "$2" != "$FAIL" ]',
        "python": f"exit {0 if parsers else 1}",
    }.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "FAIL": fail}
    if store:
        env["VECTOR_STORE_TYPE"] = store
    result = subprocess.run(["sh", str(ETL_SCRIPT)], env=env, check=False)
    return result.returncode, log.read_text().splitlines()


@pytest.mark.parametrize("fail", ["none", *(stage.split()[1] for stage in STAGES)])
def test_etl_continues_after_a_failure_and_reports_it(fail, tmp_path):
    """One bad document must not stop the index update, nor look like success."""
    code, calls = _run_etl(tmp_path, fail)
    assert (code == 0) is (fail == "none")
    assert [" ".join(call.split()[:2]) for call in calls] == STAGES


@pytest.mark.parametrize("store", ["pgvector", "qdrant"])
def test_etl_indexes_into_the_configured_store(store, tmp_path):
    """The API searches the same store, so a fixed name would leave it empty."""
    assert f"--vector-store {store}" in _run_etl(tmp_path, store=store)[1][-1]


@pytest.mark.parametrize("missing", [{"parsers": False}, {"store": None}])
def test_etl_stops_before_it_starts_without_its_requirements(missing, tmp_path):
    """The API image has no PDF parsers: every table would be lost without an error."""
    code, calls = _run_etl(tmp_path, **missing)
    assert code != 0
    assert calls == []


def test_every_cloud_runs_the_same_etl_script():
    """A copy of the commands in one cloud's files soon differs from the other's."""
    github = REPO_ROOT / ".github/workflows"
    bicep = (REPO_ROOT / "deploy/azure/main.bicep").read_text("utf-8")
    aws = (github / "aws-etl-scheduled.yml").read_text("utf-8")
    azure = (github / "azure-etl-scheduled.yml").read_text("utf-8")
    assert "/app/run-etl.sh" in bicep
    assert "/app/run-etl.sh" in aws
    assert not any("greengovrag-cli" in text for text in (bicep, aws, azure))
    assert "--args" not in azure  # it would be added to the template's command
    dockerfile = (REPO_ROOT / "deploy/docker/backend.Dockerfile").read_text("utf-8")
    assert "COPY deploy/docker/run-etl.sh /app/run-etl.sh" in dockerfile


@pytest.mark.parametrize("cloud", ["aws", "azure"])
@pytest.mark.parametrize(
    ("workflow", "switch"),
    [
        ("etl-scheduled", "ETL_CLOUD"),
        ("deploy-backend", "API_CLOUD"),
        ("deploy-frontend", "FRONTEND_CLOUD"),
    ],
)
def test_a_setting_chooses_the_cloud(cloud, workflow, switch):
    """No job may run in a cloud that its setting doesn't name."""
    path = REPO_ROOT / f".github/workflows/{cloud}-{workflow}.yml"
    jobs = yaml.safe_load(path.read_text("utf-8"))["jobs"]
    assert {job["if"] for job in jobs.values()} == {f"vars.{switch} == '{cloud}'"}


def test_two_etl_runs_never_overlap():
    """Both clouds write to the same database."""
    groups = [
        job["concurrency"]
        for path in (REPO_ROOT / ".github/workflows").glob("*-etl-scheduled.yml")
        for job in yaml.safe_load(path.read_text("utf-8"))["jobs"].values()
    ]
    assert groups == [{"group": "etl", "cancel-in-progress": False}] * 2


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
