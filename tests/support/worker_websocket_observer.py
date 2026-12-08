"""Public synchronous CDP observation of page and DedicatedWorker WebSockets.

Install before navigation. New workers briefly pause for Network.enable, then
resume immediately after its nested CDP acknowledgement. The page CDPSession
belongs to the caller. No URL authentication material is retained.
"""

import json
import re
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TARGET_RETIREMENT_TIMEOUT_SECONDS = 0.75


# Shared by synchronous and asynchronous CDP operators. Only the initial audio
# connect message is held; its original arguments and credentials stay in RAM.
AUDIO_WORKER_FENCE_SCRIPT = r"""(() => {
  const NativeWorker = globalThis.Worker;
  const rows = new Map(); let sequence = 0, closed = false;
  const isAudio = url => new URL(url, location.href).pathname.endsWith('/voip-stack-audio-transport-worker.js');
  const Wrapped = new Proxy(NativeWorker, {construct(target, args, newTarget) {
    const worker = Reflect.construct(target, args, newTarget);
    if (!isAudio(args[0])) return worker;
    const row = {id: ++sequence, worker, url: new URL(args[0], location.href).href,
      released: false, discarded: false, pending: null, connectCount: 0,
      post: worker.postMessage, terminate: worker.terminate};
    rows.set(row.id, row);
    worker.postMessage = function(...values) {
      if (values[0]?.type === 'connect') {
        if (row.discarded || closed) return;
        row.connectCount++;
        if (row.connectCount !== 1) throw Error('Duplicate observed audio startup connect');
        if (!row.released) { row.pending = values; return; }
      } else if (values[0]?.type === 'close' && !row.released) {
        row.discarded = true; row.pending = null;
      }
      return Reflect.apply(row.post, this, values);
    };
    worker.terminate = function(...values) {
      row.discarded = true; row.pending = null;
      return Reflect.apply(row.terminate, this, values);
    };
    return worker;
  }});
  globalThis.Worker = Wrapped;
  globalThis.__voipAudioWorkerObservation = {
    release(url) {
      const candidates = [...rows.values()].filter(row => row.url === url && !row.released && !row.discarded);
      if (candidates.length !== 1) return {status: 'unmatched', count: candidates.length};
      const row = candidates[0]; row.released = true;
      const pending = row.pending; row.pending = null;
      if (pending) Reflect.apply(row.post, row.worker, pending);
      return {status: 'released', creation: row.id, connectSent: !!pending};
    },
    close() {
      closed = true;
      if (globalThis.Worker === Wrapped) globalThis.Worker = NativeWorker;
      for (const row of rows.values()) {
        row.pending = null;
        if (!row.released && !row.discarded) {
          row.discarded = true;
          Reflect.apply(row.post, row.worker, [{type: 'close'}]);
        }
        if (row.released) row.worker.postMessage = row.post;
        row.worker.terminate = row.terminate;
      }
    }
  };
})();"""

AUDIO_WORKER_FENCE_CLOSE_EXPRESSION = 'globalThis.__voipAudioWorkerObservation?.close()'


def audio_worker_fence_release_expression(worker_url):
    return 'globalThis.__voipAudioWorkerObservation?.release(' + json.dumps(worker_url) + ')'


class WorkerWebSocketObservationError(RuntimeError):
    """The public worker observation protocol failed."""


def _safe_url(value):
    parts = urlsplit(value)
    host = parts.hostname or ''
    if ':' in host:
        host = '[' + host + ']'
    if parts.port is not None:
        host += ':' + str(parts.port)
    query = urlencode([(key, value) for key, value in parse_qsl(parts.query)
                       if key in {'call_id', 'endpoint_id', 'client_id', 'generation'}])
    return urlunsplit((parts.scheme, host, parts.path, query, ''))


