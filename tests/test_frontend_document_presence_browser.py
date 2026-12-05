"""Chromium document liveness against the real backend contact registry.

Only HA transport/authentication is represented by a controlled boundary.
Browser timers, lifecycle events, runtime selectors and BrowserDocuments are
production implementations. Advancing the server clock is deterministic and
does not claim to qualify mobile background wall-clock timer scheduling.
"""

from contextlib import contextmanager
import os
from pathlib import Path
import selectors
import signal
import shutil
import subprocess
import tempfile
import time

import pytest

from custom_components.voip_stack.pbx.account.browser_documents import (
    BrowserDocuments, DOCUMENT_LEASE_SECONDS, DOCUMENT_RENEW_SECONDS,
)

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "custom_components/voip_stack/frontend"
pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


def drain_owned_chromium_group(process):
    """Drain the dedicated browser group before removing its profile."""
    def alive():
        for path in Path('/proc').iterdir():
            if not path.name.isdigit():
                continue
            try:
                fields = (path / 'stat').read_text().rpartition(')')[2].split()
                if int(fields[2]) == process.pid and fields[0] != 'Z':
                    return True
            except (OSError, ValueError, IndexError):
                continue
        return False
    for action in (signal.SIGTERM, signal.SIGKILL):
        if not alive():
            break
        try:
            os.killpg(process.pid, action)
        except ProcessLookupError:
            break
        deadline = time.monotonic() + 3
        while alive() and time.monotonic() < deadline:
            time.sleep(.05)
    assert not alive(), 'The owned Chromium process group did not drain'
    process.wait(timeout=3)


