"""Run the production queue controls and call-specific paging answer methods."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.js_runtime
FRONTEND = Path(__file__).resolve().parents[1] / "custom_components/voip_stack/frontend"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_queue_controls_and_paging_answer_use_existing_phone_owners():
    source = (FRONTEND / "voip-stack-card.js").read_text()
    methods = []
    for name in ("_setGroupSetting", "_setQueueAgentState"):
        start = source.find("  " + name + "(")
        if start < 0:
            start = source.index("  async " + name + "(")
        end = source.index("\n  }", start) + len("\n  }")
        methods.append(source[start:end])
    script = '''
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const {availableQueueNames, queueDeclarationText, isPagingAutoAnswer, phoneCallPresentation} = await import(pathToFileURL(MODEL));
const _voip_log = {info() {}};
let permissionRequests = 0;
const voipStackEngine = {checkAutoAnswerMedia() { permissionRequests++; throw Error('Unexpected capture permission'); }};
const Card = class { METHODS };
const card = new Card();
const services = [], textChanges = [], answers = [];
let refreshes = 0;
Object.assign(card, {
 _hass: {async callService(domain, service, data) {services.push([domain, service, data]);}},
 _isHaSoftphoneMode: () => true,
 _getSoftphoneEndpointId: () => 'browser:desk',
 _getConfigDeviceId: () => 'esp-device',
 _loadSoftphoneState: async () => {refreshes++;},
 _setTextEntity: async (entity, value) => {textChanges.push([entity, value]);},
 _queuesTextEntityId: 'text.esp_voip_queues',
 _showError: message => {throw Error(message);},
 _render() {}, _isSoftphoneController: () => true,
 _otherPhoneHasLocalMedia: () => false,
 _sessionCallId: () => card._softphoneSnapshot.call_id,
 _softphoneSupportsVideo: () => true,
 _answer: async options => answers.push(options),
 _lifecycleGeneration: 1, _autoAnswer: false,
});
await card._setGroupSetting('queues', 'New queue, 700');
assert.deepEqual(services[0], ['voip_stack','set_phone_queues',{phone:'browser:desk',queues:'New queue, 700'}]);
assert.equal(refreshes, 1);
await card._setQueueAgentState('support', 'logged_out');
assert.deepEqual(services[1], ['voip_stack','set_queue_agent_state',{phone:'browser:desk',queue:'support',state:'logged_out'}]);
assert.equal(card._routingSettingsBusy, false);
card._isHaSoftphoneMode = () => false;
await card._setGroupSetting('queues', '700');
assert.deepEqual(textChanges, []);
assert.deepEqual(services[2], ['voip_stack','set_phone_queues',{phone:'esp-device',queues:'700'}]);
await card._setGroupSetting('ring_group', 'New ring');
assert.deepEqual(services[3], ['voip_stack','set_phone_memberships',{phone:'esp-device',field:'ring_group',value:'New ring'}]);
assert.equal(queueDeclarationText(['Support','700']), 'Support, 700');
assert.deepEqual(availableQueueNames([{name:'Support',metadata:{virtual_endpoint:'queue'}},
 {name:'Ring',metadata:{group_type:'ring'}}, {name:'Disabled',enabled:false,metadata:{virtual_endpoint:'queue'}}]), ['Support']);

const paging = {state:'ringing', direction:'incoming', call_id:'page', announcement_id:'job',
 answer_mode:'auto', audio_direction:'recvonly'};
assert.equal(isPagingAutoAnswer(paging),true);
assert.equal(isPagingAutoAnswer({...paging,answer_mode:'manual'}),false);
assert.equal(isPagingAutoAnswer({...paging,audio_direction:'sendrecv'}),false);
// Runtime automatic answer, no-microphone paging and late permission disposal
// now execute through the actual engine in test_frontend_document_runtime.py.
console.log('queue and paging runtime contracts passed');
'''.replace("MODEL", json.dumps(str(FRONTEND / "voip-stack-card-model.js"))).replace("METHODS", "\n".join(methods))
    result = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
