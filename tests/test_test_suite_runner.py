"""Runtime checks for the test-suite command interface."""

from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess
import sys
import json
import ast

import pytest


pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts" / "test_suite.sh"


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(RUNNER), *arguments],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_help_exposes_fail_fast_override_and_reproducible_seed() -> None:
    result = _run("--help")

    assert result.returncode == 0
    assert "--keep-going" in result.stdout
    assert "--seed N" in result.stdout
    assert "coverage" in result.stdout
    assert "peer" in result.stdout
    assert "mutation" in result.stdout
    assert "editorial" in result.stdout
    assert "calls" in result.stdout
    assert "browser-ha" in result.stdout


def test_invalid_seed_fails_before_test_collection() -> None:
    result = _run("fast", "--seed", "not-a-number")

    assert result.returncode == 2
    assert "Seed must be numeric" in result.stderr


def test_mutation_is_refused_in_the_primary_checkout(tmp_path: Path) -> None:
    # Exercise a real primary checkout even when this suite runs in a linked
    # worktree. Never launch mutation testing in the checkout running the test.
    primary = tmp_path / "primary"
    scripts = primary / "scripts"
    scripts.mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet", str(primary)], check=True)
    runner = scripts / "test_suite.sh"
    shutil.copy2(RUNNER, runner)
    paths = scripts / "yaml_paths.sh"
    paths.write_text("#!/usr/bin/env bash\nprintf '%s\\n' 'fixture remote'\n")
    paths.chmod(0o755)
    result = subprocess.run(
        [str(runner), "mutation"], cwd=primary, check=False,
        capture_output=True, text=True, timeout=10,
        env={**os.environ, "PYTHON": sys.executable},
    )

    assert result.returncode == 2
    assert "disposable git worktree" in result.stderr


