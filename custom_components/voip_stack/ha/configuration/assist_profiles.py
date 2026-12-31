# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve callable assistants from their native, entry-owned configuration."""
from __future__ import annotations

from dataclasses import dataclass

from ...pbx.plan.directory import DirectoryReference, DirectoryService, ServiceDestination
from ...pbx.plan.roster import RosterEntry
from .entry import config_entry

ASSIST_SUBENTRY = "assist_phone"
ASSIST_REFERENCE = "service:assist_pipeline"
ASSIST_LIMIT = "assist_max_calls"
DEFAULT_ASSIST_LIMIT = 4
MAX_ASSIST_LIMIT = 16
INTERNAL_TOOLS = ("self_dnd", "self_queue", "self_mobile", "find_contact")
RECEPTION_TOOLS = ("presence",)
ACCOUNT_TOOLS = ("availability", *RECEPTION_TOOLS, "voicemail")
CALL_TOOLS = ("status", "transfer", "hangup", "resume", *INTERNAL_TOOLS, *ACCOUNT_TOOLS)
INTERNAL_CALL_TOOLS = frozenset(CALL_TOOLS).difference(RECEPTION_TOOLS)


def call_limit(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not 1 <= value <= MAX_ASSIST_LIMIT or int(value) != value):
        raise ValueError("invalid_assist_limit")
    return int(value)


@dataclass(frozen=True, slots=True)
class AssistProfile:
    identity: str
    name: str
    extension: str
    pipeline: str
    advanced: bool
    receptionist: bool
    external: bool
    limit: int | None
    tools: frozenset[str]
    destinations: frozenset[str]
    greeting: str = ""
    waiting_tone: bool = False
    follow_account_forwarding: bool = True

    @classmethod
    def internal(cls, identity, name, extension, pipeline, *, advanced=False):
        """Internal numbers open the selected HA pipeline with its ordinary call tools."""
        return cls(identity, name, extension, pipeline, advanced, False, False, None,
                   INTERNAL_CALL_TOOLS, frozenset())

    @classmethod
    def from_data(cls, identity: str, data):
        name = data.get("name", "")
        extension = data.get("extension", "")
        pipeline = data.get("pipeline") or "preferred"
        mode = data.get("mode", "internal")
        external = data.get("allow_external", False)
        advanced = data.get("advanced_call_context", False)
        greeting = data.get("greeting", "")
        waiting_tone = data.get("waiting_tone", False)
        if (not isinstance(greeting, str) or len(greeting) > 500 or type(waiting_tone) is not bool
                or ((greeting.strip() or waiting_tone) and mode != "receptionist")
                or (greeting.strip() and advanced)):
            raise ValueError("assist_greeting_invalid")
        tools = data.get("tools", ())
        targets = data.get("destinations", ())
        if (not isinstance(name, str) or not name.strip() or len(name) > 100
                or any(ord(char) < 32 or ord(char) == 127 for char in name)
                or not isinstance(extension, str) or not extension.isascii() or not extension.isdigit()
                or len(extension) > 255 or not isinstance(pipeline, str) or not pipeline.strip()
                or mode not in ("internal", "receptionist") or type(external) is not bool
                or type(advanced) is not bool or not isinstance(tools, (list, tuple))
                or any(tool not in CALL_TOOLS for tool in tools)
                or not isinstance(targets, (list, tuple))
                or any(not isinstance(key, str) or not key.startswith(("phone:", "ring:", "queue:")) for key in targets)):
            raise ValueError("invalid_assist_phone")
        excluded = INTERNAL_TOOLS if mode == "receptionist" else RECEPTION_TOOLS
        if any(tool in excluded for tool in tools):
            raise ValueError("assist_role_tools")
        if mode == "internal":
            if external:
                raise ValueError("assist_external_requires_receptionist")
            # Older editors saved a tool selection, destinations and a call
            # limit on every profile. None govern an internal Assist call.
            return cls.internal(identity, name.strip(), extension, pipeline.strip(), advanced=advanced)
        if pipeline.strip() == "preferred":
            raise ValueError("assist_receptionist_pipeline")
        follow = data.get("follow_account_forwarding", True)
        if type(follow) is not bool:
            raise ValueError("invalid_assist_phone")
        if (("transfer" in tools and not targets)
                or (any(tool in ACCOUNT_TOOLS for tool in tools)
                    and not any(key.startswith("phone:") for key in targets))):
            raise ValueError("assist_transfer_targets")
        return cls(identity, name.strip(), extension, pipeline.strip(), advanced, True,
                   external, call_limit(data.get("max_calls", 1)), frozenset(tools), frozenset(targets),
                   greeting.strip(), waiting_tone, follow)

    def as_data(self):
        common = {"name": self.name, "extension": self.extension, "pipeline": self.pipeline,
                  "mode": "receptionist" if self.receptionist else "internal",
                  "advanced_call_context": self.advanced}
        if not self.receptionist:
            return common
        return {**common, "allow_external": self.external, "max_calls": self.limit,
                "follow_account_forwarding": self.follow_account_forwarding,
                **({"greeting": self.greeting} if self.greeting else {}),
                **({"waiting_tone": True} if self.waiting_tone else {}),
                "tools": sorted(self.tools), "destinations": sorted(self.destinations)}

    def roster_entry(self):
        return RosterEntry(id=self.name, name=self.name, extension=self.extension, ha_bridge=True,
                           reference=DirectoryReference(ASSIST_REFERENCE + ":" + self.identity, "service"),
                           service=ServiceDestination(DirectoryService.ASSIST, self.identity))


def profiles(entry):
    """Invalid stored records are never usable as the default assistant."""
    if entry is not None:
        for record in entry.subentries.values():
            if record.subentry_type == ASSIST_SUBENTRY:
                try:
                    yield AssistProfile.from_data(record.subentry_id, record.data)
                except ValueError:
                    continue


def _configured_profile(hass, identity):
    entry = config_entry(hass)
    record = entry.subentries.get(identity) if entry else None
    if record is None or record.subentry_type != ASSIST_SUBENTRY:
        raise ValueError("unknown_assist_phone")
    return AssistProfile.from_data(identity, record.data)


def profile_for_entry(hass, destination):
    """Resolve the stable destination ID again, including after an editor update."""
    ref = destination.reference.endpoint_id if destination is not None else ""
    if ref and ref != ASSIST_REFERENCE:
        if not ref.startswith(ASSIST_REFERENCE + ":"):
            raise ValueError("unknown_assist_phone")
        return _configured_profile(hass, ref.removeprefix(ASSIST_REFERENCE + ":"))
    from .config import assist_config
    from .const import CONF_ASSIST_ADVANCED_CALL_CONTEXT, CONF_ASSIST_ENDPOINT_ENABLED, CONF_ASSIST_EXTENSION, CONF_ASSIST_PIPELINE

    old = assist_config(hass)
    if old.get(CONF_ASSIST_ENDPOINT_ENABLED) is False:
        raise ValueError("unknown_assist_phone")
    return AssistProfile.internal("", old.get("name") or "Assist", old.get(CONF_ASSIST_EXTENSION) or "",
                                  old.get(CONF_ASSIST_PIPELINE) or "preferred",
                                  advanced=bool(old.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT)))


def profile_current(hass, profile):
    """An old tool must not acquire permissions from a different configuration."""
    if profile is None or not profile.identity:
        return True
    try:
        return _configured_profile(hass, profile.identity) == profile
    except ValueError:
        return False
