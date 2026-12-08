"""The actual queue scheduler and policy import without any host namespace."""

from pathlib import Path
import subprocess
import sys


def test_queue_owner_imports_ordinarily_without_home_assistant():
    result = subprocess.run([sys.executable, "-c", """
import importlib.abc, sys
class RejectHost(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'homeassistant' or fullname.startswith('homeassistant.') or fullname.startswith('custom_components.voip_stack.ha.'):
            raise AssertionError(fullname)
sys.meta_path.insert(0, RejectHost())
from custom_components.voip_stack.apps.queue import Queue, QueueServices
from custom_components.voip_stack.apps.queue.coordinator import QueueCoordinator, QueueEndpoint, QueueEvent, QueueTicket
from custom_components.voip_stack.apps.queue.agent import QueueAgent
assert QueueEndpoint(True, False, '').online
"""], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
