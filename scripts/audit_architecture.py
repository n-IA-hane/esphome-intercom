#!/usr/bin/env python3
"""Whole-product dependency and ownership audit, without importing the product.

This query is versioned independently from historical Claude measurements. It
keeps literal module references and package/member normalization as distinct
graphs, including imports inside functions and separately identifying imports
under TYPE_CHECKING. A policy assigns existing files explicitly; new files
inherit only a declared target package boundary, never a filename heuristic.
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
from typing import Any


QUERY_VERSION = "voip-architecture-1"
PACKAGE = "custom_components.voip_stack"
PRODUCT = Path("custom_components/voip_stack")
# Physical source lines, including definitions, for comparison across checkpoints.
# The AST ownership findings below determine which hits are operational policy.
CHECKPOINT_SPELLINGS = {
    "dialog_absence_or_presence": (".dialog is None", ".dialog is not None"),
    "browser_participant": ("browser_participant(",),
    "transport_equality": (".transport ==",),
    "sip_invite_result": ("SipInviteResult(",),
    "metadata_get": ("metadata.get(",),
}


@dataclass(frozen=True)
class Import:
    source: str
    target: str
    lineno: int
    symbol: str
    local: bool
    type_checking: bool
    dynamic: bool = False
    member: bool = False


@dataclass(frozen=True)
class Finding:
    rule: str
    severity: str
    file: str
    lineno: int
    symbol: str
    detail: str
    type_checking: bool = False


@dataclass
class Module:
    name: str
    path: str
    text: str
    tree: ast.Module
    package: str
    owner: dict[str, Any]
    policy_key: str
    imports: list[Import] = field(default_factory=list)
    exports: dict[str, str] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    indicators: Counter = field(default_factory=Counter)


def module_name(path: Path) -> str:
    parts = list(path.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join((PACKAGE, *parts))


def run_git(repo: Path, *args: str, binary=False):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=not binary)


def strongly_connected(nodes, edges):
    """Deterministic Tarjan SCCs, with all files in the denominator."""
    graph = {node: set() for node in nodes}
    for source, target in edges:
        if source in graph and target in graph:
            graph[source].add(target)
    next_index = 0
    indices, low, stack, on_stack, result = {}, {}, [], set(), []

    def visit(node):
        nonlocal next_index
        indices[node] = low[node] = next_index
        next_index += 1
        stack.append(node)
        on_stack.add(node)
        for target in sorted(graph[node]):
            if target not in indices:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], indices[target])
        if low[node] == indices[node]:
            component = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            result.append(sorted(component))
    for node in sorted(graph):
        if node not in indices:
            visit(node)
    return sorted(result, key=lambda group: (-len(group), group))


def ownership(path: str, policy):
    matches = [(key, value) for key, value in policy["modules"].items()
               if path in {key, value.get("target")}]
    if len(matches) > 1:
        raise ValueError(f"Competing ownership records for {path}")
    if matches:
        return matches[0]
    for prefix, owner in sorted(policy.get("packages", {}).items(),
                                key=lambda item: -len(item[0])):
        if path.startswith(prefix.rstrip("/") + "/"):
            return path, {**owner, "target": path, "new_file": True}
    return path, {"layer": "unassigned", "component": "unassigned", "target": path}


class Walker(ast.NodeVisitor):
    """Import and simple alias dataflow, deliberately conservative at unknowns."""

    def __init__(self, module: Module, modules: dict[str, Module], policy):
        self.module, self.modules, self.policy = module, modules, policy
        self.aliases: list[dict[str, str]] = [{}]
        self.constants: list[dict[str, str]] = [{}]
        self.metadata_aliases: list[set[str]] = [set()]
        self.call_aliases: list[set[str]] = [set()]
        self.functions: list[str] = []
        self.scope: list[str] = []
        self.type_depth = 0
        self.parents = []

    @property
    def symbol(self):
        return ".".join(self.scope) or "<module>"

    def finding(self, node, rule, detail, severity="error"):
        self.module.findings.append(Finding(rule, severity, self.module.path,
            node.lineno, self.symbol, detail, bool(self.type_depth)))

    def allowed(self, role):
        scopes = self.policy.get("owners", {}).get(role, {})
        return self.symbol in scopes.get(self.module.policy_key, ())

    def resolve(self, node):
        if isinstance(node, ast.Name):
            for aliases in reversed(self.aliases):
                if node.id in aliases:
                    return aliases[node.id]
            return node.id
        if isinstance(node, ast.Attribute):
            return f"{self.resolve(node.value)}.{node.attr}"
        if isinstance(node, ast.Call) and self.resolve(node.func) == "getattr" and len(node.args) >= 2:
            attr = self.literal(node.args[1])
            return f"{self.resolve(node.args[0])}.{attr}" if attr is not None else ""
        return ""

    def literal(self, node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            for values in reversed(self.constants):
                if node.id in values:
                    return values[node.id]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self.literal(node.left), self.literal(node.right)
            return left + right if left is not None and right is not None else None
        if isinstance(node, ast.JoinedStr):
            values = [self.literal(item) for item in node.values]
            return "".join(values) if all(value is not None for value in values) else None
        return None

    def canonical(self, value):
        visited = set()
        while value and value not in visited:
            visited.add(value)
            replacement = None
            # Re-exported/aliased symbols retain the implementation owner.
            for name in sorted(self.modules, key=len, reverse=True):
                if value.startswith(name + "."):
                    suffix = value[len(name) + 1:]
                    head, dot, rest = suffix.partition(".")
                    exported = self.modules[name].exports.get(head)
                    if exported and exported != f"{name}.{head}":
                        replacement = exported + (dot + rest if dot else "")
                    break
            if replacement is None:
                break
            value = replacement
        return value

    def target_module(self, value):
        for name in sorted(self.modules, key=len, reverse=True):
            if value == name or value.startswith(name + "."):
                return name
        return value

    def relative(self, name, level=0):
        if not level:
            return name
        parts = self.module.package.split(".")
        if level > len(parts):
            return f"<invalid-relative:{level}:{name}>"
        return ".".join((*parts[:len(parts) - level + 1], *name.split("."))) .rstrip(".")

    def add_import(self, target, node, *, dynamic=False, member=False):
        self.module.imports.append(Import(self.module.name, target, node.lineno,
            self.symbol, bool(self.functions), bool(self.type_depth), dynamic, member))

    def bind(self, name, value):
        self.aliases[-1][name] = value
        if not self.scope:
            self.module.exports[name] = value

    def visit_Import(self, node):
        self.module.indicators["import_statements"] += 1
        self.module.indicators["function_import_statements"] += bool(self.functions)
        for item in node.names:
            self.add_import(item.name, node)
            self.bind(item.asname or item.name.split(".")[0], item.name if item.asname else item.name.split(".")[0])

    def visit_ImportFrom(self, node):
        self.module.indicators["import_statements"] += 1
        self.module.indicators["function_import_statements"] += bool(self.functions)
        base = self.relative(node.module or "", node.level)
        # A literal ImportFrom without a module has no literal module edge.
        # The normalized graph below includes its explicit package member.
        if node.module:
            self.add_import(base, node)
        for item in node.names:
            if item.name == "*":
                self.finding(node, "wildcard_import", f"Exports cannot be statically owned: {base}", "review")
                continue
            qualified = f"{base}.{item.name}"
            self.bind(item.asname or item.name, qualified)
            self.add_import(qualified, node, member=True)

    def is_call(self, node):
        if isinstance(node, ast.Name):
            return any(node.id in names for names in self.call_aliases)
        if isinstance(node, ast.Attribute):
            return node.attr in {"session", "call_session"} or self.is_call(node.value)
        if isinstance(node, ast.Call):
            name = self.canonical(self.resolve(node.func)).rsplit(".", 1)[-1]
            return name in self.policy["session_factories"]
        return False

    def is_metadata(self, node):
        if isinstance(node, ast.Name):
            return any(node.id in names for names in self.metadata_aliases)
        return isinstance(node, ast.Attribute) and node.attr == "metadata"

    def note_binding(self, target, value):
        if not isinstance(target, ast.Name):
            return
        resolved = self.resolve(value)
        if resolved:
            self.bind(target.id, resolved)
        constant = self.literal(value)
        if constant is not None:
            self.constants[-1][target.id] = constant
        if self.is_metadata(value):
            self.metadata_aliases[-1].add(target.id)
        if self.is_call(value):
            self.call_aliases[-1].add(target.id)

    def visit_Assign(self, node):
        self.visit(node.value)
        for target in node.targets:
            self.note_binding(target, node.value)
            self.visit(target)

    def visit_AnnAssign(self, node):
        annotation = self.canonical(self.resolve(node.annotation))
        if annotation.endswith((".EndpointCallSession", ".CallSession", ".CallLeg")) and isinstance(node.target, ast.Name):
            self.call_aliases[-1].add(node.target.id)
        if node.value is not None:
            self.visit(node.value)
            self.note_binding(node.target, node.value)
        self.visit(node.target)

    def visit_If(self, node):
        self.visit(node.test)
        checking = any(self.resolve(value) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}
                       for value in ast.walk(node.test) if isinstance(value, (ast.Name, ast.Attribute)))
        if checking:
            self.type_depth += 1
        for value in node.body:
            self.visit(value)
        if checking:
            self.type_depth -= 1
        for value in node.orelse:
            self.visit(value)

    def function(self, node):
        for decorator in node.decorator_list:
            self.visit(decorator)
        for value in (*node.args.defaults, *filter(None, node.args.kw_defaults)):
            self.visit(value)
        self.scope.append(node.name)
        self.functions.append(node.name)
        self.aliases.append({})
        self.constants.append({})
        self.metadata_aliases.append(set())
        self.call_aliases.append(set())
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if argument.annotation is not None:
                resolved = self.canonical(self.resolve(argument.annotation))
                if resolved.endswith((".EndpointCallSession", ".CallSession", ".CallLeg")):
                    self.call_aliases[-1].add(argument.arg)
                self.aliases[-1][argument.arg] = resolved or argument.arg
        for child in node.body:
            self.visit(child)
        self.call_aliases.pop()
        self.metadata_aliases.pop()
        self.constants.pop()
        self.aliases.pop()
        self.functions.pop()
        self.scope.pop()

    visit_FunctionDef = function
    visit_AsyncFunctionDef = function

    def visit_ClassDef(self, node):
        for value in (*node.bases, *node.decorator_list):
            self.visit(value)
        self.scope.append(node.name)
        self.aliases.append({})
        self.constants.append({})
        self.metadata_aliases.append(set())
        self.call_aliases.append(set())
        for child in node.body:
            self.visit(child)
        self.call_aliases.pop()
        self.metadata_aliases.pop()
        self.constants.pop()
        self.aliases.pop()
        self.scope.pop()

    def metadata_access(self, node, receiver, key, *, write=False):
        if not self.is_metadata(receiver):
            return
        if key in self.policy["authoritative_metadata_keys"]:
            if self.allowed("metadata_projection") and not write:
                return
            base = receiver.value if isinstance(receiver, ast.Attribute) else receiver
            certainty = "error" if write or self.is_call(base) else "review"
            self.finding(node, "metadata_authority", f"{'Write' if write else 'Read'} of call fact {key!r} through metadata", certainty)

    def visit_Subscript(self, node):
        self.metadata_access(node, node.value, self.literal(node.slice),
                             write=isinstance(node.ctx, (ast.Store, ast.Del)))
        self.generic_visit(node)

    def transport_access(self, node, attr):
        if (self.module.owner["layer"] in {"pbx", "apps"}
                and attr in self.policy["transport_attributes"] and not self.allowed("transport_boundary")):
            self.finding(node, "transport_in_policy", f"Transport access .{attr} requires a declared driver/backend boundary")

    def visit_Attribute(self, node):
        self.transport_access(node, node.attr)
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            if node.attr in self.policy["authoritative_attributes"] and self.is_call(node.value) and not self.allowed("call_mutation"):
                self.finding(node, "call_mutation", f"Direct mutation of {node.attr!r} outside its owner")
        self.generic_visit(node)

    def visit_Compare(self, node):
        if self.module.owner["layer"] in {"pbx", "apps"}:
            values = (node.left, *node.comparators)
            state = any(isinstance(value, ast.Attribute) and value.attr == "state"
                        for item in values for value in ast.walk(item))
            literal = any(isinstance(value, ast.Constant) and isinstance(value.value, str)
                          for item in values for value in ast.walk(item))
            if state and literal and not self.allowed("observation_boundary"):
                self.finding(node, "string_call_state", "Operational state comparison uses a free string")
        self.generic_visit(node)

    def visit_Call(self, node):
        resolved = self.canonical(self.resolve(node.func))
        leaf = resolved.rsplit(".", 1)[-1]
        if resolved in {"importlib.import_module", "__import__", "builtins.__import__"}:
            name = self.literal(node.args[0]) if node.args else None
            if name is None:
                self.finding(node, "dynamic_import_unknown", "Dynamic import target is not statically bounded", "review")
            else:
                level = len(name) - len(name.lstrip("."))
                self.add_import(self.relative(name.lstrip("."), level), node, dynamic=True)
        if resolved in {"getattr", "setattr", "builtins.getattr", "builtins.setattr"} and len(node.args) > 1:
            attr = self.literal(node.args[1])
            self.transport_access(node, attr)
            if leaf == "setattr" and attr in self.policy["authoritative_attributes"] and not self.allowed("call_mutation"):
                self.finding(node, "call_mutation", f"Reflective mutation of authoritative field {attr!r}")
        if leaf == "SipInviteResult" and self.module.owner["layer"] in {"pbx", "apps"} and not self.allowed("wire_result"):
            self.finding(node, "wire_result_in_policy", f"Application/core constructs protocol result {resolved}")
        if leaf in self.policy["offer_owner_methods"] and not self.allowed("offer_lifecycle"):
            self.finding(node, "offer_lifecycle", f"Pending offer mutation {leaf} outside the Dial/protocol owner")
        if resolved == "asyncio.create_task" and not self.allowed("task_supervisor"):
            self.finding(node, "unsupervised_task", "Task creation bypasses a declared runtime/driver supervisor")
        if leaf in {"create_future", "wait_for", "wait", "timeout", "Future"}:
            self.module.indicators["future_or_timeout_calls"] += 1
        if isinstance(node.func, ast.Attribute):
            receiver, method = node.func.value, node.func.attr
            if method in {"get", "pop", "setdefault", "__getitem__", "__setitem__"} and node.args:
                self.metadata_access(node, receiver, self.literal(node.args[0]),
                    write=method in {"pop", "setdefault", "__setitem__"})
            if method in {"update_metadata", "ensure_session", "upsert", "transition"}:
                forbidden = (set(self.policy["authoritative_metadata_keys"]) if method in {"update_metadata", "ensure_session"}
                             else {"terminal_reason", "termination_intent", "outcome", "expected_owner"})
                for keyword in node.keywords:
                    if keyword.arg in forbidden:
                        self.finding(node, "generic_fact_write", f"{method} writes protected {keyword.arg!r}")
            if method == "update" and self.is_metadata(receiver):
                for keyword in node.keywords:
                    self.metadata_access(node, receiver, keyword.arg, write=True)
        self.generic_visit(node)


def dependency_findings(modules, imports, policy):
    findings = []
    allowed = policy["allowed_layers"]
    for edge in imports:
        source = modules[edge.source]
        if edge.member:
            canonical = Walker(source, modules, policy).canonical(edge.target)
            target_name = Walker(source, modules, policy).target_module(canonical)
        else:
            target_name = edge.target
        target = modules.get(target_name)
        layer = source.owner["layer"]
        detail = None
        if target is not None:
            target_layer = target.owner["layer"]
            if target_layer not in allowed.get(layer, ()):
                detail = f"{layer} -> {target_layer}: {target_name}"
            elif layer == "drivers" and target_layer == "drivers" and source.owner["component"] != target.owner["component"]:
                detail = f"Drivers import another transport implementation: {source.owner['component']} -> {target.owner['component']}"
            elif layer == "apps" and target_layer == "apps" and source.owner["component"] != target.owner["component"]:
                detail = f"Application imports another implementation: {source.owner['component']} -> {target.owner['component']}"
        elif target_name.startswith("homeassistant") and layer != "ha":
            detail = f"{layer} imports Home Assistant: {target_name}"
        if detail:
            findings.append(Finding("dependency", "error", source.path, edge.lineno,
                edge.symbol, detail, edge.type_checking))
    return findings


def graph_report(modules, imports, *, normalized, omit_local=False, omit_type=False):
    edges = set()
    for edge in imports:
        if (omit_local and edge.local) or (omit_type and edge.type_checking):
            continue
        if edge.member and not normalized:
            continue
        target = edge.target
        if normalized:
            walker = Walker(modules[edge.source], modules, {"modules": {}})
            target = walker.target_module(walker.canonical(target))
        if target in modules:
            edges.add((edge.source, target))
    components = strongly_connected(modules, edges)
    component_edges = {(modules[left].owner["component"], modules[right].owner["component"])
                       for left, right in edges
                       if modules[left].owner["component"] != modules[right].owner["component"]}
    owner_components = {module.owner["component"] for module in modules.values()}
    boundary_cycles = [group for group in strongly_connected(owner_components, component_edges) if len(group) > 1]
    return {"files": len(modules), "unique_edges": len(edges),
            "largest_scc": len(components[0]) if components else 0,
            "nontrivial_sccs": [group for group in components if len(group) > 1],
            "component_cycles": boundary_cycles,
            "edges": [list(edge) for edge in sorted(edges)]}


def scan(root: Path, policy: dict, provenance=None):
    product = root / PRODUCT
    modules = {}
    syntax = []
    digest = hashlib.sha256()
    flat = []
    checkpoint_lines = {name: {"all": 0, "outside_drivers": 0} for name in CHECKPOINT_SPELLINGS}
    for path in sorted(product.rglob("*.py")):
        relative = path.relative_to(product).as_posix()
        data = path.read_bytes()
        if path.parent == product:
            flat.append(relative)
        lines = data.decode().splitlines()
        for name, spellings in CHECKPOINT_SPELLINGS.items():
            hits = sum(any(spelling in line for spelling in spellings) for line in lines)
            checkpoint_lines[name]["all"] += hits
            if not relative.startswith("drivers/"):
                checkpoint_lines[name]["outside_drivers"] += hits
        digest.update(relative.encode() + b"\0" + hashlib.sha256(data).digest())
        try:
            tree = ast.parse(data, filename=str(path))
        except SyntaxError as error:
            syntax.append(Finding("syntax", "error", relative, error.lineno or 0,
                                  "<module>", str(error)))
            continue
        key, owner = ownership(relative, policy)
        name = module_name(Path(relative))
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        modules[name] = Module(name, relative, data.decode(), tree, package, owner, key)
    # First pass constructs symbol exports; the second resolves cross-module
    # aliases against those fixed module dictionaries without importing code.
    for module in modules.values():
        Walker(module, modules, policy).visit(module.tree)
    for module in modules.values():
        module.imports.clear()
        module.findings.clear()
        module.indicators.clear()
        Walker(module, modules, policy).visit(module.tree)
    imports = [edge for module in modules.values() for edge in module.imports]
    findings = syntax + [finding for module in modules.values() for finding in module.findings]
    flat_residuals = sorted(set(flat) - set(policy["ha_flat_entry_points"]))
    findings.extend(Finding("flat_non_entry_point", "error", path, 1, "<module>",
                            "The flat package is reserved for Home Assistant entry points")
                    for path in flat_residuals)
    findings.extend(dependency_findings(modules, imports, policy))
    policy_sources = defaultdict(list)
    for module in modules.values():
        policy_sources[module.policy_key].append(module.path)
        if module.owner["layer"] == "unassigned":
            findings.append(Finding("unassigned_module", "error", module.path, 1, "<module>",
                "Assign this file's actual responsibility; a filename prefix is not an owner"))
    for key, sources in policy_sources.items():
        if len(sources) > 1:
            findings.append(Finding("duplicate_migration", "error", sources[0], 1, "<module>",
                f"Both old and target module remain for {key}: {sources}"))
    graphs = {}
    for name, normalized, local, typing in (
        ("literal_all", False, False, False),
        ("literal_no_local", False, True, False),
        ("literal_eager", False, True, True),
        ("normalized_all", True, False, False),
        ("normalized_no_type_checking", True, False, True),
    ):
        graphs[name] = graph_report(modules, imports, normalized=normalized,
                                    omit_local=local, omit_type=typing)
    for cycle in graphs["normalized_all"]["component_cycles"]:
        findings.append(Finding("component_cycle", "error", "<product>", 0, "<graph>",
                                " -> ".join(cycle)))
    findings = sorted(set(findings), key=lambda item: (item.file, item.lineno, item.rule, item.detail))
    counts = Counter(item.rule for item in findings)
    indicators = sum((module.indicators for module in modules.values()), Counter())
    imports_summary = Counter()
    for edge in imports:
        if edge.member:
            continue
        imports_summary["local" if edge.local else "module_scope"] += 1
        imports_summary["type_checking" if edge.type_checking else "runtime"] += 1
        imports_summary["dynamic" if edge.dynamic else "static"] += 1
    return {"query_version": QUERY_VERSION,
        "checkpoint": {"flat_python_files": len(flat), "flat_paths": flat,
                       "flat_non_entry_points": flat_residuals,
                       "matching_source_lines": checkpoint_lines},
        "source": {**(provenance or {"kind": "filesystem"}), "product_digest_sha256": digest.hexdigest()},
        "policy_digest_sha256": hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest(),
        "definitions": {
            "literal": "Import/ImportFrom module references; from-package member edges excluded; no implicit Python parent loading",
            "normalized": "Literal references plus explicit package members and statically resolved re-exports; no implicit parent loading",
            "local": "Import statement or dynamic import inside a function/async function, including methods",
            "type_checking": "Imports in the positive branch of TYPE_CHECKING or an imported alias; reported separately",
            "historical": "This versioned query has its own definitions; previously reported graph counts remain separate evidence",
            "limits": "Static alias/value flow is conservative, not proof of dynamic reachability or semantic lifecycle unification; unresolved cases remain review findings",
        },
        "summary": {"python_files": len(modules) + len(syntax), "parsed_files": len(modules),
                    "product_lines": sum(len(module.text.splitlines()) for module in modules.values()),
                    "errors": sum(item.severity == "error" for item in findings),
                    "review": sum(item.severity == "review" for item in findings),
                    "findings_by_rule": dict(sorted(counts.items())),
                    "imports": dict(imports_summary), "indicators": dict(indicators)},
        "graphs": graphs, "findings": [asdict(item) for item in findings],
        "imports": [asdict(edge) for edge in imports],
        "inventory": [{"file": module.path, "module": module.name,
                       "doc": (ast.get_docstring(module.tree) or "").split("\n", 1)[0],
                       "owner": module.owner, "policy_key": module.policy_key,
                       "lines": len(module.text.splitlines()),
                       "sha256": hashlib.sha256(module.text.encode()).hexdigest()}
                      for module in sorted(modules.values(), key=lambda item: item.path)]}


def markdown(report):
    source, summary = report["source"], report["summary"]
    lines = ["# Architecture audit", "", f"Query: `{report['query_version']}`.", "",
             f"Source: `{source.get('commit', source['kind'])}`; tree: `{source.get('tree', 'uncommitted')}`.",
             f"Product content digest: `{source['product_digest_sha256']}`.", "",
             "Static evidence only. No functional tests or interoperability qualification are claimed.", "",
             f"Files: **{summary['python_files']}**. Errors: **{summary['errors']}**; unresolved reviews: **{summary['review']}**.", "",
             "## Graph definitions", ""]
    lines.extend(f"- **{key}:** {value}" for key, value in report["definitions"].items())
    lines += ["", "| Graph | Files | Edges | Largest SCC | Component cycles |", "| --- | ---: | ---: | ---: | ---: |"]
    lines.extend(f"| {name} | {graph['files']} | {graph['unique_edges']} | {graph['largest_scc']} | {len(graph['component_cycles'])} |"
                 for name, graph in report["graphs"].items())
    lines += ["", "## Findings", "", "| Rule | Count |", "| --- | ---: |"]
    lines.extend(f"| {name} | {count} |" for name, count in summary["findings_by_rule"].items())
    lines += ["", "The JSON contains each source location, scope, import provenance, edge, ownership record and content hash.",
              "Unresolved review findings are not exemptions. Boundary policy does not certify that an algorithm is shared: caller/owner review and behavioral evidence remain separate gates.", ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--revision", help="Extract and scan this exact git commit in a temporary directory")
    parser.add_argument("--json", type=Path)
    parser.add_argument("--markdown", type=Path)
    parser.add_argument("--report-only", action="store_true", help="Report known red baseline without treating it as passing")
    args = parser.parse_args(argv)
    args.root = args.root.resolve()
    policy_path = args.policy or args.root / "docs/refactor/architecture-policy.json"
    policy = json.loads(policy_path.read_text())
    if args.revision:
        commit = run_git(args.root, "rev-parse", f"{args.revision}^{{commit}}").strip()
        tree = run_git(args.root, "rev-parse", f"{commit}^{{tree}}").strip()
        archive = run_git(args.root, "archive", commit, str(PRODUCT), binary=True)
        with tempfile.TemporaryDirectory(prefix="voip-architecture-") as temporary:
            with tarfile.open(fileobj=io.BytesIO(archive)) as source:
                source.extractall(temporary, filter="data")
            for file in Path(temporary).rglob("*.py"):
                file.chmod(0o444)
            report = scan(Path(temporary), policy,
                          {"kind": "git_archive", "commit": commit, "tree": tree})
    else:
        parent = run_git(args.root, "rev-parse", "HEAD").strip()
        dirty = bool(run_git(args.root, "status", "--porcelain", "--", str(PRODUCT)))
        provenance = {"kind": "working_tree", "parent_commit": parent, "dirty": dirty}
        if not dirty:
            provenance.update(commit=parent, tree=run_git(args.root, "rev-parse", "HEAD^{tree}").strip())
        report = scan(args.root, policy, provenance)
    for path, content in ((args.json, json.dumps(report, indent=2, sort_keys=True) + "\n"),
                          (args.markdown, markdown(report))):
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    summary = report["summary"]
    failed = bool(summary["errors"] or policy.get("fail_on_review", True) and summary["review"])
    print(json.dumps({"gate": "red" if failed else "green", "query": QUERY_VERSION,
                      "flat_python_files": report["checkpoint"]["flat_python_files"],
                      "flat_non_entry_points": len(report["checkpoint"]["flat_non_entry_points"]),
                      "matching_source_lines": report["checkpoint"]["matching_source_lines"],
                      "source": report["source"], "summary": summary}, indent=2))
    return 0 if args.report_only or not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
