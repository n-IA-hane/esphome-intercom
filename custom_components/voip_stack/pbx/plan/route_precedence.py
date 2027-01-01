# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Deterministic proposals inside one existing initial-route decision window."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ..call.route_selection import RouteChoice


def parse_range_number(value: object) -> int | None:
    """Parse a numeric call filter consistently for validation, matching and ranking."""
    text = str(value).strip().removeprefix("+")
    return int(text) if text and len(text) <= 256 and text.isascii() and text.isdecimal() else None


def _side_specificity(options: Mapping[str, object], side: str) -> tuple[int, int]:
    exact_fields: tuple[str, ...] = (side + "_account",)
    if side == "destination":
        exact_fields += ("destination_device", "destination_entity", "called_number")
    if any(options.get(key) for key in exact_fields):
        return (4, 0)
    values = [str(options[key]).strip() for key in (side, side + "_number", side + "_extension")
              if str(options.get(key) or "").strip()]
    if not values:
        return (0, 0)
    mode = options.get(side + "_match", "exact")
    if mode == "exact":
        return (4, 0)
    if mode == "prefix":
        return (3, max(map(len, values)))
    if mode == "range":
        upper = parse_range_number(options.get(side + "_range_end", ""))
        lowers = [parse_range_number(value) for value in values]
        if upper is not None and all(value is not None and value <= upper for value in lowers):
            width = upper - max(value for value in lowers if value is not None)
            return (4, 0) if width == 0 else (2, -width)
    # Arbitrary regular-expression languages cannot safely be ordered by
    # string length. Their overlaps require a further filter or priority.
    return (1, 0)


def route_precedence(options: Mapping[str, object]) -> tuple[int, ...]:
    """Destination, caller and scope specificity precede explicit priority."""
    scope = sum(bool(str(options.get(key) or "").strip()) for key in (
        "ingress", "trunk", "inbound_trunk_id", "outbound_trunk_id", "called_number",
        "reason", "outcome", "digit", "source_leg",
    ))
    priority = options.get("priority", 0)
    if not isinstance(priority, (int, float, str, bytes, bytearray)):
        raise TypeError("Route priority must be numeric")
    return (*_side_specificity(options, "destination"),
            *_side_specificity(options, "caller"), scope, int(priority))


@dataclass(frozen=True, slots=True)
class _Proposal:
    choice: RouteChoice
    commit: Callable[[], None]
    rule_id: str


class RouteProposalWindow:
    """Arbitrate submitted choices without choosing which HA actions may run.

    Candidates are the native trigger subscriptions present when the existing
    window opens. Event delivery completes nonmatches; action completion
    releases matching observers and false conditions. No independent timer,
    call state or routing policy lives here.
    """

    def __init__(self, candidates: Mapping[object, Mapping[str, object]], *, valid: Callable[[], bool],
                 ambiguous: Callable[[], None], exhausted: Callable[[], None] | None = None) -> None:
        self._scores = {actor: route_precedence(options) for actor, options in candidates.items()}
        self._complete: set[object] = set()
        self._proposals: dict[object, _Proposal] = {}
        self._valid = valid
        self._ambiguous = ambiguous
        self._exhausted = exhausted
        self.conflicting_rules: tuple[str, ...] = ()
        self.closed = False

    def submit(self, actor: object, choice: RouteChoice, commit: Callable[[], None], *, rule_id: str = "") -> None:
        if actor not in self._scores:
            raise ValueError("The routing execution does not belong to this decision window")
        if self.closed or not self._valid():
            return
        choice = RouteChoice.from_payload(choice)
        previous = self._proposals.get(actor)
        if previous is not None and previous.choice != choice:
            raise ValueError("One routing execution may submit only one destination choice")
        self._proposals.setdefault(actor, _Proposal(choice, commit, rule_id))
        self._settle()

    def complete(self, actor: object) -> None:
        if actor in self._scores and not self.closed:
            self._complete.add(actor)
            if (not self._proposals and len(self._complete) == len(self._scores)
                    and self._exhausted is not None and self._valid()):
                self.close()
                self._exhausted()
                return
            self._settle()

    def expire(self) -> None:
        """Use received proposals when the existing route deadline expires."""
        self._complete.update(self._scores)
        self._settle()
        self.close()

    def close(self) -> None:
        self.closed = True
        self._proposals.clear()

    def _settle(self) -> None:
        if self.closed or not self._proposals or not self._valid():
            return
        score = max(self._scores[actor] for actor in self._proposals)
        if any(value >= score and actor not in self._proposals and actor not in self._complete
               for actor, value in self._scores.items()):
            return
        selected = [proposal for actor, proposal in self._proposals.items() if self._scores[actor] == score]
        self.close()
        if any(proposal.choice != selected[0].choice for proposal in selected[1:]):
            self.conflicting_rules = tuple(sorted({p.rule_id for p in selected if p.rule_id}))
            self._ambiguous()
        else:
            selected[0].commit()
