"""Validate a local ringtone token shared by configuration and SIP signaling."""

import re


def alert_key(raw):
    """Only an opaque ringtone identifier may reach the local Alert-Info header."""
    if not raw:
        return ""
    if not isinstance(raw, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}", raw):
        raise ValueError("invalid_alert_info")
    folded = raw.casefold().replace("-", "").replace("_", "")
    if any(key in folded for key in ("autoanswer", "answerafter", "intercom", "paging", "autopickup")):
        raise ValueError("invalid_alert_info")
    return raw
