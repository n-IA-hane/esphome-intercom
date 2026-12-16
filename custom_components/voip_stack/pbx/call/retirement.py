# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Completion work for one captured participant's physical retirement."""

from collections.abc import Awaitable, Callable

type AfterRetirement = Callable[[], Awaitable[None]]


class RetirementActions:
    """Run admitted follow-ups exactly once, after the driver's captured drain."""

    def __init__(self) -> None:
        self._accepted: list[AfterRetirement] = []
        self._pending: list[AfterRetirement] = []
        self._finished = False

    @property
    def pending(self) -> tuple[AfterRetirement, ...]:
        return tuple(self._pending)

    def add(self, action: AfterRetirement | None) -> None:
        if action is None:
            return
        if self._finished:
            raise RuntimeError("The participant's retirement already settled")
        if action not in self._accepted:
            self._accepted.append(action)
            self._pending.append(action)

    def dismiss(self) -> None:
        self._finished = True
        self._accepted.clear()
        self._pending.clear()

    async def run(self, drain: AfterRetirement) -> None:
        failures: list[BaseException] = []
        try:
            try:
                await drain()
            except BaseException as error:
                failures.append(error)
            while self._pending:
                action = self._pending.pop(0)
                try:
                    await action()
                except BaseException as error:
                    failures.append(error)
        finally:
            self.dismiss()
        if len(failures) > 1:
            raise failures[0] from BaseExceptionGroup("Additional participant retirement failures", failures[1:])
        if failures:
            raise failures[0]
