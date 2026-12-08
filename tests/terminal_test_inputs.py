"""Translate legacy textual fixtures before exercising the closed lifecycle API.

Several pure model suites intentionally load the product into isolated package
names. Resolve the real method's package so their enum/intent identity remains
the same as the runtime under test. No production behavior is replaced.
"""

from importlib import import_module


def legacy_intent_for(method, reason):
    package = method.__module__.partition(".pbx.")[0]
    if package == method.__module__:
        package = package.rsplit(".", 1)[0]
    module = import_module(f"{package}.pbx.call.termination")
    return legacy_intent_from(module.TerminationIntent, reason)


def legacy_intent_from(intent_type, reason, *, initiator=None):
    """Normalize textual test input through the real boundary translator."""
    package = intent_type.__module__.removesuffix(".pbx.call.termination")
    module = import_module(f"{package}.drivers.sip.termination")
    kwargs = {"initiator": initiator} if initiator is not None else {}
    return module.parse_sip_terminal(reason, **kwargs).intent
