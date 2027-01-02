"""User-facing documentation contracts."""

from __future__ import annotations

import json
import ast
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

import voluptuous as vol
import yaml

from tests.support.service_schemas import load_service_schemas, schema_fields


ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
AUTOMATION_COOKBOOK = DOCS / "AUTOMATION_DIALPLAN.md"
AUTOMATION_ROUTING = ROOT / "custom_components" / "voip_stack" / "ha/automation/automation_routing.py"
DTMF_EVENTS = ROOT / "custom_components" / "voip_stack" / "ha/presentation/dtmf_events.py"
CALL_EVENTS = ROOT / "custom_components" / "voip_stack" / "ha/presentation/call_events.py"
MARKDOWN_FILES = (
    ROOT / "README.md",
    *sorted(path for path in DOCS.rglob("*.md") if "private" not in path.parts),
    *sorted((ROOT / "packages").rglob("*.md")),
    *sorted(path for path in (ROOT / "yamls").rglob("*.md")
            if not any(part.startswith(".") for part in path.relative_to(ROOT).parts)),
)
STYLE_MARKDOWN_FILES = (
    ROOT / "README.md",
    *sorted(DOCS.rglob("*.md")),
    *sorted(
        path
        for base in (ROOT / "esphome" / "components", ROOT / "yamls")
        for path in base.rglob("*.md")
        if not any(part.startswith(".") for part in path.relative_to(ROOT).parts)
    ),
)
CURRENT_SERVICE_DOCS = (
    ROOT / "README.md",
    *(
        path for path in sorted(DOCS.glob("*.md"))
        if not path.name.startswith("WHATS_NEW_")
        and path.name != "BREAKING_CHANGES.md"
    ),
)

MARKDOWN_LINK = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
HTML_IMAGE = re.compile(r"<img\b[^>]*\bsrc=[\"']([^\"']+)", re.IGNORECASE)
HTML_SOURCE_SET = re.compile(r"<source\b[^>]*\bsrcset=[\"']([^\"']+)", re.IGNORECASE)
YAML_FENCE = re.compile(r"```ya?ml\s*\n(.*?)```", re.DOTALL)
MARKDOWN_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*$", re.MULTILINE)
YAML_EXAMPLES = tuple(sorted((ROOT / "examples").glob("*.yaml")))


def _load_yaml_example(text):
    """Read documented !secret references without opening any secret files."""
    class ExampleLoader(yaml.SafeLoader):
        pass

    ExampleLoader.add_constructor(
        "!secret", lambda loader, node: "!secret " + loader.construct_scalar(node)
    )
    return yaml.load(text, Loader=ExampleLoader)


def _service_fields() -> dict[str, set[str]]:
    services = yaml.safe_load(
        (ROOT / "custom_components/voip_stack/services.yaml").read_text()
    )
    result: dict[str, set[str]] = {}
    def field_names(fields):
        names = set()
        for key, value in fields.items():
            if "fields" in value:
                names.update(field_names(value["fields"]))
            else:
                names.add(key)
        return names

    for name, service in services.items():
        result[name] = field_names(service.get("fields") or {})
    return result


def _walk_service_calls(value):
    if isinstance(value, dict):
        action = value.get("action") or value.get("service")
        if isinstance(action, str) and action.startswith("voip_stack."):
            yield action.removeprefix("voip_stack."), set(
                (value.get("data") or {}).keys()
            )
        for child in value.values():
            yield from _walk_service_calls(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_service_calls(child)


def _walk_service_payloads(value):
    if isinstance(value, dict):
        action = value.get("action") or value.get("service")
        if isinstance(action, str) and action.startswith("voip_stack."):
            yield action.removeprefix("voip_stack."), dict(value.get("data") or {})
        for child in value.values():
            yield from _walk_service_payloads(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_service_payloads(child)


def _walk_event_received_triggers(value):
    if isinstance(value, dict):
        if value.get("trigger") == "event.received":
            yield value
        for child in value.values():
            yield from _walk_event_received_triggers(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_event_received_triggers(child)


def _literal_assignment(path: Path, name: str):
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {path.relative_to(ROOT)}")


def _mapping_keys_in_function(path: Path, function_name: str, mapping_name: str) -> set[str]:
    tree = ast.parse(path.read_text())
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == function_name
    )
    keys: set[str] = set()
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == mapping_name
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            keys.add(node.slice.value)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == mapping_name
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            keys.add(node.args[0].value)
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == mapping_name for target in node.targets)
            and isinstance(node.value, ast.Dict)
        ):
            keys.update(
                key.value
                for key in node.value.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            )
    return keys


