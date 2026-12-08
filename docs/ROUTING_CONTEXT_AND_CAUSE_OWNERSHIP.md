# Routing context and terminal causes

## Admission and transfers

A session records its ingress and originating trunk in `CallOrigin`.
`CallPermissions` retains the accounts whose restrictions apply. Both facts
survive a change of destination, including pickup and attended transfer.

`DestinationSelection` records the target, who selected it and which
destinations that operation may reach. A leg retains the selection that
admitted it. Redirects, SIP REFER and transfers from a browser recheck this
scope before replacing a connection. Digits collected by an IVR can reach an
external trunk only when the collecting action explicitly permits it and the
originating accounts allow it. A configured forwarding rule makes its own
selection. A losing attempt cannot change another attempt's authority.

For outgoing lines the PBX chooses an explicit line first, then an inherited
line, then the phone preference, then the default. HA resolves a device
selector or configured name before passing the choice to the plan. A disabled
or unavailable selected line fails at admission. This preserves the user's
choice even when another line could place the call.

## Completion

`TerminationIntent` closes the conversation with a typed `TerminalReason`.
`RouteAbortIntent` records an unsuccessful route. A recoverable failure can
return control to the current call owner and leave the conversation active.
The SIP driver translates protocol results in each direction and preserves
the peer's status and phrase. The HA projection publishes the confirmed
public cause. See [terminal causes](TERMINAL_CAUSES.md).

## References

- [Asterisk variable inheritance](https://docs.asterisk.org/Configuration/Dialplan/Variables/Channel-Variables/Variable-Inheritance/)
- [Asterisk hangup causes](https://docs.asterisk.org/Configuration/Miscellaneous/Hangup-Cause/)
- [Asterisk cause mappings](https://docs.asterisk.org/Configuration/Miscellaneous/Hangup-Cause-Mappings/)
- [FreeSWITCH public context](https://developer.signalwire.com/freeswitch/dialplan/public-context/)
- [FreeSWITCH channel variables](https://developer.signalwire.com/freeswitch/reference/channel-variables/)
- [FreeSWITCH hangup causes](https://developer.signalwire.com/freeswitch/reference/hangup-causes/)
