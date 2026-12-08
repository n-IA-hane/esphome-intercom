#!/usr/bin/env python3
"""Run the reviewer's unchanged D13 text queries on a clean Git test tree.

The optional ownership split is a separate, conservative import classification.
It does not change a query, subtract aliases, or infer that a test is fragile.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "custom_components.voip_stack"
QUERIES = {
    "monkeypatch_occurrences": r"grep -rhoE 'monkeypatch\.setattr\(' tests | wc -l",
    "monkeypatch_files": r"grep -rlE  'monkeypatch\.setattr\(' tests | wc -l",
    "private_import_lines": (
        r"grep -rhE '^\s*from custom_components\.voip_stack[a-z_.]* import .*\b_[a-z]' tests | wc -l"
    ),
    "private_attribute_occurrences": (
        r"grep -rhoE '\b(session|runtime|registry|bridge|manager|room|job|leg|client)\._[a-z_]+' tests | wc -l"
    ),
    "fakes_context_only": r"grep -rhoE '(MagicMock|AsyncMock|SimpleNamespace)\(' tests | wc -l",
    "private_import_alias_lines": (
        r"grep -rhE '^\s*from custom_components\.voip_stack[a-z_.]* import .*\b_[a-z]' tests | grep -c ' as _'"
    ),
    "integration_services_alias_lines": (
        r"grep -rhE '^\s*from custom_components\.voip_stack[a-z_.]* import .*\b_[a-z]' tests | grep -c ' as _integration_services'"
    ),
}
PRODUCT_LITERAL = re.compile(r"custom_components\.voip_stack(?:\.[A-Za-z_]\w*)+")


def git(repository: Path, *arguments: str) -> bytes:
    """Read immutable objects without resolving through the working tree."""
    return subprocess.check_output(["git", "-C", str(repository), *arguments])


def measure(root: Path) -> dict[str, int]:
    """Execute the exact original GNU grep pipelines, including all suffixes."""
    result = {}
    for name, command in QUERIES.items():
        process = subprocess.run(
            ["bash", "-o", "pipefail", "-c", command],
            cwd=root,
            text=True,
            capture_output=True,
            check=False,
        )
        if process.returncode not in {0, 1} or process.stderr:
            raise RuntimeError(f"D13 query failed: {name}: {process.stderr}")
        result[name] = int(process.stdout.strip())
    return result


def module_name(path: str) -> str:
    """Normalize a Python file to its import identity."""
    parts = list(Path(path).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def layer(path: str, policy: dict) -> str:
    """Use the unchanged architecture responsibility assignments for the split."""
    relative = path.removeprefix("custom_components/voip_stack/")
    matches = [owner for key, owner in policy["modules"].items()
               if relative in {key, owner.get("target")}]
    if len(matches) > 1:
        raise ValueError(f"Competing responsibility assignments: {path}")
    if matches:
        return matches[0]["layer"]
    for prefix, owner in sorted(policy.get("packages", {}).items(),
                                key=lambda item: -len(item[0])):
        if relative.startswith(prefix.rstrip("/") + "/"):
            return owner["layer"]
    return "unassigned"


def classify(root: Path, product_paths: list[str], policy: dict) -> dict:
    """Follow explicit imports and test helpers; retain unknown classifications."""
    product = {module_name(path): layer(path, policy) for path in product_paths
               if path.endswith(".py")}
    paths = sorted(path for path in (root / "tests").rglob("*") if path.is_file())
    modules = {module_name(str(path.relative_to(root))): path for path in paths
               if path.suffix == ".py"}
    references, syntax_errors = {}, []
    for name, path in modules.items():
        text = path.read_text()
        refs = set(PRODUCT_LITERAL.findall(text))
        try:
            tree = ast.parse(text)
        except SyntaxError as error:
            syntax_errors.append({"file": str(path.relative_to(root)), "error": str(error)})
            tree = ast.Module(body=[], type_ignores=[])
        package = name.split(".") if path.name == "__init__.py" else name.split(".")[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                refs.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                prefix = package[:len(package) - node.level + 1] if node.level else []
                target = ".".join((*prefix, *(node.module or "").split("."))).strip(".")
                members = {f"{target}.{alias.name}" for alias in node.names}
                refs.update(members)
                # A member module is the tested collaborator. Importing it
                # through a package does not make the package initializer a
                # second target; ordinary function/class imports retain it.
                if any(member not in product and member not in modules for member in members):
                    refs.add(target)
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id == "load_voip_stack_module" and node.args
                  and isinstance(node.args[0], ast.Constant)
                  and isinstance(node.args[0].value, str)):
                refs.add(f"{PACKAGE}.{node.args[0].value}")
        references[name] = refs
    owners, helpers = {}, {}
    for name, refs in references.items():
        owners[name], helpers[name] = set(), set()
        for ref in refs:
            target = ref
            while target:
                if target in product:
                    owners[name].add(product[target])
                    break
                if target in modules:
                    helpers[name].add(target)
                    break
                target = target.rpartition(".")[0]
    while True:
        following = {name: layers | set().union(*(owners[helper] for helper in helpers[name]))
                     for name, layers in owners.items()}
        if following == owners:
            break
        owners = following
    files = {}
    for path in paths:
        relative = str(path.relative_to(root))
        layers = owners.get(module_name(relative), set()) if path.suffix == ".py" else set()
        if layers & {"pbx", "apps"}:
            scope = "pbx_apps_mixed" if layers & {"ha", "drivers", "unassigned"} else "pbx_apps_only"
        else:
            scope = "other"
        files[relative] = {"scope": scope, "referenced_layers": sorted(layers)}
    return {"files": files, "syntax_errors": syntax_errors}


def run(repository: Path, revision: str, policy_path: Path) -> dict:
    """Measure a clean tree so caches and local scratch files cannot alter counts."""
    tree = git(repository, "rev-parse", "--verify", f"{revision}^{{tree}}").decode().strip()
    policy_bytes = policy_path.read_bytes()
    product_paths = git(repository, "ls-tree", "-r", "--name-only", tree,
                        "custom_components/voip_stack").decode().splitlines()
    archive = git(repository, "archive", tree, "tests")
    with tempfile.TemporaryDirectory(prefix="voip-d13-") as temporary:
        root = Path(temporary)
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            source.extractall(root, filter="data")
        totals = measure(root)
        classification = classify(root, product_paths, json.loads(policy_bytes))
        hashes = {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                  for name in classification["files"]}
        splits = {}
        for scope in ("pbx_apps_only", "pbx_apps_mixed", "other"):
            subset = root / scope
            (subset / "tests").mkdir(parents=True)
            for name, row in classification["files"].items():
                if row["scope"] == scope:
                    target = subset / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.hardlink_to(root / name)
            splits[scope] = measure(subset)
        for name, value in totals.items():
            if sum(group[name] for group in splits.values()) != value:
                raise RuntimeError(f"The split does not reconstruct the original total: {name}")
    return {
        "revision": revision,
        "tree": tree,
        "queries": QUERIES,
        "counts": totals,
        "split": splits,
        "split_file_counts": dict(Counter(row["scope"] for row in classification["files"].values())),
        "split_definition": (
            "PBX/apps tests reference at least one product module assigned to pbx/apps by the "
            "unchanged architecture ownership policy, directly or through test helpers. Mixed "
            "also references HA, drivers or an unassigned module. Python AST imports, explicit "
            "product module literals and load_voip_stack_module names are included; unresolved "
            "and non-Python tests remain other. Resolved member modules do not add the package "
            "initializer as another target. This is a conservative static split, not a "
            "claim of behavior coverage or a judgment that a boundary patch is illegitimate."
        ),
        "ownership_policy_sha256": hashlib.sha256(policy_bytes).hexdigest(),
        "classification": classification,
        "test_file_sha256": hashes,
        "limitations": [
            "Private import query includes public imports aliased to private local names; raw totals remain unchanged.",
            "Private attribute query only sees the nine receiver names specified by the reviewer.",
            "All text queries include every file under tests, including .mjs. No outcome threshold is inferred.",
            "Fakes are context only. Classification does not filter the original totals.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=ROOT)
    parser.add_argument("--git-ref", required=True)
    parser.add_argument("--policy", type=Path, default=ROOT / "docs/refactor/architecture-policy.json")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError("Choose a new output; prior metric receipts are immutable")
    result = run(args.repository.resolve(), args.git_ref, args.policy.resolve())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps({key: result[key] for key in ("revision", "tree", "counts", "split")}))


if __name__ == "__main__":
    main()