def _markdown_anchors(document: Path) -> set[str]:
    """Return the GitHub-style anchors used by project documentation links."""

    anchors: set[str] = set()
    for heading in MARKDOWN_HEADING.findall(document.read_text()):
        value = re.sub(r"<[^>]+>", "", heading).lower().strip()
        value = re.sub(r"[^\w\- ]", "", value)
        anchors.add(re.sub(r"\s+", "-", value))
    return anchors


def test_local_markdown_links_resolve() -> None:
    broken: list[str] = []
    anchors = {document.resolve(): _markdown_anchors(document) for document in MARKDOWN_FILES}
    for document in MARKDOWN_FILES:
        for raw_target in MARKDOWN_LINK.findall(document.read_text()):
            target = raw_target.strip().split()[0].strip("<>")
            if not target or target.startswith(("#", "http://", "https://", "mailto:")):
                continue
            relative, _, fragment = target.partition("#")
            resolved = (document.parent / relative).resolve()
            if relative and not resolved.exists():
                broken.append(f"{document.relative_to(ROOT)} -> {target}")
            elif fragment and resolved in anchors and unquote(fragment) not in anchors[resolved]:
                broken.append(
                    f"{document.relative_to(ROOT)} -> {target} (unknown anchor)"
                )
    assert not broken, "Broken local documentation links:\n" + "\n".join(broken)


def test_every_documentation_image_is_embedded() -> None:
    embedded: set[str] = set()
    linked_videos: set[Path] = set()
    for document in (*MARKDOWN_FILES, ROOT / "CHANGELOG.md"):
        text = document.read_text()
        for target in (*MARKDOWN_IMAGE.findall(text), *HTML_IMAGE.findall(text)):
            embedded.add(Path(urlsplit(target).path).name)
        for sources in HTML_SOURCE_SET.findall(text):
            for candidate in sources.split(","):
                url = urlsplit(candidate.strip().split()[0])
                if not url.scheme and not url.netloc:
                    image = document.parent / unquote(url.path)
                    assert image.is_file(), f"Missing responsive image in {document.name}: {url.path}"
                    embedded.add(image.name)
        # GitHub displays GIFs inline, but MP4 previews need a video link.
        for match in MARKDOWN_LINK.finditer(text):
            if match[0].startswith("!"):
                continue
            url = urlsplit(match[1])
            if not url.scheme and not url.netloc and url.path.endswith(".mp4"):
                linked_videos.add((document.parent / unquote(url.path)).resolve())
    orphaned = sorted(
        image.relative_to(DOCS / "images").as_posix()
        for image in (DOCS / "images").rglob("*")
        if image.is_file() and image.name not in embedded and image not in linked_videos
    )
    assert not orphaned, "Unembedded docs/images assets: " + ", ".join(orphaned)


def test_public_markdown_headings_use_sentence_case_without_emoji() -> None:
    allowed_capitals = {
        "Audio",
        "Assistant",
        "Companion",
        "Assist",
        "Dahua",
        "Enhancement",
        "ESPHome",
        "Espressif",
        "FreeSWITCH",
        "FusionPBX",
        "GitHub",
        "HACS",
        "Home",
        "Stack",
        "Spotpear",
        "Full",
        "Lite",
        "VoIP-only",
        "Voice",
        "VoIP",
        "YAMLs",
    }
    emoji = re.compile(r"[\u2600-\u27BF\U0001F000-\U0001FAFF]")
    errors: list[str] = []
    for document in STYLE_MARKDOWN_FILES:
        for heading in MARKDOWN_HEADING.findall(document.read_text()):
            # Preserve the owner's funding banner imported from main.
            if document == ROOT / "README.md" and heading in {
                "❤️ Support the future of this project",
                "[❤️ Sponsor the project on GitHub](https://github.com/sponsors/n-IA-hane)",
            }:
                continue
            if emoji.search(heading):
                errors.append(f"{document.relative_to(ROOT)}: emoji in {heading!r}")
            # A section number is not the first word of the sentence.
            words = re.sub(r"^\d+(?:\.\d+)*\.?\s+", "", heading).split()
            for raw_word in words[1:]:
                word = raw_word.strip("`*_.,:;!?()[]{}")
                if (
                    not word
                    or word in allowed_capitals
                    or word.isupper()
                    or word[0].isdigit()
                    or not word[0].isupper()
                ):
                    continue
                errors.append(
                    f"{document.relative_to(ROOT)}: title case in {heading!r}"
                )
                break
    assert not errors, "Markdown heading style errors:\n" + "\n".join(errors)


