"""Real local PTY pressure on the console owner; never starts a SIP peer."""
import array
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import termios
import time
import pytest

ROOT=Path(__file__).resolve().parents[1]
source=Path(os.environ.get('VOIP_CONSOLE_OWNER_SOURCE',ROOT/'tools/browser_phone_matrix.py'))
spec=importlib.util.spec_from_file_location('matrix_console_owner',source)
matrix=importlib.util.module_from_spec(spec)
spec.loader.exec_module(matrix)

CHILD=r'''
import os,pathlib,sys,time
root=pathlib.Path(sys.argv[1])
print('baresip is ready.',flush=True) # Only constructor readiness, no SIP registration.
while not (root/'start-output').exists():time.sleep(.005)
(root/'output-started').touch()
for i in range(2048):os.write(2,b'console-pressure:'+b'x'*4080+b'\n')
(root/'output-finished').touch()
for line in sys.stdin:
 if line.strip()=='/hangup':(root/'hangup-processed').touch()
 if line.strip()=='/quit':break
'''


def until(predicate,timeout):
    deadline=time.monotonic()+timeout
    while not predicate() and time.monotonic()<deadline:
        time.sleep(.01)
    return predicate()


def test_hangup_progresses_under_real_pty_output_pressure(monkeypatch,tmp_path):
    real_popen=subprocess.Popen
    def console_child(argv,**kwargs):
        assert argv[-3:-1] == ['baresip', '-f']
        return real_popen([sys.executable,'-u','-c',CHILD,str(tmp_path)],**kwargs)
    monkeypatch.setattr(matrix.subprocess,'Popen',console_child)
    monkeypatch.setattr(matrix,'TEST_CAPTURE_DIR',tmp_path)
    monkeypatch.delenv('VOIP_TEST_BARESIP_MODULE_PATH',raising=False)
    owner=matrix.BareSip(tmp_path,wait_for_registration=False)
    try:
        (tmp_path/'start-output').touch()
        assert until((tmp_path/'output-started').exists,1)
        owner.hangup()
        processed=until((tmp_path/'hangup-processed').exists,2)
        queued=array.array('i',[0])
        fcntl.ioctl(owner.master,termios.FIONREAD,queued,True)
        witness={'proof_layer':'host-local-FD-only','real_SIP_peer_started':False,
                 'child_pid':owner.proc.pid,'child_alive':owner.proc.poll() is None,
                 'PTY_master_queued_bytes':queued[0],'output_finished':(tmp_path/'output-finished').exists(),
                 'reader_alive':getattr(owner,'_console_reader',None).is_alive() if hasattr(owner,'_console_reader') else None,
                 'collected_characters':len(owner.output),
                 'hangup_processed_without_application_read':processed}
        (tmp_path/'witness.json').write_text(json.dumps(witness,indent=2)+'\n')
        assert processed,'Owned PTY console stalled before hangup: '+json.dumps(witness)
        assert (tmp_path/'output-finished').exists()
    finally:
        # RED cleanup drains explicitly after the assertion was observed.
        deadline=time.monotonic()+3
        while not (tmp_path/'output-finished').exists() and time.monotonic()<deadline:
            owner.read()
            time.sleep(.005)
        master=owner.master
        owner.close()
        assert owner.proc.poll() is not None
        reader=getattr(owner,'_console_reader',None)
        if reader is not None:
            assert not reader.is_alive()
        with pytest.raises(OSError):
            os.fstat(master)
        if reader is not None:
            owner.close()


@pytest.mark.skipif(sys.platform != "linux" or not matrix.shutil.which("setpriv"), reason="Linux parent death signal")
def test_peer_exits_if_runner_dies(tmp_path):
    peer = tmp_path / "baresip"
    peer.write_text("#!/bin/sh\necho 'baresip is ready.'\nexec sleep 30\n")
    peer.chmod(0o755)
    runner = subprocess.Popen(
        [sys.executable, "-c", """
from pathlib import Path
import tools.browser_phone_matrix as matrix
import time
matrix.TEST_CAPTURE_DIR = Path.cwd()
phone = matrix.BareSip(Path.cwd(), wait_for_registration=False)
print(phone.proc.pid, flush=True)
time.sleep(30)
"""], cwd=tmp_path, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PATH": f"{tmp_path}:{os.environ['PATH']}",
             "VOIP_TEST_BARESIP_MODULE_PATH": ""})
    try:
        pid = int(runner.stdout.readline())
        with open(f"/proc/{pid}/stat") as status:
            runner.kill()
            runner.wait(timeout=5)

            def exited():
                try:
                    status.seek(0)
                    return status.read().split()[2] == "Z"
                except ProcessLookupError:
                    return True

            assert until(exited, 3)
    finally:
        runner.kill()
        runner.wait(timeout=5)