class WorkerWebSocketObserver:
    def __init__(self, cdp, *, created=None, frame_sent=None, frame_received=None, closed=None):
        self.cdp = cdp
        self.callbacks = {'Network.webSocketCreated': created,
                          'Network.webSocketFrameSent': frame_sent,
                          'Network.webSocketFrameReceived': frame_received,
                          'Network.webSocketClosed': closed}
        self.errors = []
        self.startup = []
        self._sessions = {}
        self._worker_urls = {}
        self._retiring = {}
        self._destroyed_targets = set()
        self._pending = {}
        self._sockets = {}
        self._sequence = 0
        self._closing = False
        self._closed = False
        self._fence_script_id = None
        self._listeners = {
            'Target.attachedToTarget': self._attached,
            'Target.receivedMessageFromTarget': self._received,
            'Target.detachedFromTarget': self._detached,
            'Target.targetDestroyed': self._destroyed,
        }
        for method in (*self.callbacks, 'Network.webSocketHandshakeResponseReceived'):
            self._listeners[method] = lambda event, method=method: self._event(None, method, event)
        for name, listener in self._listeners.items():
            cdp.on(name, listener)
        try:
            cdp.send('Page.enable')
            self._fence_script_id = cdp.send('Page.addScriptToEvaluateOnNewDocument', {
                'source': AUDIO_WORKER_FENCE_SCRIPT})['identifier']
            cdp.send('Network.enable')
            cdp.send('Target.setAutoAttach', {
                'autoAttach': True, 'waitForDebuggerOnStart': True, 'flatten': False})
        except Exception:
            try:
                self.close()
            except Exception as error:
                self._error('observer cleanup', error)
            raise

    def _error(self, method, error):
        message = re.sub(r'(?:https?|wss?|blob):\S+', '[redacted URL]', str(error))
        self.errors.append({'method': method, 'error': message})

    def _send(self, session, method, callback):
        self._sequence += 1
        identity = self._sequence
        self._pending[session, identity] = (method, callback)
        try:
            self.cdp.send('Target.sendMessageToTarget', {
                'sessionId': session,
                'message': json.dumps({'id': identity, 'method': method, 'params': {}})})
        except Exception as error:
            self._pending.pop((session, identity), None)
            self._error(method, error)
            callback(False)

    def _attached(self, event):
        session = event['sessionId']
        record = {'session_id': session, 'target_id': event['targetInfo']['targetId'],
                  'kind': event['targetInfo']['type'],
                  'startup_debugger_pause': bool(event.get('waitingForDebugger')),
                  'network_enabled': False, 'resumed': False}
        worker_url = event['targetInfo'].get('url', '')
        if urlsplit(worker_url).path.endswith('/voip-stack-audio-transport-worker.js'):
            self._worker_urls[session] = worker_url
            record['audio_worker_path'] = urlsplit(worker_url).path
        self._sessions[session] = record
        self.startup.append(record)
        if record['kind'] == 'worker' and not self._closing:
            self._send(session, 'Network.enable', lambda success: self._enabled(session, success))
        else:
            self._resume(session)

    def _enabled(self, session, success):
        if session in self._sessions:
            self._sessions[session]['network_enabled'] = success
            self._resume(session)

    def _resume(self, session):
        record = self._sessions.get(session)
        if record and record['startup_debugger_pause']:
            self._send(session, 'Runtime.runIfWaitingForDebugger',
                       lambda success: self._resumed(session, success))
        elif record:
            self._resumed(session, True)

    def _resumed(self, session, success):
        record = self._sessions.get(session)
        if not record:
            return
        record['resumed'] = success
        if success and session in self._worker_urls and record['network_enabled']:
            response = self.cdp.send('Runtime.evaluate', {
                'expression': audio_worker_fence_release_expression(self._worker_urls[session]),
                'returnByValue': True})
            result = response.get('result', {}).get('value')
            if not result or result.get('status') != 'released':
                self._error('audio worker startup fence', 'No unique matching worker creation')
            else:
                record['startup_connect_fence'] = result

    def _received(self, event):
        session = event['sessionId']
        if session not in self._sessions:
            return
        value = json.loads(event['message'])
        if 'id' in value:
            pending = self._pending.pop((session, value['id']), None)
            if pending:
                method, callback = pending
                if 'error' in value:
                    self._error(method, value['error'])
                callback('error' not in value)
        elif self._sessions[session]['kind'] == 'worker':
            self._event(session, value.get('method'), value.get('params', {}))

    def _event(self, session, method, event):
        if self._closing or method not in {*self.callbacks, 'Network.webSocketHandshakeResponseReceived'}:
            return
        original = event['requestId']
        request = ('page:' if session is None else 'worker:' + session + ':') + original
        forwarded = {'requestId': request, 'originalRequestId': original,
                     'workerSessionId': session}
        if 'timestamp' in event:
            forwarded['timestamp'] = event['timestamp']
        if 'response' in event:
            forwarded['response'] = event['response']
        if method == 'Network.webSocketCreated':
            forwarded['url'] = _safe_url(event['url'])
            self._sockets[request] = {'id': request, 'owner': session,
                'path': urlsplit(forwarded['url']).path, 'state': 0, 'state_source': 'Network.webSocketCreated'}
        socket = self._sockets.get(request)
        if socket:
            if method in {'Network.webSocketFrameSent', 'Network.webSocketFrameReceived'}:
                socket['state'] = 1
                socket['state_source'] = method
            elif method == 'Network.webSocketHandshakeResponseReceived' and event['response']['status'] == 101:
                socket['state'] = 1
                socket['state_source'] = method
            elif method == 'Network.webSocketClosed':
                socket['state'] = 3
                socket['state_source'] = method
        callback = self.callbacks.get(method)
        if callback:
            callback(forwarded)

    def _owner_closed(self, session, reason):
        for request, socket in self._sockets.items():
            if socket['owner'] != session or socket['state'] == 3:
                continue
            socket['state'] = 3
            socket['state_source'] = reason
            callback = self.callbacks.get('Network.webSocketClosed')
            if callback:
                # Target destruction confirms ownership ended, not a wire time.
                callback({'requestId': request, 'workerSessionId': session,
                          'ownerClosed': True, 'reason': reason})

    def _drop_session(self, session):
        record = self._sessions.pop(session, None)
        self._worker_urls.pop(session, None)
        for key in tuple(self._pending):
            if key[0] == session:
                self._pending.pop(key)
        return record

    def _confirm_retirement(self, session, record, reason):
        self._retiring.pop(session, None)
        record['retirement_state'] = 'closed'
        record['retirement_confirmation'] = reason
        self._owner_closed(session, reason)

    def _detached(self, event):
        session = event['sessionId']
        record = self._drop_session(session)
        if record and not self._closing:
            if record['target_id'] in self._destroyed_targets:
                self._confirm_retirement(session, record, 'Target.targetDestroyed')
            else:
                record['retirement_state'] = 'retiring'
                self._retiring[session] = {
                    'record': record,
                    'deadline': time.monotonic() + TARGET_RETIREMENT_TIMEOUT_SECONDS}

    def _destroyed(self, event):
        if not self._closing:
            self._destroyed_targets.add(event['targetId'])
            for session, record in tuple(self._sessions.items()):
                if record['target_id'] == event['targetId']:
                    self._drop_session(session)
                    self._confirm_retirement(session, record, 'Target.targetDestroyed')
            for session, retirement in tuple(self._retiring.items()):
                record = retirement['record']
                if record['target_id'] == event['targetId']:
                    self._confirm_retirement(session, record, 'Target.targetDestroyed')

    def worker_media_sockets(self):
        return [{'id': socket['id'], 'path': socket['path'], 'state': socket['state'],
                 'state_source': socket['state_source']} for socket in self._sockets.values()
                if socket['owner'] is not None and socket['path'] in {
                    '/api/voip_stack/ws', '/api/voip_stack/video_ws'}]

    def snapshot(self):
        return {'startup': self.startup, 'sockets': list(self._sockets.values()),
                'pending_commands': [method for method, _ in self._pending.values()],
                'retiring_sessions': list(self._retiring),
                'errors': list(self.errors)}

    def check(self):
        while self._retiring and not self.errors:
            # Each synchronous public command also services Playwright's CDP
            # events. Navigation may detach before Chromium removes the target.
            targets = self.cdp.send('Target.getTargets')['targetInfos']
            alive = {target['targetId'] for target in targets}
            for session, retirement in tuple(self._retiring.items()):
                record = retirement['record']
                if record['target_id'] not in alive:
                    self._confirm_retirement(session, record, 'Target.getTargets:absent')
                elif time.monotonic() >= retirement['deadline']:
                    self._retiring.pop(session)
                    record['retirement_state'] = 'alive_after_timeout'
                    self._error('Target.detachedFromTarget',
                                'Worker remains alive after the bounded retirement observation')
        if self.errors:
            raise WorkerWebSocketObservationError(str(self.errors))

    def close(self):
        if self._closed:
            return
        self._closing = True
        try:
            try:
                self.cdp.send('Runtime.evaluate', {'expression': AUDIO_WORKER_FENCE_CLOSE_EXPRESSION})
            finally:
                self.cdp.send('Target.setAutoAttach', {
                    'autoAttach': False, 'waitForDebuggerOnStart': False, 'flatten': False})
        finally:
            try:
                if self._fence_script_id is not None:
                    self.cdp.send('Page.removeScriptToEvaluateOnNewDocument', {
                        'identifier': self._fence_script_id})
            finally:
                for name, listener in self._listeners.items():
                    self.cdp.remove_listener(name, listener)
                self._pending.clear()
                self._sessions.clear()
                self._worker_urls.clear()
                self._retiring.clear()
                self._destroyed_targets.clear()
                self._closed = True


def observe_websockets(cdp, **callbacks):
    return WorkerWebSocketObserver(cdp, **callbacks)
