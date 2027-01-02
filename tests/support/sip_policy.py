"""Explicit policy fixture for registrar tests that do not exercise HA storage."""

from dataclasses import replace

def local_answer_order(monkeypatch, *adapters, audio_preference=None):
    """Supply explicit LOCAL inputs at existing SIP compatibility adapters."""
    from custom_components.voip_stack.core.media.capability import AnswerOrder

    native_compatibility = adapters[0].legacy_pcm_compatibility

    def compatibility(enabled):
        policy = replace(native_compatibility(enabled), answer_order=AnswerOrder.LOCAL)
        return replace(policy, audio_preference=audio_preference) if audio_preference is not None else policy

    for adapter in adapters:
        monkeypatch.setattr(adapter, "legacy_pcm_compatibility", compatibility)


def local_transmit_model(monkeypatch, client):
    """Give this fixed-source phone model its own LOCAL encoder preference.

    The synchronous initial-dialog call scopes the adapter. Every media choice
    still comes from production apply_answer and the model's actual input lists.
    Other clients and the HA listener retain their original negotiation inputs.
    """
    from custom_components.voip_stack.core.media import negotiator
    from custom_components.voip_stack.core.media.capability import AnswerOrder, MediaCompatibility

    native_dialog = client._initial_answer_dialog
    native_apply = negotiator.apply_answer
    observed = {"local_inputs": 0}

    def apply_answer(offer, answer, send, receive, **kwargs):
        if send is client.supported_send_formats and receive is client.supported_recv_formats:
            kwargs["compatibility"] = replace(
                kwargs.get("compatibility", MediaCompatibility()), answer_order=AnswerOrder.LOCAL)
            observed["local_inputs"] += 1
        return native_apply(offer, answer, send, receive, **kwargs)

    def initial_dialog(*args, **kwargs):
        with monkeypatch.context() as scoped:
            scoped.setattr(negotiator, "apply_answer", apply_answer)
            return native_dialog(*args, **kwargs)

    monkeypatch.setattr(client, "_initial_answer_dialog", initial_dialog)
    return observed


def configured_registrar_policy(**overrides):
    """Supply the form's initial policy at the test setup boundary."""
    from custom_components.voip_stack.drivers.sip.sip_registration_policy import (
        RegistrarPolicy,
        registrar_policy_defaults,
    )

    return RegistrarPolicy.from_mapping({
        **registrar_policy_defaults(),
        **{"registrar_" + key: value for key, value in overrides.items()},
    })


def logged_blocks(caplog):
    """Every new block writes one log line. Return its address and duration."""
    return [record.args for record in caplog.records
            if record.msg.startswith("SIP authentication temporarily blocked")]
