# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SDP wire contracts, parsers and serialization of admitted media facts."""

from .audio_format import (
    UDP_SAFE_PAYLOAD_BYTES as UDP_SAFE_PAYLOAD_BYTES,
    AudioFormat as AudioFormat,
    PcmFormat as PcmFormat,
)
from .codec_capabilities import (
    common_sip_codecs as common_sip_codecs,
)
from .imageattr import (
    ANY_IMAGE_ATTRIBUTES as ANY_IMAGE_ATTRIBUTES,
    ImageAttributeFallbackRequired as ImageAttributeFallbackRequired,
    ImageAttributes as ImageAttributes,
    ImageConstraints as ImageConstraints,
    ImageRange as ImageRange,
    ImageSet as ImageSet,
    constraints_usable as constraints_usable,
    intersect_constraints as intersect_constraints,
    merge_image_attributes as merge_image_attributes,
    parse_imageattr as parse_imageattr,
    plan_jpeg_image as plan_jpeg_image,
    resolve_image_attributes as resolve_image_attributes,
    serialize_imageattr as serialize_imageattr,
)
from .sdp_audio_facts import (
    audio_format_to_rtp as audio_format_to_rtp,
    is_rtp_pcm_mappable as is_rtp_pcm_mappable,
    offered_dtmf_formats as offered_dtmf_formats,
    offered_media_descriptions as offered_media_descriptions,
    offered_pcm_formats as offered_pcm_formats,
    parse_rtp_audio_capability as parse_rtp_audio_capability,
)
from .sdp_composer import (
    build_answer_directional as build_answer_directional,
    build_video_reoffer as build_video_reoffer,
    compensation_offer_template as compensation_offer_template,
    options_capabilities as options_capabilities,
    rewrite_sdp_origin as rewrite_sdp_origin,
    sdp_description_changed as sdp_description_changed,
    version_local_description as version_local_description,
)
from .sdp_document import (
    SdpDocument as SdpDocument,
)
from .sdp_parser import (
    SDP_DIRECTIONS as SDP_DIRECTIONS,
    STATIC_RTPMAP as STATIC_RTPMAP,
    constrained_media_direction as constrained_media_direction,
    equivalent_rtp_payloads as equivalent_rtp_payloads,
    fmtp_parameters as fmtp_parameters,
    fmtp_without_parameters as fmtp_without_parameters,
    format_direction_for_remote as format_direction_for_remote,
    local_direction_for_offer as local_direction_for_offer,
    local_direction_for_remote as local_direction_for_remote,
    normalize_direction as normalize_direction,
    normalized_rtcp_feedback as normalized_rtcp_feedback,
    parse_connection_line as parse_connection_line,
    parse_media_sections as parse_media_sections,
    parse_packet_time as parse_packet_time,
    parse_sdp as parse_sdp,
    parse_video_sdp as parse_video_sdp,
    section_rtpmap as section_rtpmap,
    suppress_local_send as suppress_local_send,
    validate_sdp_answer as validate_sdp_answer,
)
from .sdp_types import (
    MAX_RTP_OFFER_FORMATS as MAX_RTP_OFFER_FORMATS,
    RemoteMediaTarget as RemoteMediaTarget,
    RtpDtmfDirection as RtpDtmfDirection,
    RtpDtmfFormat as RtpDtmfFormat,
    RtpH264Format as RtpH264Format,
    RtpPcmDirection as RtpPcmDirection,
    RtpPcmFormat as RtpPcmFormat,
    RtpVideoDirection as RtpVideoDirection,
    RtpVideoFormat as RtpVideoFormat,
    SdpError as SdpError,
)
from .sdp_video import (
    plan_browser_video_offer as plan_browser_video_offer,
    CONSTRAINED_BASELINE_H264_FORMAT as CONSTRAINED_BASELINE_H264_FORMAT,
    DEFAULT_H264_FORMAT as DEFAULT_H264_FORMAT,
    DEFAULT_VIDEO_FORMATS as DEFAULT_VIDEO_FORMATS,
    browser_video_receive_supported as browser_video_receive_supported,
    browser_video_send_supported as browser_video_send_supported,
    constrained_video_direction as constrained_video_direction,
    directional_video_renegotiation_compatible as directional_video_renegotiation_compatible,
    h264_receiver_limits as h264_receiver_limits,
    h264_subprofile as h264_subprofile,
    jpeg_image_plan as jpeg_image_plan,
    negotiate_h264 as negotiate_h264,
    negotiate_video as negotiate_video,
    negotiate_video_answer_directional as negotiate_video_answer_directional,
    negotiate_video_offer_directional as negotiate_video_offer_directional,
    offered_h264_formats as offered_h264_formats,
    offered_video_formats as offered_video_formats,
    remote_can_receive as remote_can_receive,
    remote_can_send as remote_can_send,
    remove_image_attributes as remove_image_attributes,
    serialized_video_fmtp as serialized_video_fmtp,
    video_answer_contract as video_answer_contract,
    video_direction_change_formats as video_direction_change_formats,
    video_fmtp_parameters as video_fmtp_parameters,
    video_format_signature as video_format_signature,
    video_formats_passthrough_compatible as video_formats_passthrough_compatible,
    video_formats_renegotiation_compatible as video_formats_renegotiation_compatible,
    video_offer_answer_directional as video_offer_answer_directional,
    video_offer_formats_for_target_codec as video_offer_formats_for_target_codec,
)