def _record_suite_call(tmp_path: Path, mode: str, *options: str) -> dict:
    """Exercise the public runner without launching pytest recursively."""
    recorder = tmp_path / "python"
    recorded = tmp_path / "arguments.json"
    recorder.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "if sys.argv[1:] == ['scripts/pbx_test_scope.py']:\n"
        "    print('tests/test_browser_phone_backend_contract.py')\n"
        "elif sys.argv[1:3] == ['-m', 'pytest']:\n"
        "    call = dict(arguments=sys.argv[3:], python=sys.argv[0], "
        "browser_python=os.environ.get('VOIP_BROWSER_PYTHON'))\n"
        "    open(os.environ['RECORDED_ARGS'], 'w').write(json.dumps(call))\n"
    )
    recorder.chmod(0o755)
    ha_python = tmp_path / "ha-python"
    browser_python = tmp_path / "browser-python"
    for interpreter in (ha_python, browser_python):
        if not interpreter.exists():
            interpreter.symlink_to(recorder)
    result = subprocess.run(
        [str(RUNNER), mode, *options], cwd=ROOT, capture_output=True, text=True,
        env={**os.environ, "PYTHON": str(recorder), "HA_PYTHON": str(ha_python),
             "VOIP_BROWSER_PYTHON": str(browser_python),
             "RECORDED_ARGS": str(recorded)},
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(recorded.read_text())


def _record_suite_arguments(tmp_path: Path, mode: str, *options: str) -> list[str]:
    return _record_suite_call(tmp_path, mode, *options)["arguments"]


@pytest.mark.parametrize("mode", ["software-full", "ha", "browser", "browser-ha", "peer", "editorial", "calls"])
def test_direct_suites_forward_reproduction_options(tmp_path: Path, mode: str) -> None:
    arguments = _record_suite_arguments(tmp_path, mode, "--seed", "123", "--keep-going")
    assert "--hypothesis-seed" in arguments
    assert arguments[arguments.index("--hypothesis-seed") + 1] == "123"
    assert arguments.count("--maxfail=0") == 1


def test_editorial_checks_have_their_own_suite(tmp_path: Path) -> None:
    arguments = _record_suite_arguments(tmp_path, "editorial")
    assert {value for value in arguments if value.startswith("tests/")} == {
        "tests/test_documentation_contract.py", "tests/test_text_style.py",
    }
    for mode in ("fast", "software-full"):
        arguments = _record_suite_arguments(tmp_path, mode)
        assert "--ignore=tests/test_documentation_contract.py" in arguments
        assert "--ignore=tests/test_text_style.py" in arguments


def test_browser_suite_selects_all_real_browser_regressions(tmp_path: Path) -> None:
    arguments = _record_suite_arguments(tmp_path, "browser")
    assert arguments[arguments.index("-m") + 1] == "browser_real"
    assert "tests/test_browser_audio_startup.py" in arguments
    assert "tests/test_frontend_media_devices_runtime.py" in arguments
    assert "tests/test_frontend_card_browser_layout.py" in arguments
    assert "tests/test_frontend_video_browser.py" in arguments
    assert "tests/test_frontend_document_presence_browser.py" in arguments
    assert "tests/test_esp_mirror_editor_browser.py" in arguments
    assert "tests/test_esp_mirror_native_controls_browser.py" in arguments
    # New Playwright tests must be assigned to this same executable CI suite.
    playwright_files = set()
    for path in (ROOT / "tests").glob("test_*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            imported = node.module if isinstance(node, ast.ImportFrom) else ""
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "importorskip" and node.args
                    and isinstance(node.args[0], ast.Constant)):
                imported = node.args[0].value
            if isinstance(imported, str) and imported.startswith("playwright."):
                playwright_files.add(str(path.relative_to(ROOT)))
    assert playwright_files <= set(arguments)


def test_logical_browser_regression_uses_the_ha_interpreter(tmp_path: Path) -> None:
    target = "tests/test_browser_logical_availability_ha.py"
    assert target in _record_suite_arguments(tmp_path, "ha")
    for mode in ("fast", "software-full"):
        assert f"--ignore={target}" in _record_suite_arguments(tmp_path, mode)


def test_complete_ha_audit_collects_every_failure(tmp_path: Path) -> None:
    assert _record_suite_arguments(tmp_path, "ha").count("--maxfail=0") == 1


def test_coupled_browser_suite_keeps_native_ha_and_external_driver_separate(tmp_path: Path) -> None:
    call = _record_suite_call(tmp_path, "browser-ha")
    assert call["python"] == str(tmp_path / "ha-python")
    assert call["browser_python"] == str(tmp_path / "browser-python")
    arguments = call["arguments"]
    assert arguments[arguments.index("-m") + 1] == (
        "ha and browser_real and not live and not diagnostic_reference"
    )
    # Reuse the canonical inventory, including modules that mix HA-only and
    # function-level browser marks. Mark selection owns the phase boundary.
    ha_arguments = _record_suite_arguments(tmp_path, "ha")
    assert {value for value in arguments if value.startswith("tests/")} == {
        value for value in ha_arguments if value.startswith("tests/")
    }
    assert "tests/test_shared_account_fidelity_ha.py" in arguments
    assert "tests/test_shared_account_codec_media_ha.py" in arguments
    assert ha_arguments[ha_arguments.index("-m") + 1] == (
        "not live and not browser_real and not diagnostic_reference"
    )


@pytest.mark.parametrize("browser_python", ["", "/missing/browser-python"])
def test_coupled_browser_suite_requires_an_explicit_driver(
    monkeypatch, browser_python: str
) -> None:
    monkeypatch.setenv("PYTHON", sys.executable)
    monkeypatch.setenv("HA_PYTHON", sys.executable)
    monkeypatch.setenv("VOIP_BROWSER_PYTHON", browser_python)
    result = _run("browser-ha")
    assert result.returncode == 2
    assert "VOIP_BROWSER_PYTHON" in result.stderr or "Browser test Python not found" in result.stderr


def test_ha_regressions_are_assigned_to_the_ha_interpreter(tmp_path: Path) -> None:
    """A new HA witness must not disappear from CI or run against stub modules."""
    targets = {str(path.relative_to(ROOT)) for path in (ROOT / "tests").glob("*_ha.py")}
    for path in (ROOT / "tests").glob("test_*.py"):
        for node in ast.parse(path.read_text()).body:
            if (isinstance(node, ast.Assign)
                    and any(isinstance(target, ast.Name) and target.id == "pytestmark"
                            for target in node.targets)
                    and any(isinstance(mark, ast.Attribute) and mark.attr == "ha"
                            and isinstance(mark.value, ast.Attribute) and mark.value.attr == "mark"
                            and isinstance(mark.value.value, ast.Name) and mark.value.value.id == "pytest"
                            for mark in ast.walk(node.value))):
                targets.add(str(path.relative_to(ROOT)))
    recorded = _record_suite_arguments(tmp_path, "ha")
    selected = [value for value in recorded if value.startswith("tests/")]
    assert len(selected) == len(set(selected)), "HA files must be assigned exactly once"
    assert all((ROOT / value).is_file() for value in selected)
    ha_arguments = set(recorded)
    assert targets <= ha_arguments
    for mode in ("fast", "software-full"):
        arguments = set(_record_suite_arguments(tmp_path, mode))
        assert {f"--ignore={target}" for target in targets} <= arguments
