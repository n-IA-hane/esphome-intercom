"""Translate legacy textual fixtures before exercising the closed lifecycle API.

Several pure model suites intentionally load the product into isolated package
names. Resolve the real method's package so their enum/intent identity remains
the same as the runtime under test. No production behavior is replaced.
"""

from importlib import import_module


def legacy_intent_for(method, reason):
    package = method.__module__.rsplit(".", 1)[0]
    module = import_module(f"{package}.endpoint_session")
    return module.TerminationIntent.from_external(reason)
