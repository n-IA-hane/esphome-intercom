"""Names used by saved automations and other projects must not disappear."""

import importlib
from pathlib import Path

import yaml

PACKAGE = Path(__file__).parents[1] / "custom_components" / "voip_stack"
PUBLISHED = Path(__file__).with_name("public_names.txt")


def interface(kind, text):
    """List one description file's names, their fields and selectable values."""
    names = set()

    def fields(owner, block):
        for name, body in (block or {}).items():
            if "fields" in (body or {}):
                fields(owner, body["fields"])
                continue
            names.add(f"{kind} {owner}.{name}")
            select = ((body or {}).get("selector") or {}).get("select") or {}
            for option in select.get("options") or ():
                value = option["value"] if isinstance(option, dict) else option
                names.add(f"{kind} {owner}.{name}={value}")

    for owner, body in yaml.safe_load(text).items():
        names.add(f"{kind} {owner}")
        fields(owner, (body or {}).get("fields"))
    return names


def current():
    const = importlib.import_module(
        "custom_components.voip_stack.ha.configuration.const"
    )
    causes = importlib.import_module("custom_components.voip_stack.pbx.call.causes")
    events = importlib.import_module(
        "custom_components.voip_stack.ha.runtime.event_types"
    )
    names = {
        f"event {value}"
        for key, value in vars(const).items()
        if "EVENT" in key and isinstance(value, str)
    }
    names |= {f"event_type {value}" for value in events.AUTOMATION_EVENT_TYPES}
    names |= {f"terminal_reason {value}" for value in causes.TerminalReason}
    for kind, file in (
        ("action", "services"),
        ("trigger", "triggers"),
        ("condition", "conditions"),
    ):
        names |= interface(kind, (PACKAGE / f"{file}.yaml").read_text())
    return names


def test_no_published_name_disappears():
    """Add the new names at each stable release. Removing a line is a breaking change."""
    published = set(PUBLISHED.read_text().splitlines())
    assert len(published) > 500
    missing = sorted(published - current())
    assert not missing, "Published names were removed or renamed:\n" + "\n".join(
        missing
    )
