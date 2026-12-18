"""Decide what an SSH window does after each attempt: close, wait and reconnect, or ask.

These are only rules: nothing here runs ssh, prints, reads a key or a clock.
dalftui/ssh.py makes the attempts and carries out the decisions.
"""
from dataclasses import dataclass
from enum import Enum, auto

# A session that lasted this long proves that the host, login and keys work, so
# a later 255 (connection lost) reconnects by itself.
STABLE_SESSION_SECONDS = 10
# The session's own login counts in its duration, and OpenSSH servers wait up to
# 120 s (LoginGraceTime) for it, so only a longer reconnected session starts the
# waits over; the automatic attempts stay bounded.
WAITS_RESET_SECONDS = 180
# Seconds before each automatic attempt; the last one repeats.
RECONNECT_DELAYS = (3, 5, 10, 20, 30)
# No automatic attempt starts once the waits and the time attempts spent outside
# a session (connecting, preparing, cleaning up) exceed this; the window then asks.
RECONNECT_BUDGET_SECONDS = 300
# Every step outside a reconnect's session has a deadline, about 210 s in all. Longer
# means that the computer slept meanwhile (Windows counts that time; Linux and macOS do
# not), so the time is not spent. The attempt still counts as failed and its wait is
# spent, so the attempts stay bounded even if one was only slow.
SLEPT_SECONDS = 240


class End(Enum):
    SESSION = auto()    # ssh ran and exited.
    FAILED = auto()     # Setup failed in a way that a later attempt may not.
    INVALID = auto()    # Setup failed, and repeating it by itself cannot help.
    CANCELLED = auto()  # Ctrl+C before ssh exited.


@dataclass(frozen=True)
class Attempt:
    """How one attempt ended."""
    end: End
    status: int
    lasted: float = 0  # Seconds that the session's ssh ran, its login included.

    @property
    def lost(self):
        return self.end is End.FAILED or (self.end is End.SESSION and self.status == 255)

    @property
    def stable(self):
        return self.lasted >= STABLE_SESSION_SECONDS


class Action(Enum):
    CLOSE = auto()
    RECONNECT = auto()  # After waiting Decision.delay seconds.
    ASK = auto()
    GIVE_UP = auto()    # Automatic attempts used up their budget: say so, then ask.


@dataclass(frozen=True)
class Decision:
    action: Action
    delay: int = 0  # Seconds to wait, with RECONNECT.
    failures: int = 0  # With GIVE_UP: the failed attempts that used up the budget.


class ReconnectPolicy:
    """The rules for one window, and what they remember between attempts."""
    def __init__(self):
        self.first = True
        self.established = False  # A stable session once opened in this window.
        self._restart()

    def _restart(self):
        """Start the waits and the budget over."""
        self.failures = 0
        self.spent = 0

    def after(self, attempt, overhead, *, interactive=True):
        """Decide what follows attempt, which took overhead seconds outside its session."""
        first, self.first = self.first, False
        if attempt.status == 0 or (first and attempt.end is End.CANCELLED):
            return Decision(Action.CLOSE)
        self.established = self.established or attempt.stable
        if attempt.stable and (first or attempt.lasted >= WAITS_RESET_SECONDS):
            self._restart()
        elif attempt.lost:
            self.failures += 1
            if overhead < SLEPT_SECONDS:
                self.spent += overhead
        if not (attempt.lost and self.established and interactive):
            return self._ask(Action.ASK)
        delay = RECONNECT_DELAYS[min(self.failures, len(RECONNECT_DELAYS) - 1)]
        if self.spent + delay > RECONNECT_BUDGET_SECONDS:
            return self._ask(Action.GIVE_UP, self.failures)
        # The whole wait counts, also when Enter or a sleep cuts it short, so the
        # number of automatic attempts is bounded too.
        self.spent += delay
        return Decision(Action.RECONNECT, delay)

    def _ask(self, action, failures=0):
        """Reconnecting from the question is the user's decision, with a full budget again."""
        self._restart()
        return Decision(action, failures=failures)
