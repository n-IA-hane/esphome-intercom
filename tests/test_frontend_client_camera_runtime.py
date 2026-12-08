"""Each browser owns its camera intent independently of the shared account."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest


FRONTEND = Path(__file__).resolve().parents[1] / "custom_components/voip_stack/frontend"


@pytest.mark.js_runtime
@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
def test_two_browser_clients_keep_camera_choice_out_of_the_shared_account():
    script = r"""
import assert from 'node:assert/strict';
import {BrowserMediaDevices} from DEVICES;
import {PhoneCommands} from COMMANDS;
globalThis.CustomEvent ||= class extends Event {
  constructor(type, options) { super(type); this.detail = options?.detail; }
};
const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) || null,
    setItem: (key, value) => values.set(key, value), values};
};
const storageA = storage(), storageB = storage();
const clientA = new BrowserMediaDevices({storage: storageA, mediaDevices: null});
const clientB = new BrowserMediaDevices({storage: storageB, mediaDevices: null});
assert.equal(clientA.cameraSendEnabled(), false);
assert.equal(clientB.cameraSendEnabled(), false);
clientA.setCameraSendEnabled(true);
clientA.commit('audioinput', 'microphone-A');
assert.equal(clientA.cameraSendEnabled(), true);
assert.equal(clientB.cameraSendEnabled(), false);
assert.equal(storageB.values.size, 0, 'Client A never writes client B storage');

function commands(client, identifier, legacyPreference) {
  const owner = {device_id: 'shared-account', endpoint_id: 'browser:shared', browser_client: true};
  let state = {...owner, state: 'idle', can_control: true, capabilities: ['audio', 'video'],
    video_camera_send_enabled: true, send_video: legacyPreference};
  const requests = [];
  const command = new PhoneCommands({
    accounts: {isBrowser: () => true, info: () => owner, read: async () => ({...state}),
      current: () => state, cached: () => state},
    control: {
      rpc: async request => {
        requests.push({service: request.service, data: request.service_data});
        return {response: {...owner, state: 'calling', call_id: identifier + '-outgoing',
          generation: 1, can_attach_media: false}};
      },
      service: async (service, data) => requests.push({service, data}),
    },
    document: {identifier: () => identifier, newRequestId: () => identifier + '-request',
      retain: async () => {}, associated: () => false, suspended: () => false},
    media: {cameraPreference: () => client.cameraSendEnabled(),
      acquireIntent: () => true, releaseIntent() {}, prepareAudio: async () => {},
      waitCleanup: async () => {}, resetStats() {}, preparePending: () => null,
      claim() {}, sync: async () => {}, idle() {}},
    onChange() {}, onError(error) { throw error; },
  });
  return {command, owner, requests,
    ring() { state = {...state, state: 'ringing', direction: 'incoming', call_id: identifier + '-incoming',
      generation: 7, dial_id: 12, can_answer: true, audio_direction: 'sendrecv'}; return state; }};
}
for (const legacyPreference of [false, true]) {
  for (const [client, identifier, expected] of [[clientA, 'client-A', true], [clientB, 'client-B', false]]) {
    const {command, owner, requests, ring} = commands(client, identifier, legacyPreference);
    await command.originate(owner, {name: 'Peer', capabilities: ['audio', 'video']});
    assert.equal(requests[0].service, 'call');
    assert.equal(requests[0].data.send_video, expected,
      'Start uses this client choice, including when legacy account value disagrees');
    assert.equal(requests[0].data.receive_video, true, 'Remote video remains automatic');
    assert.equal(requests[0].data.media_client_id, identifier);
    await command.answer(owner, ring());
    assert.equal(requests[1].service, 'answer');
    assert.equal(requests[1].data.send_video, expected,
      'Answer cannot leak another client or legacy account camera choice');
    assert.equal(requests[1].data.media_client_id, identifier);
    assert.equal(requests[1].data.expected_generation, 7);
    assert.equal(requests[1].data.dial_id, 12);
    assert.equal(requests.some(r => r.service === 'set_send_video'), false);
    assert.equal(command.pendingCount, 0);
    assert.equal(command.answerCount, 0);
  }
}
assert.equal(new BrowserMediaDevices({storage: storageA}).cameraSendEnabled(), true);
assert.equal(new BrowserMediaDevices({storage: storageB}).cameraSendEnabled(), false);
clientA.setCameraSendEnabled(false);
clientB.setCameraSendEnabled(true);
assert.equal(new BrowserMediaDevices({storage: storageA}).cameraSendEnabled(), false);
assert.equal(new BrowserMediaDevices({storage: storageB}).cameraSendEnabled(), true);
""".replace("DEVICES", json.dumps((FRONTEND / "voip-stack-media-devices.js").as_uri())).replace(
        "COMMANDS", json.dumps((FRONTEND / "voip-stack-phone-commands.js").as_uri())
    )
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
