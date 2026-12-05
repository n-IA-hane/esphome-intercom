"""A shared controlled lifetime on the production permanent-driver contract."""

from custom_components.voip_stack.pbx.bridge.participation import ParticipantDriver


class LifetimeDriver(ParticipantDriver):
    def __init__(self, registry, session, leg, watcher=None):
        super().__init__(registry, session, leg)
        self.watcher = watcher

    @property
    def lifetime_task(self):
        return self.watcher

    def ensure_watcher(self):
        self.require_current()
        if self.watcher is not None and not self.watcher.done():
            self.session.own_task(self.watcher, name=f"leg_lifetime:{self.leg_id}")
        return self.watcher

    def reparent(self, session):
        previous = self.session
        super().reparent(session)
        if previous is not session and self.watcher is not None and not self.watcher.done():
            previous.release_task(self.watcher)
            session.own_task(self.watcher, name=f"leg_lifetime:{self.leg_id}")
