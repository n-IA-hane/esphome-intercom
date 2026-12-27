"""Conference policy only consumes the common PCM attachment interface."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"


def test_conference_has_no_parallel_browser_audio_pipeline():
    conference = (ROOT / "apps/conference/room.py").read_text()
    websocket = (ROOT / "ha/web/audio_ws_view.py").read_text()
    for path in ROOT.rglob("*.py"):
        source = path.read_text()
        for replaced in ("push_ha_audio", "conference_queue", "add_browser_phone_leg"):
            assert replaced not in source, (path, replaced)
    assert "local_out" not in conference
    core = (ROOT / "core/media/conference.py").read_text()
    tree = ast.parse(core)
    mixer = next(node for node in ast.walk(tree)
                 if isinstance(node, ast.AsyncFunctionDef) and node.name == "_mix_loop")
    calls = [node.func.attr for node in ast.walk(mixer)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)]
    assert calls.count("send_pcm") == 1
    assert "put_nowait" not in calls
    assert "class ConferenceRoom(ConferenceMixer, ABC)" in conference
    shared = [node for source in (core, conference) for node in ast.walk(ast.parse(source))
              if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
              and node.name in {"_mix_loop", "_input_frame", "_connect_member"}]
    for node in shared:
        assert "isinstance" not in ast.unparse(node)
        assert "endpoint_id" not in ast.unparse(node)
    assert "conference_component" not in websocket
    assert "RtpPcmFormat" not in (ROOT / "drivers/ws/frame_audio_port.py").read_text()


def test_conference_occurrences_cannot_publish_a_second_call_lifecycle():
    tree = ast.parse((ROOT / "ha/composition/conference.py").read_text())
    event = next(node for node in ast.walk(tree)
                 if isinstance(node, ast.FunctionDef) and node.name == "_fire")
    source = ast.unparse(event)
    assert "fire_call_occurrence" in source
    assert "fire_call_event" not in source
    assert not any(isinstance(node, ast.Constant) and node.value in {"state", "sip_state", "terminal_reason"}
                   for node in ast.walk(event))


def test_conference_media_and_membership_cannot_readmit_a_retired_call():
    room = (ROOT / "apps/conference/room.py").read_text()
    host = (ROOT / "ha/composition/conference.py").read_text()
    tree = ast.Module(body=[*ast.parse(room).body, *ast.parse(host).body], type_ignores=[])
    admissions = []
    for function in (node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
        for node in ast.walk(function):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"upsert", "ensure_session"}):
                admissions.append(function.name)
    # Admission belongs to Plan/Dial. Joining a conference consumes an exact
    # existing session and driver, including its revocation token.
    assert not admissions
    for function in (node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.name in {"_own_media", "_connect_member", "_own_membership"}):
        assert not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_admit_session" for node in ast.walk(function))
