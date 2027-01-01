# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Ask for one explicit answer on the automation's current call."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
import unicodedata

import voluptuous as vol

from ...pbx.call.dtmf import DigitPolicy

if TYPE_CHECKING:
    from homeassistant.core import ServiceCall


def _sentence(text: str) -> str:
    """Compare complete utterances, preserving word boundaries and accents."""
    text = unicodedata.normalize("NFC", text.casefold())
    return " ".join("".join(" " if unicodedata.category(c).startswith("P") else c for c in text).split())


def validate_answers(answers: list[dict]) -> list[dict]:
    """Reject ambiguous choices before taking control of any call."""
    ids, digits, sentences = set(), set(), {}
    for answer in answers:
        identity = answer["id"]
        if identity in ids:
            raise vol.Invalid("Each answer needs a unique id")
        ids.add(identity)
        if digit := answer.get("digit"):
            if digit in digits:
                raise vol.Invalid("A digit can select only one answer")
            digits.add(digit)
        for text in answer["sentences"]:
            sentence = _sentence(text)
            if not sentence or sentences.setdefault(sentence, identity) != identity:
                raise vol.Invalid("Each sentence must identify exactly one answer")
    return answers


async def _listen(owner, media, pipeline_id: str, keypad: bool) -> tuple[str | None, str]:
    """Acquire fresh inputs only after the announcement has finished."""
    from ..assist.assist_pipeline import AssistConversation

    conversation = AssistConversation(media, pipeline_id, "", call=owner)
    if not keypad:
        return await conversation.transcribe_answer(), ""
    digits = owner.digits()
    tasks = []
    try:
        speech = owner.spawn(conversation.transcribe_answer(), name="question-speech")
        tasks.append(speech)
        key = owner.spawn(digits.collect(DigitPolicy(maximum=1)), name="question-digit")
        tasks.append(key)
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if key in done:
            return "", key.result().digits
        return speech.result(), ""
    finally:
        digits.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def async_ask_question(call: ServiceCall) -> dict:
    """Keep the prompt, gated transcription, keypad and retries in one operation."""
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

    from ..assist.assist_pipeline import configured_pipeline
    from ..configuration.duration_policy import resolve_service_timeout
    from ..runtime.errors import service_error
    from .automation_call import resolve_application_action

    try:
        pipeline = configured_pipeline(call.hass, call.data["pipeline_id"])
        if not pipeline.tts_engine or not pipeline.stt_engine:
            raise ValueError
    except (KeyError, ValueError, HomeAssistantError) as err:
        raise service_error("Select an Assist pipeline with speech recognition and text-to-speech.",
                            "question_pipeline_unavailable") from err

    application, call = await resolve_application_action(call)
    policy = application.policy
    owner = policy.call
    answers = call.data["answers"]
    keypad = any(answer.get("digit") for answer in answers)
    media_timeout = resolve_service_timeout(call.hass, "media_timeout")
    attempts = 0

    def prompt():
        options = {"voice": pipeline.tts_voice} if pipeline.tts_voice else {}
        return policy.services.speech(call.data["message"], pipeline.tts_engine, pipeline.tts_language, options)

    def result(status, identity=None, text="", digit=""):
        return {"status": status, "id": identity, "sentence": text, "digit": digit, "attempts": attempts}

    async def ask():
        nonlocal attempts
        if policy.output_only:
            return result("silence")
        while True:
            attempts += 1
            playback = owner.spawn(policy.announce(prompt), name="question-prompt")
            await owner.wait_operation(playback, timeout=media_timeout)
            policy.require_current()
            listener = owner.spawn(_listen(owner, application.media, pipeline.id, keypad), name="question-listen")
            try:
                text, digit = await owner.wait_operation(listener, timeout=call.data["timeout"])
            except TimeoutError:
                if not listener.cancelled():
                    raise
                text, digit = None, ""
            policy.require_current()
            phrase = _sentence(text or "")
            for answer in answers:
                if ((digit and digit == answer.get("digit"))
                        or (phrase and any(phrase == _sentence(item) for item in answer["sentences"]))):
                    return result("answered", answer["id"], text, digit)
            if attempts > call.data["retries"]:
                return result("silence" if text is None else "unrecognized", None, text or "", digit)

    try:
        return await application.run_operation(call, ask, timeout=None)
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling() or not owner.ending:
            raise
        return result("hung_up")
    except ServiceValidationError:
        raise
    except Exception as err:
        raise service_error("The question failed. Check the speech providers and call audio.",
                            "question_failed") from err
