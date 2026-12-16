# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Keep input scoped to one HA execution and out of Recorder and wire logs."""

from __future__ import annotations

from dataclasses import dataclass
import logging

from ...core.trace import call_progress
from ..configuration.entry import config_entry

_LOGGER = logging.getLogger(__name__)


def visible_digits(hass, digits):
    entry = config_entry(hass)
    return digits if entry is not None and entry.data.get("show_sensitive_data") is True else ""


def keypad_progress(hass, generation, party, action, digits="", *, outcome=""):
    """Read the entry at emission time. Never copy digits into the activity journal."""
    shown = visible_digits(hass, digits) if digits else ""
    detail = f' "{shown}"' if shown else ""
    suffix = f" | {outcome}" if outcome else ""
    call_progress(_LOGGER, generation, "%s: %s", action, (party or "Caller") + detail + suffix)


@dataclass(slots=True)
class MenuChoice:
    """Combine the next explicit keypad route only within the collecting execution."""

    party: str
    branch: str = ""
    target: str = ""

    def observe_condition(self, matched: bool):
        # HA's trace path identifies the exact Choose branch. This is diagnostic
        # only. If a future script engine omits the path, emit separate facts.
        from homeassistant.helpers.trace import trace_path_get
        path = trace_path_get()
        branch, _, condition = path.rpartition("/conditions/")
        self.branch = (branch if matched and "/choose/" in branch and condition.isdecimal() else "")

    def selected_branch(self):
        from homeassistant.helpers.trace import trace_path_get
        return bool(self.branch and trace_path_get().startswith(self.branch + "/sequence/"))


def finish_choice(hass, execution):
    if execution is None or execution.menu_choice is None:
        return
    choice, execution.menu_choice = execution.menu_choice, None
    keypad_progress(hass, execution.token.generation, choice.party, "DTMF received",
                    execution.dtmf_result["digits"])
