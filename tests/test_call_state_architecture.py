"""Prevent call-state writes and ownership decisions from leaking into views."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'custom_components' / 'voip_stack'
OWNERS = {'pbx/call/session.py', 'pbx/runtime/registry.py', 'pbx/call/registry.py'}
BROWSER_PARTICIPATION_OWNERS = {
    'drivers/ws/browser_application_source.py', 'drivers/ws/document_connections.py',
    'drivers/ws/web_participation_driver.py', 'drivers/ws/document_reparent.py', 'drivers/ws/web_leg_retirement.py',
}
RETIRED_BROWSER_OWNERS = {'local_softphone_bridge', 'local_softphone_runtime'}


def lifecycle_violations(root):
    violations = []
    for path in root.rglob('*.py'):
        relative = path.relative_to(root).as_posix()
        if relative in OWNERS:
            continue

        class Visitor(ast.NodeVisitor):
            owner = None

            def visit_ClassDef(self, node):
                previous, self.owner = self.owner, node.name
                self.generic_visit(node)
                self.owner = previous

            def visit_Attribute(self, node):
                if isinstance(node.ctx, ast.Store):
                    target = node.value.id if isinstance(node.value, ast.Name) else ''
                    lifecycle = node.attr == 'phase' or (node.attr == '_state' and relative != 'condition.py')
                    # The service catalogue owns its own start/stop phase.
                    # This permits only that class's self.phase, never a Call
                    # mutation from this module or another class in it.
                    service_phase = (relative == 'ha/runtime/services.py'
                        and self.owner == 'RuntimeServices' and target == 'self' and node.attr == 'phase')
                    participant = node.attr == 'state' and (target.endswith('_leg') or target in {
                        'session', 'leg', 'original', 'consultation', 'goal',
                    })
                    if (lifecycle and not service_phase) or participant:
                        violations.append(f'{relative}:{node.lineno}: {ast.unparse(node)}')
                self.generic_visit(node)

        Visitor().visit(ast.parse(path.read_text()))
    return violations


def test_call_lifecycle_fields_are_written_only_by_their_owners():
    violations = lifecycle_violations(ROOT)
    assert not violations, '\n'.join(violations)


def test_lifecycle_guard_inspects_nested_packages_and_distinguishes_service_from_call(tmp_path):
    nested = tmp_path / 'pbx/plan'
    nested.mkdir(parents=True)
    (nested / 'rogue.py').write_text('def mutate(session):\n    session.phase = "established"\n')
    adapter = tmp_path / 'ha/runtime'
    adapter.mkdir(parents=True)
    (adapter / 'services.py').write_text(
        'class RuntimeServices:\n'
        '    def start(self, session):\n'
        '        self.phase = "active"\n'
        '        session.phase = "established"\n')
    violations = lifecycle_violations(tmp_path)
    assert len(violations) == 2
    assert any('pbx/plan/rogue.py' in item for item in violations)
    assert any('ha/runtime/services.py' in item for item in violations)


def test_reservation_lifecycle_does_not_exempt_call_mutations(tmp_path):
    owner = tmp_path / 'pbx/call'
    owner.mkdir(parents=True)
    (owner / 'claims.py').write_text(
        'class EndpointClaimReceipt:\n'
        '    def retire(self, session, phase):\n'
        '        self._state.reservation_phase = phase\n'
        '        session.phase = "terminated"\n')
    violations = lifecycle_violations(tmp_path)
    assert violations == ['pbx/call/claims.py:4: session.phase']


def test_publishing_and_reading_events_cannot_commit_a_call():
    forbidden = {'transition', 'upsert', 'observe_leg', 'observe_external_state',
                 'ensure_session', 'release_endpoint_claim', 'apply_observation'}
    targets = {'ha/presentation/call_occurrence.py': 'event_fields', 'ha/presentation/call_projection.py': 'publish_call_projection',
               'ha/presentation/call_events.py': 'fire_call_event'}
    for file, function in targets.items():
        tree = ast.parse((ROOT / file).read_text())
        body = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == function)
        writes = [node.func.attr for node in ast.walk(body)
                  if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr in forbidden]
        assert not writes, (file, function, writes)


def test_phone_observer_does_not_require_a_presentation_event_to_read_state():
    tree = ast.parse((ROOT / 'ha/presentation/phone_state.py').read_text())
    start = next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == '_start')
    assert not any(isinstance(node, ast.Name) and node.id == 'CALL_EVENT' for node in ast.walk(start))


def browser_ownership_violations(root):
    """Browser owners borrow the Call and report facts through its registry.

    They may own a document, its frames and a prepared membership change. A
    second Call store or a presentation-event feedback loop is not a driver.
    """
    violations = []
    for relative in BROWSER_PARTICIPATION_OWNERS:
        path = root / relative
        if not path.exists():
            continue
        tree = ast.parse(path.read_text())
        imported = {alias.asname or alias.name: alias.name
            for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
            for alias in node.names}
        for node in ast.walk(tree):
            parallel = (isinstance(node, ast.ClassDef) and node.name in {'_LocalCall', 'LocalCall'}
                or isinstance(node, ast.Attribute) and node.attr == '_calls')
            mirror = (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in {'_bridge_event', '_publish_leg'})
            projection = (isinstance(node, ast.Name) and imported.get(node.id, node.id) == 'CALL_EVENT'
                or isinstance(node, ast.Attribute) and node.attr == 'CALL_EVENT'
                or isinstance(node, ast.Constant) and node.value == 'voip_stack.call_event')
            creates_call = False
            if isinstance(node, ast.Call):
                name = (node.func.id if isinstance(node.func, ast.Name)
                    else node.func.attr if isinstance(node.func, ast.Attribute) else '')
                creates_call = imported.get(name, name) in {'CallRegistry', 'CallSession'}
            if parallel or mirror or projection or creates_call:
                violations.append(f'{relative}:{node.lineno}: {ast.unparse(node)}')
    return violations


def test_browser_participations_have_no_parallel_call_registry_or_projection_lifecycle():
    for module in RETIRED_BROWSER_OWNERS:
        assert not (ROOT / f'{module}.py').exists(), module
    for path in ROOT.rglob('*.py'):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            modules = ([node.module or '', *(alias.name for alias in node.names)]
                if isinstance(node, ast.ImportFrom)
                else [alias.name for alias in node.names] if isinstance(node, ast.Import) else [])
            assert not any(name.rsplit('.', 1)[-1] in RETIRED_BROWSER_OWNERS for name in modules), path
    assert all((ROOT / owner).is_file() for owner in BROWSER_PARTICIPATION_OWNERS)
    violations = browser_ownership_violations(ROOT)
    assert not violations, '\n'.join(violations)


def test_browser_owner_guard_rejects_aliased_stores_and_projection_feedback(tmp_path):
    driver = tmp_path / 'drivers/ws'
    driver.mkdir(parents=True)
    (driver / 'document_connections.py').write_text(
        'from .pbx.runtime.registry import CallRegistry as PrivateCalls\n'
        'from .const import CALL_EVENT as EVENT\n'
        'class _LocalCall:\n'
        '    pass\n'
        'class BrowserOwner:\n'
        '    def __init__(self):\n'
        '        self._calls = {}\n'
        '        self.registry = PrivateCalls()\n'
        '    async def _bridge_event(self, bus):\n'
        '        bus.async_listen(EVENT, self._publish)\n')
    violations = browser_ownership_violations(tmp_path)
    assert len(violations) == 5
    assert all('document_connections.py:' in item for item in violations)
