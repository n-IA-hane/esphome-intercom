#!/usr/bin/env python3
"""Fail when a mutmut result falls below the accepted effectiveness floor."""

from __future__ import annotations

import argparse
import ast
from fnmatch import fnmatch
import json
from pathlib import Path
import tomllib


def pytest_itemcollected(item) -> None:
    """Compatibility for mutmut 3.7's stats collector, loaded only by the mutation runner."""
    # pytest 9.2 removed the private attribute read by mutmut. Keep the
    # public ID intact and supply the alias on these collected items only.
    if not hasattr(item, "_nodeid"):
        item._nodeid = item.nodeid


def scope(config: Path) -> tuple[list[str], list[str]]:
    settings = tomllib.loads(config.read_text(encoding="utf-8"))["tool"]["mutmut"]
    roots = settings["source_paths"]
    targets = settings["only_mutate"]
    tests = settings["pytest_add_cli_args_test_selection"]
    if not isinstance(roots, list) or not roots:
        raise ValueError("Missing mutation source_paths")
    for kind, names in (("targets", targets), ("tests", tests)):
        if not isinstance(names, list) or not names or len(set(names)) != len(names):
            raise ValueError(f"Expected a non-empty, unique list of mutation {kind}")
        for name in names:
            path = Path(name)
            if (path.is_absolute() or ".." in path.parts or path.suffix != ".py"
                    or not (config.parent / path).is_file()):
                raise ValueError(f"Missing or invalid mutation {kind} path: {name}")
    for test in tests:
        tree = ast.parse((config.parent / test).read_text(encoding="utf-8"), filename=test)
        if not any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and node.name.startswith("test_") for node in ast.walk(tree)):
            raise ValueError(f"No test functions in {test}")
    for target in targets:
        if not any(Path(target).is_relative_to(root) for root in roots) or any(
                fnmatch(target, pattern) for pattern in settings.get("do_not_mutate", ())):
            raise ValueError(f"Mutation target outside the selected sources: {target}")
    return targets, tests


def evidence(directory: Path, targets: list[str], tests: list[str], sample: list[str]) -> int:
    """Check mutmut's per-file evidence before accepting its aggregate."""
    stats = json.loads((directory / "mutmut-stats.json").read_text())
    associations = stats["tests_by_mangled_function_name"]
    selected = set(tests)
    witnesses = set()
    total = 0
    outcomes = {}
    for target in targets:
        data = json.loads((directory / (target + ".meta")).read_text())
        results = data["exit_code_by_key"]
        total += len(results)
        tested = set()
        for name in results:
            names = associations.get(name.partition("__mutmut_")[0], ())
            owners = selected.intersection(test.partition("::")[0] for test in names)
            if owners:
                tested.add(name)
                witnesses.update(owners)
        if not tested:
            raise ValueError(f"No mutation with a covering test for {target}")
        if sample:
            outcomes.update((name, results[name]) for name in sample if name in tested)
        else:
            if None in results.values():
                raise ValueError(f"Incomplete mutation run for {target}")
            # mutmut 3.7 records pytest exit 0/1 and several bounded timeout codes.
            if not any(results[name] in (0, 1, 36, -24, 24, 152, 255) for name in tested):
                raise ValueError(f"No tests executed for {target}")
    if absent := selected - witnesses:
        raise ValueError(f"No recorded mutations reached by: {', '.join(sorted(absent))}")
    if sample:
        # A sample must demonstrate actual pytest failures. Timeouts and
        # incomplete runs cannot qualify it or produce a campaign score.
        failed = sorted(name for name in sample if outcomes.get(name) != 1)
        if failed:
            raise ValueError(f"Sample mutations not killed by tests: {', '.join(failed)}")
        print(f"mutation_sample_killed={len(set(sample))}")
    return total


def score_report(report: dict[str, int], minimum: float, expected: int | None) -> int:
    if (not isinstance(report, dict) or not 0 <= minimum <= 100
            or any(type(value) is not int or value < 0 for value in report.values())):
        raise ValueError("Invalid mutation threshold or counts")

    killed = int(report.get("killed", 0))
    survived = int(report.get("survived", 0))
    timeout = int(report.get("timeout", 0))
    suspicious = int(report.get("suspicious", 0))
    no_tests = int(report.get("no_tests", 0))
    interrupted = int(report.get("check_was_interrupted_by_user", 0))
    assessed = killed + survived + timeout + suspicious + no_tests
    # A bounded timeout is a detected behavioral regression, not a survivor.
    # Mutmut uses it when a mutation removes cancellation or termination and
    # the selected test cannot complete within the calibrated deadline.
    detected = killed + timeout
    score = 100.0 * detected / assessed if assessed else 0.0
    print(
        f"mutation_score={score:.2f}% detected={detected} killed={killed} survived={survived} "
        f"timeout={timeout} no_tests={no_tests}"
    )
    if (interrupted or report.get("skipped") or report.get("segfault")
            or killed + survived + timeout == 0 or score < minimum
            or report.get("total", assessed) != assessed
            or (expected is not None and report.get("total") != expected)):
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path, nargs="?")
    parser.add_argument("--minimum", type=float, default=63.5)
    parser.add_argument("--config", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--sample", nargs="+", default=[])
    args = parser.parse_args()
    if args.preflight or args.sample:
        if args.report or not args.config:
            parser.error("Preflight and sample checks require --config and no score report")
    elif not args.report:
        parser.error("Missing mutation report")
    try:
        expected = None
        if args.config:
            targets, tests = scope(args.config)
            if args.preflight:
                print(f"mutation_targets={len(targets)} test_files={len(tests)}")
                return 0
            expected = evidence(args.config.parent / "mutants", targets, tests, args.sample)
            if args.sample:
                return 0
        return score_report(json.loads(args.report.read_text()), args.minimum, expected)
    except (OSError, KeyError, SyntaxError, TypeError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
