"""Consecutive evidence filter; no camera or OpenCV dependency."""
from collections import deque
from ..models import CardPose, Status


class Stabilizer:
    """Report a value only after `frames` identical observations in a row.

    hold_frames: a card lying on the stage cannot vanish between two frames, so up to this many
    consecutive "unknown" observations (a missed detection, glare, motion blur) keep the last
    stable value instead of clearing it. A different known value still needs `frames` agreeing
    observations, and a longer gap still clears the result. Callers pass hold=False for an
    unknown that means the card itself changed (moved off axis, chip at the centre), which
    clears the result at once instead of showing a stale pose.
    """

    def __init__(self, frames: int, unknown: Status | CardPose = Status.UNKNOWN, hold_frames: int = 0):
        if frames < 1:
            raise ValueError("frames must be positive")
        if hold_frames < 0:
            raise ValueError("hold_frames must be zero or positive")
        self.history = deque(maxlen=frames)
        self.unknown = unknown
        self.hold_frames = hold_frames
        self.stable = unknown
        self.gap = 0

    @property
    def holding(self) -> bool:
        """True while the last stable value is carried over a short gap."""
        return self.gap > 0

    def reset(self) -> None:
        self.history.clear()
        self.stable, self.gap = self.unknown, 0

    def update(self, status: Status | CardPose, hold: bool = True) -> Status | CardPose:
        if hold and status == self.unknown and self.stable != self.unknown and self.gap < self.hold_frames:
            self.gap += 1
            return self.stable  # a dropped detection, not a card that disappeared
        self.gap = 0
        self.history.append(status)
        if len(self.history) == self.history.maxlen and len(set(self.history)) == 1:
            self.stable = status
            return status
        self.stable = self.unknown
        return self.unknown
