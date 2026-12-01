#!/usr/bin/env python3
"""Static contract checks for the Lovelace voip card.

These tests pin the phase-1 VoIP UI split:

* `ha_softphone` owns browser audio and HA-originated calls.
* ESP cards are pure mirrors and only press the ESP entities.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.architecture
CARD = ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-card.js"
CARD_EDITOR = CARD.with_name("voip-stack-card-editor.js")
CARD_MODEL = CARD.with_name("voip-stack-card-model.js")
CARD_VIEW = CARD.with_name("voip-stack-card-view.js")
PHONEBOOK_CARD = ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-phonebook-card.js"
ENDPOINT_DEVICE = ROOT / "custom_components" / "voip_stack" / "endpoint_device.py"
ENGINE = CARD.with_name("voip-stack-engine.js")
PROCESSOR = CARD.with_name("voip-stack-processor.js")
AUDIO_SESSION = CARD.with_name("voip-stack-audio-session.js")
VIDEO_SENDER = CARD.with_name("voip-stack-video-sender.js")
VIDEO_RECEIVER = CARD.with_name("voip-stack-video-receiver.js")
VIDEO_CODECS = CARD.with_name("voip-stack-video-codecs.js")


def _method_body(source: str, method_name: str) -> str:
    match = re.search(rf"\n\s+{re.escape(method_name)}\([^)]*\)\s*\{{", source)
    if not match:
        raise AssertionError(f"method {method_name} not found")
    start = match.end()
    depth = 1
    i = start
    while i < len(source) and depth:
        ch = source[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        i += 1
    if depth:
        raise AssertionError(f"method {method_name} body not closed")
    return source[start : i - 1]


class FrontendCardContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.card_source = CARD.read_text()
        cls.view_source = CARD_VIEW.read_text()
        cls.source = f"{cls.card_source}\n{cls.view_source}"
        cls.editor_source = CARD_EDITOR.read_text()
        cls.model_source = CARD_MODEL.read_text()

    def test_esp_contact_call_is_a_pure_button_press(self) -> None:
        body = _method_body(self.source, "async _startCall")
        self.assertIn("const softphoneAction = this._isHaSoftphoneMode()", body)
        esp_branch = body.split("if (softphoneAction)", 1)[1]
        esp_branch = esp_branch.split("catch (err)", 1)[0]
        self.assertIn('this._pressEspButton(this._callButtonEntityId, "Call")', esp_branch)
        self.assertIn("this._mirrorKeypadOpen", esp_branch)
        self.assertIn('this._hass.callService(domain, service, { dest: manualTarget })', esp_branch)
        self.assertNotIn("_startP2P", esp_branch)
        self.assertNotIn("destination === this._getHaName()", esp_branch)

    def test_esp_keypad_has_separate_manual_buffer_and_never_writes_destination(self) -> None:
        self.assertIn("this._mirrorManualTarget", self.source)
        self.assertIn("this._mirrorKeypadOpen", self.source)
        self.assertIn('this._mirrorManualTarget = ""', self.source)
        self.assertIn("_destinationEntityId = e.destination || null", self.source)
        self.assertNotIn('this._hass.callService("text", "set_value", { entity_id: this._destinationEntityId', self.source)
        self.assertNotIn('this._setTextEntity(this._destinationEntityId', self.source)
        toggle = _method_body(self.source, "_toggleKeypad")
        self.assertIn("!this._isHaSoftphoneMode() && !this._startCallService", toggle)
        keypress = _method_body(self.source, "_pressKeypadKey")
        self.assertIn("voipStackEngine.sendDtmf(key)", keypress)
        self.assertIn("inCallDtmf", keypress)

    def test_esp_manual_terminal_destination_does_not_replace_contact_cycler(self) -> None:
        render = _method_body(self.source, "_render")
        cycler = _method_body(self.source, "_contactCyclerDestination")
        self.assertIn("this._contactCyclerDestination(destination)", render)
        self.assertIn("this._isHaSoftphoneMode()", cycler)
        self.assertIn("!this._lastEndInfo", cycler)
        self.assertIn("this._lastKnownMirrorDestination = destination", cycler)
        self.assertIn("this._lastEndInfo ? this._lastKnownMirrorDestination || destination : destination", cycler)

    def test_esp_answer_call_is_a_pure_button_press(self) -> None:
        body = _method_body(self.source, "async _answerOnce")
        self.assertIn("const softphoneAction = this._isHaSoftphoneMode()", body)
        esp_branch = body.split("if (softphoneAction)", 1)[1]
        esp_branch = esp_branch.split("catch (err)", 1)[0]
        self.assertIn('this._pressEspButton(this._callButtonEntityId, "Call")', esp_branch)
        self.assertNotIn("answer_esp_call", esp_branch)
        self.assertNotIn("voip_stack/answer", esp_branch)

    def test_ha_softphone_mode_is_the_only_softphone_context(self) -> None:
        body = _method_body(self.source, "_isSoftphoneContext")
        self.assertIn("this._isHaSoftphoneMode()", body)
        self.assertNotIn("this._isConfiguredSoftphone()", body)
        self.assertNotIn("this._isHaName(this._getDestination())", body)
        self.assertNotIn("_callMode", self.source)

    def test_card_default_mode_is_esp_mirror_not_hybrid(self) -> None:
        body = _method_body(self.source, "_isHaSoftphoneMode")
        self.assertIn('"esp_mirror"', body)
        self.assertNotIn('"hybrid"', body)

    def test_browser_media_controls_are_session_owned_and_available_in_call(self) -> None:
        engine = ENGINE.read_text()
        video = VIDEO_SENDER.read_text()
        devices = ENGINE.with_name("voip-stack-media-devices.js").read_text()
        self.assertIn("BrowserMediaDevices", engine)
        self.assertIn("selectAudioOutput", engine)
        self.assertIn("context.setSinkId(selected)", AUDIO_SESSION.read_text())
        self.assertIn("previousStream?.getTracks", AUDIO_SESSION.read_text())
        self.assertIn("await this._disposeSenderResources(previous)", video)
        self.assertIn('localStorage', devices)
        self.assertIn('"devicechange"', devices)
        self.assertIn('settingsLabel.textContent = translate("Options")', self.view_source)
        self.assertIn('settingsLabelIcon.setAttribute("icon", "mdi:tune-variant")', self.view_source)
        self.assertIn("mediaDeviceViews: [idleMediaDevices]", self.view_source)
        self.assertNotIn("callMediaOptionsBtn", self.view_source)
        self.assertNotIn("callMediaPanel", self.view_source)
        self.assertIn('classList.toggle("settings-open", showSettingsPanel)', self.source)

    def test_hangup_pulse_uses_received_audio_without_fixed_button_size(self) -> None:
        engine = ENGINE.read_text()
        pulse = _method_body(self.source, "_applyHangupAudioLevel")
        self.assertIn("createAnalyser", AUDIO_SESSION.read_text())
        self.assertIn('CustomEvent("audio-level"', engine)
        self.assertIn('"--voip-hangup-scale"', pulse)
        self.assertIn('hangupPulse.className = "hangup-pulse"', self.view_source)
        self.assertIn("scale(var(--voip-hangup-scale, 1))", self.view_source)
        self.assertNotIn("scaleY(var(--voip-hangup-scale, 1))", self.view_source)
        self.assertNotIn("style.width", pulse)
        self.assertNotIn("style.height", pulse)

    def test_call_attention_animations_have_a_finite_five_second_budget(self) -> None:
        """A presentation wait cannot leave an infinite compositor animation."""
        declarations = re.findall(r"animation:\s*([^;]+);", self.view_source)
        self.assertNotIn("infinite", " ".join(declarations))
        self.assertEqual(declarations.count("ring-pulse 1s 5"), 2)
        self.assertEqual(declarations.count("blink 0.5s 10"), 2)
        self.assertIn(".voip-button[hidden] { display: none; }", self.view_source)

    def test_card_picker_device_models_match_backend_contract(self) -> None:
        backend = ENDPOINT_DEVICE.read_text()
        expected = {
            "BROWSER_PHONE_DEVICE_MODEL": "home assistant softphone",
            "SIP_ACCOUNT_DEVICE_MODEL": "sip account",
        }
        for constant, frontend_value in expected.items():
            match = re.search(rf'^{constant} = "([^"]+)"$', backend, re.MULTILINE)
            self.assertIsNotNone(match, constant)
            assert match is not None
            self.assertEqual(match.group(1).lower(), frontend_value)
            self.assertIn(f'deviceModel === "{frontend_value}"', self.source)

    def test_ha_softphone_uses_its_authoritative_state_stream(self) -> None:
        call_event = _method_body(self.source, "_onCallEvent")
        self.assertIn('scope === "sip_bridge"', call_event)
        self.assertIn("this._onMirroredBridgeStateEvent(event)", call_event)
        self.assertNotIn('scope === "session"', call_event)
        softphone = _method_body(self.source, "_onSoftphoneState")
        self.assertIn("if (!this._applySoftphoneSnapshot(state, context)) return;", softphone)
        self.assertNotIn("_eventConcernsThisCard", softphone)
        self.assertNotIn("_onSipStateEvent", self.source)

    def test_logical_softphone_wire_contract_is_endpoint_scoped(self) -> None:
        engine = (ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-engine.js").read_text()
        session_model = (
            ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-session-model.js"
        ).read_text()
        subscription = _method_body(engine, "_ensureSoftphoneScopeSubscription")
        start = _method_body(engine, "async startHaSoftphone")
        audio_url = _method_body(engine, "async _wsUrl")
        video = (ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-video.js").read_text()

        self.assertIn("request.endpoint_id = record.selector.endpoint_id", subscription)
        self.assertIn("request.device_id = record.selector.device_id", subscription)
        self.assertIn("softphoneStateMatches(state, selector)", engine)
        self.assertIn("stateEndpoint === wanted.endpoint_id", session_model)
        self.assertIn("!!stateEndpoint", session_model)
        self.assertIn('type: "call_service"', start)
        self.assertIn('domain: "voip_stack"', start)
        self.assertIn('service: "call"', start)
        self.assertIn("return_response: true", start)
        self.assertNotIn("request.service_data.endpoint_id", start)
        self.assertIn("request.service_data.device_id = deviceId", start)
        self.assertIn("endpoint_id=${encodeURIComponent", audio_url)
        self.assertIn("endpoint_id=${encodeURIComponent", video)

        card_state = _method_body(self.source, "_onSoftphoneState")
        loader = _method_body(self.source, "async _loadSoftphoneState")
        self.assertIn("this._softphoneSnapshotMatches(state)", card_state)
        self.assertIn("...this._softphoneRequestScope()", loader)
        attach = _method_body(self.source, "_ensureHaSoftphoneAudioPath")
        self.assertIn("voipStackEngine.endpointId !== endpointId", attach)

    def test_engine_retries_startup_subscriptions_until_integration_is_ready(self) -> None:
        engine = (ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-engine.js").read_text()
        configure = _method_body(engine, "configure")
        ensure = _method_body(engine, "_ensureBusSubscriptions")
        retry = _method_body(engine, "_scheduleBusSubscriptionRetry")

        self.assertIn("this._ensureBusSubscriptions(conn)", configure)
        self.assertIn("this._ensureSoftphoneScopeSubscription(conn, record)", ensure)
        self.assertIn("this._busSubscribePending", ensure)
        scoped = _method_body(engine, "_ensureSoftphoneScopeSubscription")
        self.assertIn("record.pending = true", scoped)
        self.assertIn("record.pending = false", scoped)
        self.assertIn("this._scheduleBusSubscriptionRetry(conn)", scoped)
        self.assertIn("request.endpoint_id", scoped)
        self.assertIn("setTimeout", retry)
        self.assertIn("this._ensureBusSubscriptions(conn)", retry)

    def test_esp_mirror_terminal_bridge_event_uses_dialed_target_and_reason(self) -> None:
        body = _method_body(self.source, "_onMirroredBridgeStateEvent")
        self.assertIn("this._eventConcernsThisCard(data)", body)
        self.assertIn('"busy"', body)
        self.assertIn("data.terminal_reason || data.reason || state", body)
        self.assertIn("mirroredEndpointPeerLabel(data, this._cardPeerName())", body)
        self.assertIn(
            'this._captureEndReason("terminal", reason, data.actor || "remote", peer)',
            body,
        )

    def test_ha_softphone_terminal_label_uses_remote_peer(self) -> None:
        apply_snapshot = _method_body(self.source, "_applySoftphoneSnapshot")
        self.assertIn("terminalPeerLabel(snapshot)", apply_snapshot)

    def test_ha_softphone_dnd_status_outweighs_terminal_history(self) -> None:
        render = _method_body(self.source, "_render")
        idle_branch = render.split('case "idle":', 1)[1].split('case "calling":', 1)[0]
        self.assertLess(
            idle_branch.index("this._softphoneDnd"),
            idle_branch.index("this._lastEndInfo"),
        )
        self.assertIn('statusText = "Do Not Disturb"', idle_branch)
        self.assertIn("Incoming calls to Home Assistant are declined.", idle_branch)

    def test_ha_softphone_targets_come_from_shared_roster(self) -> None:
        body = _method_body(self.source, "_softphoneTargets")
        self.assertIn("this._rosterEntries", body)
        self.assertIn("this._targetFromRosterEntry(entry)", body)
        self.assertNotIn("filter", body)
        self.assertNotIn("_availableDevices", body)

    def test_ha_softphone_uses_the_central_roster_for_dialing(self) -> None:
        load = _method_body(self.source, "_loadSharedRoster")
        self.assertIn("roster_json", load)
        self.assertNotIn("softphone_targets_json", self.source)
        self.assertNotIn("entry.address || entry.sip_uri", self.source)
        self.assertNotIn("_isCallableRosterEntry", self.source)

    def test_shared_roster_is_not_reparsed_on_unrelated_hass_updates(self) -> None:
        load = _method_body(self.source, "_loadSharedRoster")
        self.assertIn("this._rosterSourceKey === sourceKey", load)
        self.assertIn("this._rosterSourceKey = sourceKey", load)
        self.assertLess(
            load.index("this._rosterSourceKey === sourceKey"),
            load.index("JSON.parse(raw)"),
        )

    def test_softphone_destination_options_are_not_rebuilt_on_call_state_renders(self) -> None:
        render = _method_body(self.source, "_renderSoftphoneDestinationSelect")
        self.assertIn("this._softphoneTargetOptionsKey === optionsKey", render)
        self.assertLess(
            render.index("this._softphoneTargetOptionsKey === optionsKey"),
            render.index("select.replaceChildren(...options)"),
        )

    def test_ha_softphone_group_controls_are_dynamic_backend_state(self) -> None:
        load = _method_body(self.source, "_loadSharedRoster")
        groups = _method_body(self.source, "_availableSoftphoneGroups")
        render = _method_body(self.source, "_render")
        permission = _method_body(self.source, "_canConfigureHaSoftphone")
        setter = _method_body(self.source, "async _setHaSoftphoneSettings")
        dnd = _method_body(self.source, "async _toggleDnd")
        self.assertIn("roster_json", load)
        self.assertIn("metadata?.group_type", groups)
        self.assertIn('"voip_stack", "set_ha_softphone_settings"', setter)
        self.assertIn('"voip_stack", "set_dnd"', dnd)
        self.assertNotIn('"voip_stack/set_ha_softphone_settings"', self.source)
        self.assertNotIn('"voip_stack/set_ha_softphone_dnd"', self.source)
        self.assertIn("...patch", setter)
        self.assertNotIn("extension: this._softphoneExtension", setter)
        self.assertIn('id = "ha-softphone-extension"', self.source)
        self.assertIn('type = "text"', self.source)
        self.assertIn('setAttribute("list", "ha-softphone-ring-group-options")', self.source)
        self.assertIn('setAttribute("list", "ha-softphone-conference-group-options")', self.source)
        self.assertNotIn("_populateGroupSelect", self.source)
        self.assertNotIn("conference_manager", self.source)
        self.assertNotIn("_ringConference", self.source)
        self.assertIn("this._hass?.user?.is_admin === true", permission)
        self.assertIn("this._canConfigureHaSoftphone()", render)
        self.assertIn("if (!this._canConfigureHaSoftphone())", setter)

    def test_disabled_logical_phone_is_not_rendered_as_callable(self) -> None:
        render = _method_body(self.source, "_render")
        self.assertIn("this._softphoneSnapshot?.enabled !== false", render)
        self.assertIn('statusText = "Phone unavailable"', render)
        disabled = render.split("if (!softphoneEnabled)", 1)[1].split(
            "else if", 1
        )[0]
        self.assertNotIn("showCall = true", disabled)

    def test_esp_mirror_settings_write_exposed_esp_entities(self) -> None:
        finder = _method_body(self.source, "async _findEntityIds")
        self.assertIn("e.auto_answer", finder)
        self.assertIn("e.dnd", finder)
        self.assertIn("e.voip_ring_groups", finder)
        self.assertIn("e.voip_conference_groups", finder)
        self.assertIn("e.voip_conference_ring", finder)
        self.assertIn("e.voip_extension", finder)
        self.assertIn("e.start_call_service", finder)
        self.assertNotIn("deviceInfo.route_id", finder)
        self.assertNotIn("`esphome.${deviceInfo.route_id}_start_call`", self.source)
        set_text = _method_body(self.source, "async _setTextEntity")
        set_switch = _method_body(self.source, "async _setSwitchEntity")
        group_setter = _method_body(self.source, "async _setGroupSetting")
        auto_answer = _method_body(self.source, "async _toggleAutoAnswer")
        self.assertIn('"text", "set_value"', set_text)
        self.assertIn('"switch", enabled ? "turn_on" : "turn_off"', set_switch)
        self.assertIn("async _setExtensionSetting", self.source)
        self.assertIn("this._extensionTextEntityId", self.source)
        self.assertIn("this._ringGroupsTextEntityId", group_setter)
        self.assertIn("this._conferenceGroupsTextEntityId", group_setter)
        self.assertIn("this._conferenceRingSwitchEntityId", group_setter)
        self.assertIn("this._autoAnswerSwitchEntityId", auto_answer)

    def test_ha_softphone_actions_target_only_the_ha_softphone(self) -> None:
        service_scope = _method_body(self.source, "_softphoneServiceScope")
        self.assertIn("device_id: deviceId", service_scope)
        self.assertNotIn("{ endpoint_id:", service_scope)

        answer = _method_body(self.source, "async _answerOnce")
        ha_answer = answer.split("if (softphoneAction)", 1)[1].split(
            'await this._pressEspButton(this._callButtonEntityId, "Call")', 1
        )[0]
        self.assertIn('"voip_stack", "answer"', ha_answer)
        self.assertIn("...this._softphoneServiceScope()", ha_answer)
        self.assertIn("call_id: callId", ha_answer)
        self.assertIn("await this._loadSoftphoneState()", ha_answer)
        self.assertNotIn('type: "voip_stack/answer"', ha_answer)
        self.assertNotIn("voipStackEngine.resumeSession(sessionInfo, HA_SOFTPHONE_DEVICE_ID", ha_answer)
        self.assertNotIn("this._sessionDeviceId()", ha_answer)

        decline = _method_body(self.source, "async _decline")
        ha_decline = decline.split("if (softphoneAction)", 1)[1].split("} else {", 1)[0]
        self.assertIn('voipStackEngine.terminateSoftphoneCall("decline"', ha_decline)
        self.assertIn("...this._softphoneServiceScope()", ha_decline)
        self.assertIn("call_id: callId", ha_decline)
        self.assertNotIn("this._sessionDeviceId()", ha_decline)

        hangup = _method_body(self.source, "async _hangup")
        softphone_hangup = hangup.split("if (wasSoftphone && callId)", 1)[1].split("} else if", 1)[0]
        self.assertIn('voipStackEngine.terminateSoftphoneCall("hangup"', softphone_hangup)
        self.assertIn("...this._softphoneServiceScope()", softphone_hangup)
        self.assertIn("call_id: callId", softphone_hangup)
        self.assertNotIn("this._sessionDeviceId()", softphone_hangup)

    def test_hangup_preempts_pending_outbound_start(self) -> None:
        render = _method_body(self.source, "_render")
        hangup = _method_body(self.source, "async _hangup")
        start = _method_body(self.source, "async _startCall")

        self.assertIn("els.hangupBtn.disabled = !canControl || this._stopping", render)
        self.assertNotIn("els.hangupBtn.disabled = buttonDisabled", render)
        self.assertIn('case "connecting":', render)
        self.assertIn("showHangup = true", render.split("if (this._starting)", 1)[1])
        self.assertIn("++this._callOperationId", hangup)
        self.assertIn("this._starting = false", hangup)
        self.assertIn("const operationId = ++this._callOperationId", start)
        self.assertIn("operationId === this._callOperationId", start)
        self.assertLess(
            start.index("const operationId = ++this._callOperationId"),
            start.index("await this._getDeviceInfo()"),
        )

    def test_ha_terminal_reason_is_transient_and_deduplicated(self) -> None:
        apply_snapshot = _method_body(self.source, "_applySoftphoneSnapshot")
        render = _method_body(self.source, "_render")

        self.assertIn("this._lastSoftphoneTerminalKey", apply_snapshot)
        self.assertIn("this._captureEndReason(", apply_snapshot)
        self.assertIn("this._isHaSoftphoneMode() && this._lastEndInfo", render)
        self.assertNotIn("this._softphoneSnapshot?.terminal_reason", render)

    def test_microphone_anti_alias_option_defaults_on_and_reaches_worklet(self) -> None:
        engine = ENGINE.read_text()
        processor = PROCESSOR.read_text()

        self.assertIn(
            'id = "ha-softphone-microphone-anti-alias-cb"',
            self.view_source,
        )
        self.assertIn("voip_microphone_anti_alias_", self.card_source)
        self.assertIn("return this._micAntiAliasEnabled", self.card_source)
        self.assertIn("microphone_anti_alias: this._microphoneAntiAliasEnabled()", self.card_source)
        self.assertIn("antiAlias: microphoneAntiAlias", AUDIO_SESSION.read_text())
        self.assertIn("this._audioSession.setup({ capture, playback, formats, microphoneAntiAlias }", engine)
        self.assertIn("microphone_anti_alias: this._microphoneAntiAlias", engine)
        self.assertIn("options?.processorOptions?.antiAlias !== false", processor)

    def test_phonebook_is_an_internal_main_card_mode(self) -> None:
        source = PHONEBOOK_CARD.read_text()
        self.assertIn('customElements.define("voip-stack-phonebook-view"', source)
        self.assertNotIn('customElements.define("voip-phonebook-card"', source)
        self.assertNotIn('type: "voip-phonebook-card"', source)
        self.assertIn('{ value: "phonebook",', self.editor_source)
        self.assertIn('this._isPhonebookMode()', self.source)
        self.assertIn('document.createElement("voip-stack-phonebook-view")', self.source)

    def test_phonebook_card_is_scrollable_safe_and_roster_driven(self) -> None:
        source = PHONEBOOK_CARD.read_text()
        self.assertIn('overflow-y: auto', source)
        self.assertIn('attributes?.roster_json', source)
        self.assertIn('localeCompare', source)
        self.assertIn('contact.enabled !== false', source)
        self.assertIn('link.href = `tel:', source)
        self.assertIn('name.textContent = this._name(contact)', source)
        self.assertNotIn("innerHTML", source)
        self.assertIn("background: transparent", source)
        self.assertNotIn("code-editor-background-color", source)

    def test_main_voip_module_loads_phonebook_card_with_same_cache_version(self) -> None:
        self.assertIn(
            'import(`./voip-phonebook-card.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`)',
            self.source,
        )

    def test_phone_cards_support_native_sections_resizing(self) -> None:
        grid = _method_body(self.source, "getGridOptions")
        self.assertIn("columns: 12", grid)
        self.assertIn("rows: 7", grid)
        self.assertIn("min_columns: 6", grid)
        self.assertIn("min_rows: 4", grid)
        self.assertIn("min_columns: 4", grid)
        self.assertIn("min_rows: 3", grid)
        self.assertEqual(grid.count("max_rows: 8"), 2)
        self.assertIn("new ResizeObserver(() => this._measureLayout())", self.source)
        self.assertIn("const width = card.clientWidth", self.source)
        self.assertIn("const height = card.clientHeight", self.source)
        self.assertIn('--voip-button-size', self.source)
        self.assertGreaterEqual(self.source.count('document.createElement("ha-card")'), 2)
        self.assertNotIn('const card = document.createElement("div")', self.source)
        self.assertIn("overflow-y: auto", self.source)
        self.assertIn("height: 100%", self.source)

    def test_phone_card_masonry_size_matches_default_sections_height(self) -> None:
        size = _method_body(self.source, "getCardSize")
        self.assertIn("return 7", size)

    def test_esp_mirror_does_not_render_sip_rtp_counters(self) -> None:
        render = _method_body(self.source, "_render")
        stats_branch = render.split("// Stats line", 1)[1].split("// Error", 1)[0]
        self.assertIn("this._isHaSoftphoneMode()", stats_branch)
        self.assertIn("voipStackEngine.statsText()", stats_branch)
        self.assertNotIn("voip_sip_snapshot", self.source)
        self.assertNotIn("rtp_tx_packets", self.source)
        self.assertNotIn("rtp_rx_packets", self.source)

    def test_ha_softphone_in_call_state_attaches_browser_audio(self) -> None:
        body = _method_body(self.source, "_onSoftphoneState")
        self.assertIn("if (!this._applySoftphoneSnapshot(state, context)) return;", body)
        self.assertIn("this._ensureHaSoftphoneAudioPath(state)", body)

    def test_terminal_ha_softphone_event_always_closes_engine(self) -> None:
        cleanup = _method_body(self.source, "_cleanupAfterTerminalSession")
        self.assertIn("voipStackEngine.active", cleanup)
        self.assertIn('voipStackEngine.close("terminal")', cleanup)
        self.assertNotIn("this._hasBrowserAudioPath()", cleanup)

    def test_deep_link_answer_handles_ha_softphone_session_ringing(self) -> None:
        apply_snapshot = _method_body(self.source, "_applySoftphoneSnapshot")
        self.assertIn("this._maybeAnswerFromUrl()", apply_snapshot)

        maybe_answer = _method_body(self.source, "_maybeAnswerFromUrl")
        self.assertNotIn("if (this._isHaSoftphoneMode() ||", maybe_answer)
        self.assertIn("if (!this._isHaSoftphoneMode()) return", maybe_answer)
        self.assertIn("phoneCallPresentation", maybe_answer)
        self.assertIn("snap.call_id", maybe_answer)
        self.assertIn("callId: String(snap.call_id)", maybe_answer)
        self.assertIn("requirePersistentPermission: false", maybe_answer)

    def test_softphone_actions_capture_call_identity_before_async_work(self) -> None:
        answer = _method_body(self.source, "async _answerOnce")
        coalesced = _method_body(self.source, "async _answer")
        self.assertLess(coalesced.index("const callId ="), coalesced.index("await "))
        self.assertIn("coalesceSoftphoneAnswer(endpointId, callId", coalesced)
        self.assertIn("this._sessionCallId() !== callId", coalesced)
        decline = _method_body(self.source, "async _decline")
        hangup = _method_body(self.source, "async _hangup")
        auto_answer = _method_body(self.source, "async _tryAutoAnswer")

        for body in (answer, decline, hangup):
            self.assertLess(body.index("const callId ="), body.index("await "))
            self.assertIn("const operationId = ++this._callOperationId", body)
        self.assertIn("this._sessionCallId() !== callId", answer)
        self.assertIn("this._sessionCallId() !== callId", decline)
        self.assertIn('voipStackEngine.terminateSoftphoneCall("hangup"', hangup)
        self.assertIn("voipStackEngine.suspendVideoForHangup(", hangup)
        self.assertLess(
            hangup.index("voipStackEngine.suspendVideoForHangup("),
            hangup.index("await voipStackEngine.terminateSoftphoneCall"),
        )
        self.assertNotIn('void voipStackEngine.close("hangup")', hangup)
        self.assertLess(auto_answer.index("const callId ="), auto_answer.index("await "))
        self.assertIn("this._sessionCallId() !== callId", auto_answer)
        self.assertIn("softphoneAction && isPagingAutoAnswer(this._softphoneSnapshot)", auto_answer)
        self.assertIn("await this._answer({ callId, videoPermission,", auto_answer)
        self.assertIn("...(pagingAutoAnswer ? { sendVideo: false } : {})", auto_answer)
        self.assertNotRegex(auto_answer, r"this\._autoAnswer\s*=")

    def _assert_outgoing_video_policy(self, start: str) -> None:
        self.assertIn("let { sendVideo, receiveVideo } = softphoneOutgoingVideoIntent(", start)
        self.assertIn("this._softphoneSnapshot || {}, target, options,", start)
        self.assertIn("sendVideo,", start)
        self.assertIn("receiveVideo,", start)

    def test_video_answer_preflights_camera_and_auto_answer_uses_page_check(self) -> None:
        answer = _method_body(self.source, "async _answerOnce")
        start = _method_body(self.source, "async _startHaSoftphoneCall")
        auto_answer = _method_body(self.source, "async _tryAutoAnswer")
        engine = (
            ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-engine.js"
        ).read_text()
        permission = _method_body(engine, "async prepareVideoCameraPermission")
        probe = _method_body(engine, "async _probeAutoAnswerMedia")

        self.assertIn("this._softphoneSnapshot?.send_video", answer)
        wants_video = answer.split("const wantsVideo = Boolean(", 1)[1].split(
            ");", 1
        )[0]
        self.assertNotIn("video_offered", wants_video)
        self._assert_outgoing_video_policy(start)
        self.assertIn("endpointId: this._getSoftphoneEndpointId()", answer)
        self.assertIn("endpointId: this._getSoftphoneEndpointId()", start)
        self.assertIn('voipStackEngine.checkAutoAnswerMedia("video")', auto_answer)
        self.assertIn("const requirePersistentPermission = options.requirePersistentPermission !== false;", auto_answer)
        self.assertIn("videoPermission = requirePersistentPermission", auto_answer)
        self.assertIn("voipStackEngine.prepareVideoCameraPermission({", auto_answer)
        self.assertIn("this._softphoneSnapshot?.send_video", auto_answer)
        # The Permissions API query moved from the camera preflight into the
        # page-wide Auto Answer probe, which then falls back to the preflight.
        self.assertIn("navigator.permissions?.query", probe)
        self.assertIn("this.prepareVideoCameraPermission()", probe)
        self.assertIn("navigator.mediaDevices.getUserMedia", permission)
        self.assertIn("track.stop()", permission)

    def test_outbound_video_uses_standard_sdp_negotiation(self) -> None:
        target = _method_body(self.source, "_targetFromRosterEntry")
        start = _method_body(self.source, "async _startHaSoftphoneCall")

        self.assertIn("targetFromRosterEntry(entry)", target)
        self._assert_outgoing_video_policy(start)

    def test_esp_video_send_control_is_discovered_from_its_switch(self) -> None:
        render = _method_body(self.source, "_render")
        toggle = _method_body(self.source, "async _toggleVideoCamera")

        self.assertIn("this._videoSendSwitchEntityId", render)
        self.assertIn("this._setSwitchEntity(this._videoSendSwitchEntityId, next)", toggle)

    def test_deep_link_answer_is_not_part_of_esp_mirror_state_updates(self) -> None:
        setter = _method_body(self.source, "set hass")
        self.assertNotIn("this._maybeAnswerFromUrl(newEspState)", setter)

    def test_reconfigure_discards_stale_device_entity_bindings(self) -> None:
        config = _method_body(self.source, "setConfig")
        reset = _method_body(self.source, "_resetDeviceBindings")
        finder = _method_body(self.source, "async _findEntityIds")
        resolver = _method_body(self.source, "async _getDeviceInfo")

        self.assertIn("oldSelector !== newSelector || oldMode !== newMode", config)
        self.assertIn("this._resetDeviceBindings()", config)
        self.assertIn('this._startCallService = ""', reset)
        self.assertIn('"_voipStateEntityId"', reset)
        self.assertIn("expectedSelector !== this._getConfigSelector()", finder)
        self.assertIn("expectedSelector !== this._getConfigSelector()", resolver)
        self.assertGreaterEqual(
            finder.count("expectedSelector !== this._getConfigSelector()"),
            2,
        )

    def test_existing_entity_and_device_card_bindings_remain_supported(self) -> None:
        """Pin old entity dashboards while new configs use Device Registry IDs."""

        selector = _method_body(self.source, "_getConfigSelector")
        device_id = _method_body(self.source, "_getConfigDeviceId")
        editor = _method_body(self.editor_source, "_deviceChanged")

        self.assertIn("this.config?.entity_id || this.config?.device_id", selector)
        self.assertIn("this._activeSessionDeviceId", device_id)
        self.assertIn("this._resolvedDeviceId || this._getConfigSelector()", device_id)
        self.assertIn("newConfig.device_id = deviceId", editor)
        self.assertIn("delete newConfig.entity_id", editor)
        self.assertIn('device_id: deviceId', self.source)

    def test_device_discovery_is_single_flight_with_bounded_startup_retry(self) -> None:
        finder = _method_body(self.source, "async _findEntityIds")
        scheduler = _method_body(self.source, "_scheduleDeviceBindingsLoad")
        resolver = _method_body(self.source, "async _getDeviceInfo")
        disconnect = _method_body(self.source, "disconnectedCallback")

        self.assertIn("this._deviceBindingsLoading || this._deviceBindingsRetryTimer", finder)
        self.assertIn("this._deviceBindingsLoading = true", finder)
        self.assertIn("this._deviceBindingsLoading = false", finder)
        self.assertIn("this._scheduleDeviceBindingsLoad()", finder)
        self.assertIn("this._deviceBindingsRetryTimer = setTimeout", scheduler)
        self.assertIn("this._isUnknownCommandError(err)", resolver)
        self.assertIn("clearTimeout(this._deviceBindingsRetryTimer)", disconnect)
        softphone_state = _method_body(self.source, "async _loadSoftphoneState")
        self.assertIn("const connection = this._hass.connection", softphone_state)
        self.assertIn("!this._isHaSoftphoneMode()", softphone_state)
        self.assertIn("this._hass?.connection !== connection", softphone_state)

    def test_detached_card_transfers_page_owned_media_without_reclaiming_ui(self) -> None:
        controller = _method_body(self.source, "_isSoftphoneController")
        config = _method_body(self.source, "setConfig")
        disconnect = _method_body(self.source, "disconnectedCallback")
        self.assertIn("this.isConnected", controller)
        self.assertIn('oldMode === "ha_softphone" && newMode !== "ha_softphone"', config)
        self.assertIn("voipStackEngine.releaseSoftphoneController(", config)
        self.assertIn("const oldRuntimeKey = this._softphoneRuntimeKey()", config)
        self.assertEqual(
            config.count("releaseSoftphoneController(this, oldRuntimeKey)"),
            2,
        )
        self.assertNotIn("oldEndpointId", config)
        self.assertIn("voipStackEngine.releaseVideoCanvas(this)", config)
        self.assertIn("this._unsubSoftphoneState()", config)
        start = _method_body(self.source, "async _startHaSoftphoneCall")
        answer = _method_body(self.source, "async _answer")
        self.assertNotIn("this._callOperationId++", disconnect)
        self.assertIn("shouldAbort: () => operationId !== this._callOperationId", start)
        self.assertNotIn("!this.isConnected", start)
        self.assertNotIn('reason: "superseded"', answer)
        hass_setter = _method_body(self.source, "set hass")
        connected = _method_body(self.source, "connectedCallback")
        self.assertIn("this.isConnected", hass_setter)
        self.assertIn("this._subscribeBusEvents()", connected)
        self.assertNotIn("this._loadSoftphoneState()", connected)
        self.assertNotIn("this._loadSoftphoneState()", hass_setter)
        self.assertIn("this._render()", connected)

    def test_active_panel_does_not_label_answering_as_in_call(self) -> None:
        render = _method_body(self.source, "_render")
        self.assertIn('normalizedState === "answering"', render)
        self.assertIn('? "Answering"', render)
        self.assertIn('normalizedState === "terminating"', render)
        self.assertIn('case "terminating":', render)
        self.assertIn('statusText = "Ending call..."', render)

    def test_anonymous_incoming_calls_ring_and_receive_only_autoanswer_needs_no_mic(self) -> None:
        incoming = _method_body(self.source, "_isIncomingSoftphoneRing")
        ringtone = _method_body(self.source, "_syncRingtoneRequest")
        autoanswer = _method_body(self.source, "async _tryAutoAnswer")
        self.assertNotIn("_getCallerName", incoming)
        self.assertIn("this._softphoneSnapshot?.call_id", incoming)
        self.assertNotIn("!this._autoAnswer", ringtone)
        self.assertIn('["sendonly", "sendrecv"].includes(audioDirection)', autoanswer)
        # Receive-only audio skips the microphone check, and ESP mirror cards
        # skip it too because they answer on the ESP.
        self.assertIn(
            "softphoneAction && requirePersistentPermission && needsMicrophone",
            autoanswer,
        )

    def test_frontend_has_no_esp_call_control_ws_commands(self) -> None:
        engine = (ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-engine.js").read_text()
        # AudioWorklet MessagePorts own their local processor lifetime. Their
        # commands are distinct from WebSocket/ESP call-control messages.
        message_port_calls = re.compile(r"\b[\w.]+\.port\.postMessage\(\s*\{[^{}]*\}\s*\)")
        websocket_source = message_port_calls.sub("", engine)
        local_stop = 'node.port.postMessage({ type: "stop" })'
        forbidden_stop = 'this._ws.send(JSON.stringify({ type: "stop" }))'
        self.assertNotIn('type: "stop"', message_port_calls.sub("", local_stop))
        self.assertIn('type: "stop"', message_port_calls.sub("", forbidden_stop))
        self.assertIn('type: "stop"', message_port_calls.sub("", local_stop + ";" + forbidden_stop))
        for token in (
            "ENGINE_TRANSITIONS",
            "startP2P",
            "answerEspCall",
            "answerHaSoftphone",
            'this._setState("CALLING")',
            'this._setState("RINGING")',
            'type: "start"',
            'type: "answer"',
            'type: "stop"',
            'type: "hangup"',
            "answer_esp_call",
        ):
            self.assertNotIn(token, websocket_source if token.startswith("type:") else engine)

    def test_ha_softphone_browser_audio_survives_hidden_tabs(self) -> None:
        engine = (ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-engine.js").read_text()
        self.assertNotIn("hidden_timeout", engine)
        self.assertNotIn('document.addEventListener("visibilitychange"', engine)

    def test_browser_audio_websocket_is_bounded_and_stale_close_is_isolated(self) -> None:
        engine = (ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-engine.js").read_text()
        playback = (
            ROOT
            / "custom_components"
            / "voip_stack"
            / "frontend"
            / "voip-stack-playback-processor.js"
        ).read_text()
        capture = (
            ROOT
            / "custom_components"
            / "voip_stack"
            / "frontend"
            / "voip-stack-processor.js"
        ).read_text()

        self.assertIn("socket.bufferedAmount >= maxBufferedBytes", AUDIO_SESSION.read_text())
        self.assertIn("this._stats.tx_dropped++", engine)
        self.assertIn("if (this._ws !== ws) return", engine)
        self.assertIn("if (this._connectPromise === connectPromise)", engine)
        self.assertIn("connectGeneration !== this._connectGeneration ||", engine)
        self.assertIn("this._deviceId !== deviceId ||", engine)
        self.assertIn("this._callId !== wantedCallId", engine)
        self.assertIn("Audio WebSocket superseded before connect", engine)
        self.assertIn("const callId = String(reply?.call_id || \"\")", engine)
        self.assertIn("await this._connect(deviceId, callId, endpointId,", engine)
        setup = _method_body(engine, "async _setupAudioOrAbort")
        self.assertIn("let connected = false", setup)
        self.assertIn("connected = true", setup)
        self.assertIn("if (!connected)", setup)
        self.assertIn("this._mediaAttachOwnedByOther(beforeAttach, callId)", setup)
        self.assertIn("this._mediaAttachOwnedByOther(afterFailure, callId)", setup)
        self.assertIn("this.releaseSoftphoneSession(callId, endpointId)", setup)
        # The runtime ownership witness holds close() pending and verifies the
        # completion barrier independently of how its promise is spelled here.
        self.assertIn('this.close("media_attach_conflict")', setup)
        self.assertLess(
            setup.index("if (!connected)"),
            setup.index('reason: "media_incompatible"'),
        )
        self.assertIn("!!deviceId &&", setup)
        self.assertIn("!!endpointId &&", setup)
        self.assertIn("this._endpointId === endpointId", setup)
        self.assertIn("this._callId === callId", setup)
        self.assertNotIn("raw.slice(1)", engine)
        self.assertNotIn("raw.slice(1)", AUDIO_SESSION.read_text())
        self.assertIn("byteOffset: 1", AUDIO_SESSION.read_text())
        self.assertIn("new DataView(buffer, byteOffset, frameBytes)", playback)
        self.assertIn("this._dropFrames = this._maxStartFrames + 1", playback)
        self.assertRegex(playback, r"if \(underrunThisQuantum\) \{\s*this\._started = false;")
        self.assertIn('pcmFormat === "s24le_in_s32") return view.getInt32(offset, true) / 8388608', playback)
        self.assertIn("s * 0x800000 : s * 0x7fffff", capture)
        self.assertNotIn("0x7fffff00", capture)
        self.assertIn("await this.resumeSession(mediaInfo, deviceId", engine)
        self.assertNotIn("const previousAttach = this._sessionAttachPromise", engine)
        self.assertNotIn("if (previousAttach) await previousAttach.catch", engine)
        # Identity and pending-operation authority share one predicate. Pin
        # both conditions and its async fences, not an inline spelling that
        # may occur in an unrelated branch. Runtime witnesses exercise the
        # retired setup and replacement socket with the same Call-ID.
        attach_current = _method_body(engine, "_isSessionAttachCurrent")
        self.assertRegex(
            attach_current,
            r"return\s+!attachKey\s*\|\|\s*\(\s*"
            r"this\._sessionAttachKey\s*===\s*attachKey\s*&&\s*"
            r"\(\s*!attachKey\.operation\s*\|\|\s*"
            r"attachKey\.operation\.isCurrent\(\)\s*\)\s*\)\s*;",
        )
        attach_fence = r"if\s*\(!this\._isSessionAttachCurrent\(attachKey\)\)\s*return;"
        resume = _method_body(engine, "async resumeSession")
        deferred_attach = resume.split("const attachPromise =", 1)[1].split(
            "const trackedPromise =", 1
        )[0]
        self.assertRegex(
            deferred_attach,
            attach_fence + r"\s*return this\._resumeSessionLocked\(",
        )
        locked = _method_body(engine, "async _resumeSessionLocked")
        self.assertRegex(locked, r"await this\._waitForMediaCleanup\(\);\s*" + attach_fence)
        after_attach = locked.split("await this._setupAudioOrAbort(", 1)[1]
        self.assertRegex(after_attach.split("this._setState(", 1)[0], attach_fence)
        setup = _method_body(engine, "async _setupAudioOrAbort")
        self.assertIn("const isCurrent = () => this._isSessionAttachCurrent(attachKey)", setup)
        self.assertIn("await this._setupAudio(", setup)
        self.assertIn("selected_tx_format: negotiated?.selected_tx_format || negotiated?.tx_format", setup)
        self.assertIn("selected_rx_format: negotiated?.selected_rx_format || negotiated?.rx_format", setup)
        after_setup = setup.split("await this._setupAudio(", 1)[1]
        setup_fence = r"if\s*\(!isCurrent\(\)\)\s*(?:\{\s*)?return false;"
        before_reconcile, after_reconcile = after_setup.split(
            "await this._reconcileAudioMedia(", 1
        )
        self.assertRegex(before_reconcile, setup_fence)
        self.assertRegex(after_reconcile.split("this._ws.send(", 1)[0], setup_fence)
        self.assertNotIn('await this.close("superseded", true)', after_setup)
        self.assertIn('await this.close("switch", true, true, preserveVideo)', engine)
        self.assertIn("const connectGeneration = ++this._connectGeneration", engine)
        self.assertIn("connectGeneration !== this._connectGeneration", engine)
        self.assertIn('if (!preserveAttach) this._sessionAttachKey = ""', engine)
        self.assertIn("if (this._sessionAttachPromise !== trackedPromise) return", engine)
        self.assertIn("const audioCleanup = this._cleanupAudio", engine)
        self.assertIn("await settleWithin(Promise.allSettled([", engine)
        self.assertIn("previousCleanup || Promise.resolve()", engine)
        self.assertIn("MEDIA_CLEANUP_TIMEOUT_MS", AUDIO_SESSION.read_text())
        self.assertIn("await this._waitForMediaCleanup()", engine)
        self.assertIn("this._mediaCleanupPromise = currentCleanup", engine)
        self.assertIn("get mediaCleanupPending()", engine)
        self.assertIn("(this._video.active || this._video.callId)", engine)

    def test_browser_audio_applies_negotiated_direction_and_media_updates(self) -> None:
        engine = (
            ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-engine.js"
        ).read_text()
        media_model = (
            ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-media-model.js"
        ).read_text()
        self.assertIn('this._audioDirection = "sendrecv"', engine)
        self.assertIn("negotiated?.audio_direction", engine)
        self.assertIn("this._audioSession.send(buffer, this._ws, this._canSendAudio(), this._microphoneMuted)", engine)
        self.assertIn("!canSend", AUDIO_SESSION.read_text())
        self.assertIn("this._audioSession.receive(event.data, this._canReceiveAudio())", engine)
        self.assertIn("!canReceive", AUDIO_SESSION.read_text())
        self.assertIn("void this._reconcileAudioMedia(msg)", engine)
        self.assertIn("desiredAudioPaths(audioMode, audioDirection)", engine)
        self.assertIn("Audio WebSocket negotiation timed out", engine)
        self.assertIn('"sendrecv", "sendonly", "recvonly", "inactive"', media_model)

    def test_dynamic_call_controls_expose_accessible_state(self) -> None:
        source = self.source
        self.assertIn('statusRow.setAttribute("aria-live", "polite")', source)
        self.assertIn('err.setAttribute("role", "alert")', source)
        self.assertIn(
            'prevBtn.setAttribute("aria-label", translate("Previous destination"))',
            source,
        )
        self.assertIn(
            'nextBtn.setAttribute("aria-label", translate("Next destination"))',
            source,
        )
        self.assertIn('els.keypadBtn.setAttribute("aria-expanded"', source)
        self.assertIn('els.settingsBtn.setAttribute("aria-expanded"', source)

    def test_ring_group_mirror_replaces_group_with_answering_endpoint(self) -> None:
        source = CARD.read_text()
        handler = _method_body(source, "_onMirroredBridgeStateEvent")
        self.assertIn('isEstablishedCallState(state) || state === "answering"', handler)
        self.assertIn('export function isEstablishedCallState(state)', self.model_source)
        self.assertIn('["in_call", "held"].includes(', self.model_source)
        self.assertIn("mirroredEndpointPeerLabel", handler)
        self.assertIn('this._mirroredConnectedPeer = ""', handler)
        self.assertIn(
            "(!this._isHaSoftphoneMode() && this._mirroredConnectedPeer)",
            source,
        )

    def test_softphone_native_contact_popup_keeps_readable_system_contrast(self) -> None:
        source = self.view_source
        self.assertIn(".destination-select option {", source)
        self.assertIn("color: CanvasText;", source)
        self.assertIn("background-color: Canvas;", source)

    def test_editor_lists_mirrors_and_logical_softphones_and_cleans_retry_timer(self) -> None:
        editor = self.editor_source
        self.assertIn("const selectableDevices = this._devices.filter", editor)
        self.assertIn("this._isSoftphoneDevice(device)", editor)
        self.assertNotIn("newConfig.endpoint_id = selected.endpoint_id", editor)
        self.assertIn("Preferred SIP account", editor)
        self.assertIn("normaliseCardConfig(config)", editor)
        self.assertIn("const configuredMissingPhone = configuredDeviceId", editor)
        self.assertIn('this._t("Missing phone")', editor)
        self.assertIn('document.createElement("ha-form")', editor)
        self.assertIn('visible: controlVisible', editor)
        self.assertIn("disconnectedCallback()", editor)
        self.assertIn("clearTimeout(this._devicesRetryTimer)", editor)
        self.assertIn(
            'if (!window.customCards.some(card => card.type === "voip-stack-card"))',
            self.source,
        )

    def test_main_card_loads_editor_with_same_cache_version(self) -> None:
        self.assertIn(
            'import(`./voip-stack-card-editor.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`)',
            self.source,
        )

    def test_softphone_media_ownership_survives_card_recreation_in_same_tab(self) -> None:
        engine = (ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-engine.js").read_text()
        self.assertIn('const SOFTPHONE_MEDIA_SESSIONS_KEY = "voip_stack_owned_softphone_calls"', engine)
        self.assertIn('const MEDIA_CLIENT_GLOBAL_KEY = "__voipStackMediaClientId"', engine)
        self.assertIn('const MEDIA_CLIENT_SESSION_KEY = "voip_stack_media_client_id"', engine)
        self.assertIn("globalThis[MEDIA_CLIENT_GLOBAL_KEY]", engine)
        self.assertIn("sessionStorage.getItem(MEDIA_CLIENT_SESSION_KEY)", engine)
        self.assertIn("sessionStorage.setItem(MEDIA_CLIENT_SESSION_KEY", engine)
        self.assertIn("client_id=${encodeURIComponent(this._mediaClientId)}", engine)
        self.assertIn("sessionStorage.getItem(SOFTPHONE_MEDIA_SESSIONS_KEY)", engine)
        self.assertIn("sessionStorage.setItem(SOFTPHONE_MEDIA_SESSIONS_KEY", engine)
        self.assertIn("sessionStorage.removeItem(SOFTPHONE_MEDIA_SESSIONS_KEY)", engine)
        self.assertIn("ownsSoftphoneSession(callId, endpointId", engine)
        self.assertIn("releaseSoftphoneSession(callId = \"\", endpointId", engine)
        self.assertIn("_cleanupAfterTerminalSession(snapshot)", self.source)
        state_loader = self.source.split("async _loadSoftphoneState()", 1)[1].split(
            "_cycleSoftphoneTarget(", 1
        )[0]
        self.assertIn(
            "this._ensureHaSoftphoneAudioPath(this._softphoneSnapshot || snapshot)",
            state_loader,
        )

    def test_sip_video_keeps_send_and_receive_paths_independent(self) -> None:
        video = (
            ROOT
            / "custom_components"
            / "voip_stack"
            / "frontend"
            / "voip-stack-video.js"
        ).read_text()
        engine = (ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-engine.js").read_text()
        self.assertIn("window.isSecureContext", video)
        self.assertIn("MAX_PENDING_DECODE_BYTES", VIDEO_RECEIVER.read_text())
        self.assertIn("MAX_DECODE_QUEUE_FRAMES", VIDEO_RECEIVER.read_text())
        self.assertIn("this._decoder.decodeQueueSize", VIDEO_RECEIVER.read_text())
        self.assertIn("this._dropUntilKeyFrame", VIDEO_RECEIVER.read_text())
        self.assertIn('type: "request_key_frame"', video)
        self.assertIn("this._canReceive = true", video)
        self.assertIn("this._canSend = true", video)
        self.assertIn("if (!usablePaths)", video)
        self.assertIn("partial media support", video)
        self.assertIn("async _cleanupSender()", VIDEO_SENDER.read_text())
        self.assertIn("_cleanupReceiver()", VIDEO_RECEIVER.read_text())
        self.assertIn("new Worker(this._workerUrl()", VIDEO_SENDER.read_text())
        self.assertIn("new Worker(this._workerUrl()", VIDEO_RECEIVER.read_text())
        self.assertIn("requestAnimationFrame", VIDEO_RECEIVER.read_text())
        self.assertIn("MEDIA_CLEANUP_TIMEOUT_MS", VIDEO_CODECS.read_text())
        self.assertIn("this._generation", video)
        self.assertIn("SIP video session was superseded", video)
        self.assertIn("get videoVisible()", engine)
        self.assertIn("voipStackEngine.videoVisible", self.source)
        self.assertIn("ha-card.card.video-active > .button-container", self.source)
        self.assertIn("void this._ensureVideo(statePayload)", engine)
        self.assertIn("this._videoAttachGeneration", engine)
        self.assertIn("this._videoAttachPromise", engine)
        self.assertIn("this._videoAttachCallId === wantedCallId", engine)
        self.assertIn("video.callId === wantedCallId", engine)
        self.assertIn("import(`./voip-stack-video.js", engine)
        self.assertNotIn('from "./voip-stack-video.js"', engine)

    def test_sip_video_layout_is_bounded_and_responsive(self) -> None:
        self.assertIn(".card.video-active { overflow: hidden;", self.source)
        self.assertIn(
            ".card > :where(:not(.video-canvas):not(.native-camera):not(.video-shade))",
            self.source,
        )
        self.assertNotIn(
            ".card > :not(.video-canvas):not(.native-camera):not(.video-shade)",
            self.source,
        )
        self.assertIn("ha-card.card.video-active > .button-container", self.source)
        self.assertIn("width: 100%;", self.source)
        self.assertIn(".video-active .voip-button.hangup {", self.source)
        self.assertIn("box-sizing: border-box;", self.source)
        self.assertIn("overflow: hidden;", self.source)
        self.assertIn(".video-active .hangup-copy {", self.source)
        self.assertIn("flex: 1 1 auto;", self.source)
        self.assertIn("min-width: 0;", self.source)
        self.assertIn(".video-active .hangup-peer {", self.source)
        self.assertIn("text-overflow: ellipsis;", self.source)
        self.assertIn("object-fit: contain", self.source)
        self.assertIn("max-width: 100%", self.source)
        self.assertNotIn("video-auto-height", self.source)
        self.assertNotIn("aspect-ratio: 16 / 9", self.source)
        self.assertIn(".video-active .hangup-stats:not([hidden]) {", self.source)
        self.assertIn("text-overflow: ellipsis;", self.source)
        self.assertNotIn(".video-active .stats.video-debug {", self.source)
        render = _method_body(self.source, "_render")
        self.assertIn("this.config?.show_extended_info", render)
        self.assertIn("els.hangupStats.hidden = !showVideoStats", render)

    def test_video_hangup_bar_tracks_the_real_call_phase(self) -> None:
        render = _method_body(self.source, "_render")
        self.assertIn("els.hangupState.textContent", render)
        self.assertIn('? "Ending"', render)
        self.assertIn('? "Calling"', render)
        self.assertIn('normalizedState === "remote_ringing"', render)
        self.assertIn('? "Ringing"', render)
        self.assertIn(': "In call"', render)
        self.assertIn(
            "answerBtn, declineBtn, hangupBtn, hangupState, hangupPeer, hangupStats, hangupDuration",
            self.source,
        )

    def test_video_negotiation_failure_is_extended_information_only(self) -> None:
        render = _method_body(self.source, "_render")
        marker = 'statusReason = `Video unavailable: ${videoFailureReason}`;'
        before_marker = render[: render.index(marker)]
        condition = before_marker[before_marker.rfind("if (") :]
        self.assertIn("this.config?.show_extended_info", condition)

if __name__ == "__main__":
    unittest.main()


def test_video_mode_style_rules_are_complete():
    """Removing a declaration at the end of a selector list silently merges the list into the
    next rule. That un-hid the title and the status during video and laid them over the hang up
    bar, so the button needed several taps."""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack" / "frontend"
              / "voip-stack-card-view.js").read_text()
    assert ".video-active .status-reason { display: none; }" in source
    assert ".video-active .stats { color: white;" in source
    assert ".video-active .status-reason,\n      .header {" not in source
    assert ".video-active .stats,\n      ha-card.card.video-active > .button-container {" not in source
