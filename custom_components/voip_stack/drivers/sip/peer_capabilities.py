# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate Contact-scoped SDP evidence into the media engine's directional offer."""

from __future__ import annotations

from dataclasses import dataclass, replace

from ...core import sdp
from ...core.sip_contacts import ContactMedia, ContactOptionsEvidence
from ...core.audio_format import AudioFormat
from ...core.codec_policy import CodecPolicy
from ...core.media import negotiator
from ...core.media.bridge import plan_bridge_offer
from ...core.rtp_capabilities import PeerEvidence
from ...pbx.plan.peer_media_profile import legacy_pcm_compatibility, resolve_peer_media_profile


@dataclass(frozen=True, slots=True)
class SipAudioCapabilityProfile:
    """Projection of the media engine's ordered local offer capabilities."""

    send_formats: tuple[AudioFormat, ...]
    recv_formats: tuple[AudioFormat, ...]
    send_rtp_formats: tuple[sdp.RtpPcmFormat, ...]
    recv_rtp_formats: tuple[sdp.RtpPcmFormat, ...]
    evidence: PeerEvidence | None = None
    codec_policy: CodecPolicy | None = None
    include_dahua_pcm: bool = False
    match_received_codec: bool = False
    plan: negotiator.OfferPlan | None = None
    fallback_plan: negotiator.OfferPlan | None = None
    options: ContactOptionsEvidence | None = None

    @classmethod
    def from_plan(cls, plan, *, evidence=None, codec_policy=None, fallback_plan=None, options=None):
        return cls(
            send_formats=tuple(dict.fromkeys(fmt.audio_format for fmt in plan.send_formats)),
            recv_formats=tuple(dict.fromkeys(fmt.audio_format for fmt in plan.receive_formats)),
            send_rtp_formats=plan.send_formats, recv_rtp_formats=plan.receive_formats,
            evidence=plan.evidence, codec_policy=codec_policy,
            include_dahua_pcm=("PCM", 16000, 1) in plan.compatibility.optional_mappings,
            match_received_codec=plan.match_received_codec, plan=plan,
            fallback_plan=fallback_plan, options=options)


def declared_audio_compatibility(entry, compatibility):
    """Carry explicit peer PCM preferences in the local leg's perspective."""
    from ...core.media.capability import DirectionalAudioPreference

    if entry is None:
        return compatibility
    media = entry.sip_contacts.media
    transmit, receive = media.send_preference, media.receive_preference
    if not transmit or not receive:
        return compatibility
    return replace(compatibility, audio_preference=DirectionalAudioPreference(
        send_formats=receive, receive_formats=transmit))


def contact_audio_facts(entry, *, peer_user_agent=None):
    """Decode no metadata here: the roster boundary already bound each Contact."""
    media = entry.sip_contacts.media if entry is not None else ContactMedia()
    profile = resolve_peer_media_profile(media, user_agent_override=peer_user_agent)
    return declared_audio_compatibility(entry, profile.audio_compatibility), media.audio


def sip_target_rtp_audio_profile(entry, *, codec_policy=None, peer_user_agent=None, trunk=False, compatibility=None):
    """Plan a directional offer from the selected physical Contact's immutable evidence."""
    media = entry.sip_contacts.media if entry is not None else ContactMedia()
    options = media.options if media.options is not None and media.options.fresh() else None
    evidence = media.initial_offer_evidence() if options is not None else media.audio
    profile = resolve_peer_media_profile(media, user_agent_override=peer_user_agent)
    if compatibility is None:
        compatibility = declared_audio_compatibility(entry, profile.audio_compatibility)
    baseline = negotiator.sip_offer_plan(codec_policy=codec_policy, baseline=True,
        compatibility=compatibility, symmetric_preferences=trunk or profile.is_dahua or profile.include_dahua_pcm,
        match_received_codec=profile.match_received_codec)
    if trunk or (media.registered and options is None):
        return SipAudioCapabilityProfile.from_plan(baseline, evidence=PeerEvidence(), codec_policy=codec_policy)
    if options is None and (not media.known or media.registered):
        evidence = None
    try:
        plan = negotiator.sip_offer_plan(evidence, codec_policy=codec_policy,
            compatibility=compatibility,
            symmetric_preferences=trunk or profile.is_dahua or profile.include_dahua_pcm,
            match_received_codec=profile.match_received_codec)
    except ValueError:
        if options is None:
            raise
        return SipAudioCapabilityProfile.from_plan(baseline, codec_policy=codec_policy)
    return SipAudioCapabilityProfile.from_plan(plan, evidence=evidence, codec_policy=codec_policy,
        fallback_plan=baseline if options is not None else None, options=options)


def bridge_audio_profile(invite, profile):
    """Project the bridge planner's destination offer without another selection."""
    plan = plan_bridge_offer(profile.send_formats, profile.recv_formats, invite.recv_format,
        send_rtp_formats=profile.send_rtp_formats,
        receive_rtp_formats=profile.recv_rtp_formats,
        evidence=profile.evidence, codec_policy=profile.codec_policy,
        common=False, compatibility=(profile.plan.compatibility if profile.plan is not None
                                     else legacy_pcm_compatibility(profile.include_dahua_pcm)),
        match_received_codec=profile.match_received_codec, plan=profile.plan)
    baseline = None
    if profile.fallback_plan is not None:
        baseline = plan_bridge_offer(profile.send_formats, profile.recv_formats, invite.recv_format,
            plan=profile.fallback_plan, compatibility=profile.fallback_plan.compatibility,
            codec_policy=profile.codec_policy)
    return SipAudioCapabilityProfile.from_plan(plan,
        evidence=profile.evidence, codec_policy=profile.codec_policy,
        fallback_plan=baseline, options=profile.options)