@contextmanager
def native_lifecycle_browser(runner, executable):
    """Keep the browser's real lifecycle, without Playwright focus emulation.

    Playwright's default page setup forces focus and keeps the page visible,
    which prevents CDP freeze from exercising a real frozen document. Its
    public no_defaults connection option leaves this behavior to Chromium.
    """
    with tempfile.TemporaryDirectory(prefix="voip-document-profile-") as profile:
        process = subprocess.Popen([executable, "--no-sandbox", "--disable-dev-shm-usage",
            "--remote-debugging-port=0", f"--user-data-dir={profile}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, bufsize=0, start_new_session=True)
        browser = None
        try:
            endpoint = None
            output = b""
            deadline = time.monotonic() + 5
            with selectors.DefaultSelector() as selector:
                selector.register(process.stderr, selectors.EVENT_READ)
                while time.monotonic() < deadline and process.poll() is None:
                    if not selector.select(0.1):
                        continue
                    output = (output + os.read(process.stderr.fileno(), 8192))[-16384:]
                    _, marker, address = output.partition(b"DevTools listening on ")
                    if marker and b"\n" in address:
                        endpoint = address.splitlines()[0].decode()
                        break
            assert endpoint, f"Chromium did not expose CDP: {output[-1000:]!r}"
            browser = runner.chromium.connect_over_cdp(endpoint, no_defaults=True)
            yield browser
        finally:
            try:
                if browser is not None:
                    browser.close()
            finally:
                drain_owned_chromium_group(process)
                process.stderr.close()


class ContactServer:
    def __init__(self):
        self.now = 0.0
        self.documents = BrowserDocuments(clock=lambda: self.now)
        self.connections, self.handles, self.requests = {}, {}, []

    def request(self, _source, request):
        self.requests.append(dict(request))
        action = request["action"]
        if action == "count":
            return self.documents.count("account")
        connection_id = request["connection_id"]
        connection = self.connections.setdefault(connection_id, object())
        if action == "subscribe":
            endpoint = request.get("endpoint_id", "")
            device = request.get("device_id", "")
            assert endpoint in ("", "account") and device in ("", "device")
            assert endpoint or device, "An explicit configured account association is required"
            handle = self.documents.subscribe("account", request["document_id"],
                connection, "limited-user", connection_epoch=request["connection_epoch"])
            identity = f'{connection_id}:{request["subscription_id"]}'
            self.handles[identity] = handle
            return {"endpoint_id": "account", "document_id": request["document_id"],
                "lease_seconds": DOCUMENT_LEASE_SECONDS, "renew_after": DOCUMENT_RENEW_SECONDS, "handle": identity}
        if action == "unsubscribe":
            handle = self.handles.get(request["handle"])
            return self.documents.unsubscribe(handle) if handle is not None else False
        if action == "renew":
            accounts = self.documents.renew(request["document_id"], connection,
                "limited-user", connection_epoch=request["connection_epoch"])
            return {"endpoint_ids": accounts, "renew_after": DOCUMENT_RENEW_SECONDS}
        raise AssertionError(f"Unexpected presence request: {action}")


@pytest.fixture
def document_page():
    from playwright.sync_api import sync_playwright

    executable = shutil.which("chromium")
    assert executable, "Chromium is required for the document lifecycle contract"
    server = ContactServer()
    with sync_playwright() as runner, native_lifecycle_browser(runner, executable) as browser:
        context = browser.contexts[0]
        page = context.new_page()
        page.set_default_timeout(3000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.expose_binding("presenceRpc", server.request)

        def serve(route):
            path = FRONTEND / route.request.url.split("/")[-1].split("?")[0]
            route.fulfill(content_type="text/javascript" if path.is_file() else "text/html",
                body=path.read_text() if path.is_file() else "<html><body></body></html>")

        page.route("http://document.test/**", serve)
        page.goto("http://document.test/")
        # Chromium denies microphone access on this insecure origin.
        page.evaluate("""async () => {
          window.services=[]; window.streams=[]; window.connectionId=0; window.contactCount=0;
          window.sendPresence=async request=>{
            const result=await presenceRpc(request);
            contactCount=await presenceRpc({action:'count'});
            return result;
          };
          window.phone={endpoint_id:'account',device_id:'device',softphone:true};
          window.snapshot={...phone,state:'idle',call_id:'',can_control:false,
            can_attach_media:false,sequence:1,revision:1};
          class Connection extends EventTarget {
            constructor(){super();this.identity=++connectionId;this.subscriptions=0;}
            async subscribeMessage(callback,request){
              const row={callback,request,connection:this,active:true}; streams.push(row);
              if(request.type==='voip_stack/subscribe_browser_terminal'){
                const result=await sendPresence({action:'subscribe',connection_id:this.identity,
                  subscription_id:++this.subscriptions,...request});
                row.handle=result.handle; callback(result);
              } else if(request.type==='voip_stack/subscribe_ha_softphone_state') callback({...snapshot});
              return ()=>{row.active=false;if(row.handle)void sendPresence({action:'unsubscribe',
                connection_id:this.identity,handle:row.handle});};
            }
            sendMessagePromise(request){
              if(request.type!=='voip_stack/renew_browser_terminal')throw Error('Unexpected request');
              return sendPresence({action:'renew',connection_id:this.identity,...request});
            }
          }
          window.newConnection=()=>new Connection();
          window.hass={connection:newConnection(),user:{id:'limited-user'},
            callWS:async()=>({...snapshot}),callService:async(...args)=>services.push(args)};
          window.engine=(await import('/voip-stack-engine.js')).voipStackEngine;
          engine.configure(hass);
          window.views=[engine.subscribeSoftphoneState(()=>{},{device_id:'device'}),
            engine.subscribeSoftphoneState(()=>{},{endpoint_id:'account'}),
            engine.subscribeSoftphoneState(()=>{},{device_id:'device'})];
        }""")
        page.wait_for_function("contactCount===1 && [...engine._documentContacts.records()].every(row=>row.endpointId==='account'&&!row.pending)")
        try:
            yield page, server, errors
        finally:
            server.documents.close()


def test_native_timers_aliases_and_limited_user_preserve_one_contact(document_page):
    page, server, errors = document_page
    assert page.evaluate("isSecureContext") is False
    assert page.evaluate("async()=>(await navigator.permissions.query({name:'microphone'})).state") == "denied"
    assert server.documents.count("account") == 1
    original = server.documents.documents_for("account")[0]
    assert len(server.handles) == 2, "Two selector handles share one document contact"
    assert original.user_id == "limited-user"
    assert original.expires_at == 60.0
    denied = page.evaluate("""async()=>{
      try {await engine.originatePhone(phone,{name:'101',manual:true});}
      catch(error){return error.message;}
    }""")
    assert denied == "You cannot control this phone."
    assert page.evaluate("services.length") == 0
    page.evaluate("views.forEach(release=>release()); views=[]")
    assert server.documents.count("account") == 1
    first = next(iter(server.handles.values()))
    assert not server.documents.unsubscribe(first)
    assert server.documents.count("account") == 1, "One alias cannot withdraw the other handle"
    assert not errors


def test_frozen_expired_document_resumes_with_new_contact_and_old_cleanup_is_harmless(document_page):
    page, server, errors = document_page
    old = server.documents.documents_for("account")[0]
    old_handles = tuple(server.handles.values())
    page.evaluate("""()=>{
      window.lifecycle=[];
      for (const name of ['freeze','resume'])document.addEventListener(name,()=>{
        lifecycle.push(name); console.debug(`voip-lifecycle-${name}`);
      });
    }""")
    cdp = page.context.new_cdp_session(page)
    with page.expect_console_message(predicate=lambda message: message.text == "voip-lifecycle-freeze"):
        cdp.send("Page.setWebLifecycleState", {"state": "frozen"})
    assert server.documents.count("account") == 1, "Visibility/freeze itself is not a presence filter"
    server.now = 59.999
    assert server.documents.count("account") == 1
    server.now = 60.0
    server.documents.expire()
    assert server.documents.count("account") == 0
    previous_requests = len(server.requests)
    with page.expect_console_message(predicate=lambda message: message.text == "voip-lifecycle-resume"):
        cdp.send("Page.setWebLifecycleState", {"state": "active"})
    page.wait_for_function("streams.filter(row=>row.handle&&row.active).length===2 && streams.filter(row=>row.handle).length>2", polling=20)
    assert page.evaluate("lifecycle") == ["freeze", "resume"]
    assert page.evaluate("document.visibilityState") == "hidden"
    resumed = server.documents.documents_for("account")[0]
    assert resumed.token is not old.token
    assert resumed.expires_at == 120.0
    assert any(request["action"] == "renew" for request in server.requests[previous_requests:])
    assert not server.documents.is_current(old)
    for handle in old_handles:
        assert not server.documents.unsubscribe(handle)
    assert server.documents.count("account") == 1
    page.evaluate("""()=>{
      window.previous=hass.connection;
      hass={...hass,connection:newConnection()}; engine.configure(hass);
    }""")
    page.wait_for_function("streams.some(row=>row.connection===hass.connection&&row.handle)", polling=20)
    current = server.documents.documents_for("account")[0]
    assert current.connection is not resumed.connection
    assert server.documents.renew(old.document_id, old.connection, old.user_id,
        connection_epoch=old.connection_epoch) == ()
    page.evaluate("""()=>{
      for(const row of streams)if(row.connection===previous)row.callback({endpoint_id:'old-account'});
    }""")
    assert page.evaluate("[...engine._documentContacts.records()].every(row=>row.endpointId==='account')")
    page.evaluate("hass.connection.dispatchEvent(new Event('disconnected'))")
    page.wait_for_function("contactCount===0", polling=20)
    assert not errors
