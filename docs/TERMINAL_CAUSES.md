# Terminal causes and diagnostics

A conversation has one terminal decision, owned by its existing
`CallSession`. The decision uses `TerminationIntent`; every terminal
account projection and call event reports that decision's canonical `reason`
and `terminal_reason`. Feature display data cannot replace the committed cause.

`terminal_detail` carries the original operation diagnostic when it differs
from the canonical cause. `sip_status_code` retains an available SIP status,
and `last_sip_reason` retains the response phrase supplied by the SIP peer.
An arbitrary error message and a value such as `sip_500` are diagnostic input,
not new public terminal causes.

## Vocabulary

The authoritative vocabulary is the `TerminalReason` enum in
[`pbx/call/causes.py`](../custom_components/voip_stack/pbx/call/causes.py).

| Cause family | Canonical values | Meaning |
| --- | --- | --- |
| Normal termination | `local_hangup`, `remote_hangup`, `completed`, `forwarded` | A participant ended the call, an application completed, or the participation was handed onward. |
| Cancellation and administration | `cancelled`, `runtime_shutdown`, `phone_removed` | The pending call was cancelled, the PBX stopped, or its account was removed. |
| Called party policy | `busy`, `dnd`, `declined` | The destination is busy, configured not to ring, or refused the call. |
| Time limits | `timeout`, `no_answer` | A transaction/operation deadline expired, or an unanswered destination reached its ringing limit. These remain distinct. |
| Destination and access | `unavailable`, `not_found`, `forbidden`, `ambiguous_destination` | The target cannot currently be used, does not exist, is not authorized, or has unresolved routing ambiguity. |
| SIP authentication | `auth_required_unsupported`, `proxy_auth_required_unsupported` | The endpoint or proxy requires authentication that this attempt could not complete. |
| Transport and media | `transport_unreachable`, `media_incompatible`, `media_error` | Signaling transport could not be reached, media contracts cannot be satisfied, or an established media operation failed. |
| Other failed operations | `remote_failure`, `route_failed`, `transfer_failed`, `application_failed`, `invalid_input` | A remote SIP failure or a failed route, transfer, application or caller input ended the conversation. |
| Unclassified fault | `protocol_error` | The result is not a recognized semantic cause. The original diagnostic remains in `terminal_detail`. |

Known feature diagnostics are mapped explicitly, not by suffix or text
matching. For example, `voicemail_complete` and `paging_complete` report
`completed`; `replacement_failed` reports `transfer_failed`;
`video_handoff_restore_failed` reports `media_error`. Their original strings
remain available in `terminal_detail`. A parking or queue deadline reports
`timeout`, with the specific deadline in the detail.

Queue admission has its own `QueueExit`: a queue can still report
`queue_no_agents` or `queue_timeout` in its queue activity event. That is a
queue operation outcome, separate from the conversation's terminal cause.
An attempt's `DialOutcome` similarly retains its disposition, original SIP
status and response phrase even if a later attempt wins or a fallback keeps
the call alive.

## Protocol and UI boundaries

Known final SIP statuses map to their semantic causes, including busy `486`,
decline `603`, authentication `401`/`407`, incompatible media `488`,
unavailable `480`/`503` and timeout `408`/`504`. Other final statuses retain
their code and use `remote_failure` unless a specific mapping exists. The
mapping does not imply that generating a final response is its inverse:
the existing source-facing SIP response policy may choose a different code.

The public UI state vocabulary remains compatible. Several distinct failure
causes still project to the `transport_unreachable` UI state. Consumers must
read `terminal_reason` to distinguish a real transport failure from a remote
failure, application error or unknown diagnostic.

This normalization runs when a call actually terminates or a terminal
occurrence is projected. It does not convert an operation failure into a
hangup. A rejected video re-INVITE can keep the previously accepted audio and
the existing conversation alive; its response remains an operation outcome.

## Verification

`tests/test_terminal_causes.py` covers the vocabulary, diagnostic separation,
SIP status preservation and immutable termination during cleanup.
`tests/test_terminal_causes_ha.py` uses real UDP responses to check call events,
the browser account projection and resource release. Its staged-display test
also verifies that an obsolete feature diagnostic cannot replace the session's
committed terminal cause.