def test_published_release_notes_are_not_duplicated_under_docs() -> None:
    assert not tuple(DOCS.glob("RELEASE_*.md"))


def test_ha_services_are_documented_and_examples_use_real_fields() -> None:
    # YAML examples use the public backend contract, including explicit guards
    # intentionally omitted from the native action editor.
    service_fields = _service_fields()
    for service, schema in load_service_schemas().items():
        service_fields[service] = schema_fields(schema)
    services_guide = (DOCS / "SERVICES.md").read_text()
    reference = (DOCS / "reference.md").read_text()
    for service in service_fields:
        token = f"voip_stack.{service}"
        assert token in services_guide, f"{token} missing from SERVICES.md"
        assert token in reference, f"{token} missing from reference.md"

    errors: list[str] = []
    for document in CURRENT_SERVICE_DOCS:
        for index, block in enumerate(YAML_FENCE.findall(document.read_text()), 1):
            try:
                parsed = _load_yaml_example(block)
            except yaml.YAMLError:
                # ESPHome examples may contain custom !include/!lambda tags.
                continue
            for service, fields in _walk_service_calls(parsed):
                if service not in service_fields:
                    errors.append(
                        f"{document.relative_to(ROOT)} block {index}: unknown voip_stack.{service}"
                    )
                    continue
                unknown = fields - service_fields[service]
                if unknown:
                    errors.append(
                        f"{document.relative_to(ROOT)} block {index}: "
                        f"voip_stack.{service} fields {sorted(unknown)}"
                    )
    for document in YAML_EXAMPLES:
        parsed = yaml.safe_load(document.read_text())
        for service, fields in _walk_service_calls(parsed):
            if service not in service_fields:
                errors.append(
                    f"{document.relative_to(ROOT)}: unknown voip_stack.{service}"
                )
                continue
            unknown = fields - service_fields[service]
            if unknown:
                errors.append(
                    f"{document.relative_to(ROOT)}: "
                    f"voip_stack.{service} fields {sorted(unknown)}"
                )
    assert not errors, "Invalid documented HA service examples:\n" + "\n".join(errors)


def test_service_descriptions_are_accepted_by_the_runtime_schemas() -> None:
    """Prevent UI documentation from exposing fields rejected by the backend."""

    described = _service_fields()
    runtime = load_service_schemas()
    errors: list[str] = []
    for service, schema in runtime.items():
        if service not in described:
            errors.append(f"voip_stack.{service} has a runtime schema but no services.yaml entry")
            continue
        runtime_fields = schema_fields(schema)
        unsupported = described[service] - runtime_fields
        if unsupported:
            errors.append(
                f"voip_stack.{service}: services.yaml exposes unsupported fields "
                f"{sorted(unsupported)}"
            )
    assert not errors, "Service description/runtime schema mismatch:\n" + "\n".join(errors)


def test_automation_cookbook_actions_pass_the_runtime_schemas() -> None:
    """Validate every cookbook VoIP action with the schema HA actually registers."""

    runtime = load_service_schemas()
    errors: list[str] = []
    for index, block in enumerate(YAML_FENCE.findall(AUTOMATION_COOKBOOK.read_text()), 1):
        parsed = _load_yaml_example(block)
        for service, payload in _walk_service_payloads(parsed):
            schema = runtime.get(service)
            if schema is None:
                errors.append(f"block {index}: voip_stack.{service} has no runtime schema")
                continue
            try:
                # HA renders service-data templates before runtime validation.
                rendered = dict(payload)
                if "{{" in str(rendered.get("expected_generation", "")):
                    rendered["expected_generation"] = 1
                schema(rendered)
            except vol.Invalid as err:
                errors.append(f"block {index}: voip_stack.{service}: {err}")
    assert not errors, "Cookbook actions rejected by runtime schemas:\n" + "\n".join(errors)


