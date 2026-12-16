# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Composition of optional video backends after the core audio receipt."""

from __future__ import annotations

import asyncio
import logging

from .document_sip_video import DocumentSipVideoRelation
from ...drivers.ws.document_video import DocumentVideoRelation
from ...drivers.sip.sip_local_media import admit_local_offer

_LOGGER = logging.getLogger(__name__)


async def prepare_optional_participation_video(hass, session, left_driver, right_driver,
                                               connection, receipt):
    """The caller schedules this on the committed connection's task owner.

    Driver capabilities select technical frame/packet adapters at composition;
    no application or transfer policy reconstructs a video offer. A stale or
    unsupported optional result has no authority over the existing audio.
    """
    if not receipt.current:
        return None
    admission = None
    try:
        # Initial optional attachment and a newly accepted SDP use the same
        # media-intention admission. Neither may replace a video consumer
        # while the other is preparing against its exact predecessor token.
        admission = await admit_local_offer(session)
        receipt.require_current()
        relation = connection.media_plan.optional_video(left_driver, right_driver,
            documents=lambda left, right: DocumentVideoRelation.from_participants(
                session, left, right, connection, receipt),
            document_to_packet=lambda document, packet: DocumentSipVideoRelation.from_participants(
                hass, session, document, packet, connection, receipt))
        if relation is None:
            return None
        relation.mark_pending()
        await relation.enable()
        return relation
    except asyncio.CancelledError:
        raise
    except Exception:
        _LOGGER.debug("Optional participation video did not attach call_id=%s", session.call_id,
            exc_info=True)
        return None
    finally:
        if admission is not None:
            admission.release()
