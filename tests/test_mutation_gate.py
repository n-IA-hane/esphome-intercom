"""Behavioral contract for the mutation effectiveness gate."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tomllib

import pytest


ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "check_mutation_score.py"


def run_gate(tmp_path: Path, report: dict[str, int], minimum: float) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "mutation.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(GATE), str(path), "--minimum", str(minimum)],
        text=True,
        capture_output=True,
        check=False,
    )


def test_bounded_timeout_counts_as_detected_mutation(tmp_path: Path) -> None:
    result = run_gate(
        tmp_path,
        {"killed": 60, "survived": 35, "timeout": 5},
        65.0,
    )

    assert result.returncode == 0
    assert "mutation_score=65.00% detected=65" in result.stdout


def test_uncovered_mutations_reduce_the_score(tmp_path: Path) -> None:
    result = run_gate(tmp_path, {"killed": 1, "no_tests": 99}, 63.5)
    assert result.returncode == 1
    assert "mutation_score=1.00%" in result.stdout
    assert "no_tests=99" in result.stdout


def test_survivor_and_interrupted_run_still_fail(tmp_path: Path) -> None:
    low_score = run_gate(
        tmp_path,
        {"killed": 59, "survived": 40, "timeout": 1},
        65.0,
    )
    interrupted = run_gate(
        tmp_path,
        {
            "killed": 65,
            "survived": 35,
            "timeout": 0,
            "check_was_interrupted_by_user": 1,
        },
        65.0,
    )

    assert low_score.returncode == 1
    assert interrupted.returncode == 1


@pytest.mark.parametrize("report", [
    {}, {"total": 0}, {"no_tests": 9}, {"killed": 1, "total": 9},
    {"killed": 2, "survived": -1}, {"killed": 9, "skipped": 1},
])
def test_no_score_without_a_complete_run_and_executed_tests(tmp_path, report):
    assert run_gate(tmp_path, report, 0).returncode != 0


def test_configured_mutation_targets_and_witnesses_are_present():
    # This runs in normal software CI, including environments without mutmut.
    config = ROOT / "pyproject.toml"
    result = subprocess.run([sys.executable, GATE, "--config", config, "--preflight"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    settings = tomllib.loads(config.read_text())["tool"]["mutmut"]
    assert {path.removeprefix("custom_components/voip_stack/") for path in settings["only_mutate"]} >= {
        "pbx/call/registry.py", "pbx/runtime/registry.py", "ha/services/service_endpoints.py",
        "drivers/sip/session_cleanup.py", "core/sip_transaction.py", "drivers/sip/sip_video_relay.py",
        "apps/queue/coordinator.py",
    }


def mutation_project(tmp_path):
    (tmp_path / "source").mkdir()
    (tmp_path / "source/call.py").write_text("def call(): return 42\n")
    (tmp_path / "source/queue.py").write_text("def turn(): return 7\n")
    (tmp_path / "test_call.py").write_text("def test_call(): pass\n")
    config = tmp_path / "pyproject.toml"
    config.write_text('[tool.mutmut]\nsource_paths = ["source/"]\n'
                      'only_mutate = ["source/call.py", "source/queue.py"]\n'
                      'pytest_add_cli_args_test_selection = ["test_call.py"]\n')
    return config


@pytest.mark.parametrize("missing", ["source/queue.py", "test_call.py"])
def test_preflight_names_the_missing_file_even_if_another_target_exists(tmp_path, missing):
    config = mutation_project(tmp_path)
    (tmp_path / missing).unlink()
    result = subprocess.run([sys.executable, GATE, "--config", config, "--preflight"],
                            capture_output=True, text=True)
    assert result.returncode != 0 and missing in result.stderr


def test_preflight_rejects_an_empty_test_module(tmp_path):
    config = mutation_project(tmp_path)
    (tmp_path / "test_call.py").write_text("# No remaining witnesses\n")
    result = subprocess.run([sys.executable, GATE, "--config", config, "--preflight"],
                            capture_output=True, text=True)
    assert result.returncode != 0 and "test_call.py" in result.stderr


def test_score_requires_test_evidence_for_every_target(tmp_path):
    config = mutation_project(tmp_path)
    output = tmp_path / "mutants"
    (output / "source").mkdir(parents=True)
    report = output / "mutmut-cicd-stats.json"
    report.write_text(json.dumps({"killed": 2, "total": 2}))
    call = "source.call.x_call"
    queue = "source.queue.x_turn"
    tests = ["test_call.py::test_call"]
    (output / "mutmut-stats.json").write_text(json.dumps({
        "tests_by_mangled_function_name": {call: tests, queue: tests},
    }))
    (output / "source/call.py.meta").write_text(json.dumps({"exit_code_by_key": {call + "__mutmut_1": 1}}))

    def check():
        return subprocess.run([sys.executable, GATE, "--config", config, report], capture_output=True, text=True)

    assert check().returncode != 0
    metadata = output / "source/queue.py.meta"
    metadata.write_text(json.dumps({"exit_code_by_key": {queue + "__mutmut_1": None}}))
    sample = [sys.executable, GATE, "--config", config, "--sample", call + "__mutmut_1"]
    result = subprocess.run(sample, capture_output=True, text=True)
    assert result.returncode == 0 and "mutation_sample_killed=1" in result.stdout
    assert "mutation_score" not in result.stdout
    assert subprocess.run([*sample, queue + "__mutmut_1"], capture_output=True).returncode != 0
    assert check().returncode != 0
    metadata.write_text(json.dumps({"exit_code_by_key": {queue + "__mutmut_1": 33}}))
    report.write_text(json.dumps({"killed": 1, "no_tests": 1, "total": 2}))
    assert check().returncode != 0
    metadata.write_text(json.dumps({"exit_code_by_key": {queue + "__mutmut_1": 1}}))
    report.write_text(json.dumps({"killed": 2, "total": 2}))
    result = check()
    assert result.returncode == 0, result.stderr