def test_automation_cookbook_uses_real_event_types_and_payload_fields() -> None:
    """Pin cookbook event recipes to the event types and fields emitted by code."""

    event_types = set(_literal_assignment(ROOT / "custom_components/voip_stack/ha/runtime/event_types.py", "AUTOMATION_EVENT_TYPES"))
    call_fields = _mapping_keys_in_function(CALL_EVENTS, "fire_call_event", "event")
    dtmf_fields = _mapping_keys_in_function(DTMF_EVENTS, "publish_dtmf_event", "payload")
    errors: list[str] = []
    for index, block in enumerate(YAML_FENCE.findall(AUTOMATION_COOKBOOK.read_text()), 1):
        parsed = _load_yaml_example(block)
        received_types: set[str] = set()
        for trigger in _walk_event_received_triggers(parsed):
            configured = (trigger.get("options") or {}).get("event_type") or []
            if isinstance(configured, str):
                configured = [configured]
            received_types.update(str(item) for item in configured)
        unknown_types = received_types - event_types
        if unknown_types:
            errors.append(f"block {index}: unknown event types {sorted(unknown_types)}")

        allowed_fields = dtmf_fields if received_types == {"dtmf"} else call_fields
        for condition in (parsed or {}).get("conditions", []):
            if not isinstance(condition, dict):
                continue
            entity_id = str(condition.get("entity_id") or "")
            attribute = str(condition.get("attribute") or "")
            if entity_id.startswith("event.") and attribute and attribute not in allowed_fields:
                errors.append(
                    f"block {index}: event attribute {attribute!r} is not emitted "
                    f"for {sorted(received_types)}"
                )
    assert not errors, "Cookbook event contract errors:\n" + "\n".join(errors)


def _cookbook_section(heading: str) -> str:
    text = AUTOMATION_COOKBOOK.read_text().split(f"\n{heading}\n", 1)[1]
    return re.split(r"^#{2,3} ", text, maxsplit=1, flags=re.MULTILINE)[0]


def test_every_trigger_option_is_explained_in_the_cookbook() -> None:
    """A filter offered by the editor needs an entry users can look up."""

    def names(block):
        for name, body in (block or {}).items():
            if "fields" in (body or {}):
                yield from names(body["fields"])
            else:
                yield name

    triggers = yaml.safe_load((ROOT / "custom_components/voip_stack/triggers.yaml").read_text())
    offered = {name for body in triggers.values() for name in names((body or {}).get("fields"))}
    rows = [line.split("|") for line in _cookbook_section("### Narrow a trigger with its options").splitlines()
            if line.startswith("| ") and "`" in line]
    documented = {name for row in rows for name in re.findall(r"`([a-z_]+)`", row[2])}
    assert documented == offered
    missing = [name for name in triggers if f"`voip_stack.{name}`" not in AUTOMATION_COOKBOOK.read_text()]
    assert not missing


def test_internal_reports_are_not_in_public_checkout() -> None:
    """Keep private audit and qualification diaries out of published files."""
    import subprocess

    tracked = subprocess.check_output(
        ["git", "ls-files", "-z"], cwd=ROOT
    ).decode().split("\0")
    forbidden = [
        path for path in tracked
        if path and (ROOT / path).is_file()
        and (
            path.startswith(("docs/audits/", "docs/ESP_AUDIT_", "docs/ESP_COMPONENT_CONSOLIDATION_"))
            or path.startswith((".secrets/", ".codex/", "docs/internal/"))
            or path in ("docs/COMMUNITY_REGRESSIONS.md", "docs/FORK_RETIREMENT.md",
                        "docs/PBX_DEVELOPMENT.md", "docs/USER_CONTRACT.md",
                        "qualification/recovery_inventory.json")
        )
    ]
    assert not forbidden, f"Internal reports must remain private: {forbidden}"


def test_a_stable_release_never_presents_itself_as_a_development_build():
    """Help links open the published guide, and a stable version says so everywhere."""
    root = Path(__file__).resolve().parents[1]
    integration = root / "custom_components/voip_stack"
    for path in integration.rglob("*"):
        if path.suffix in {".py", ".js", ".json", ".yaml"}:
            assert "esphome-intercom/blob/dev/" not in path.read_text(), path
    version = json.loads((integration / "manifest.json").read_text())["version"]
    if "dev" in version:
        return
    headings = [line for line in (root / "CHANGELOG.md").read_text().splitlines() if line.startswith("## ")]
    assert headings[0] == f"## {version}"
    news = "WHATS_NEW_" + version.replace(".", "_")
    assert not (root / f"docs/{news}_DEV.md").exists()
    page = root / f"docs/{news}.md"
    if page.exists():
        assert page.read_text().splitlines()[0] == f"# VoIP Stack {version}"
    assert f"releases/tag/v{version}" in (root / "docs/README.md").read_text()
    for name in ("README.md", "docs/README.md", "mkdocs.yml"):
        text = (root / name).read_text()
        assert f"{version}-dev" not in text, name
    assert "source_ref: main" in text
