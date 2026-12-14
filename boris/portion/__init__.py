from .const import Bound, inf
from .interval import Interval, closed, closedopen, empty, open, openclosed, singleton

__all__ = [
    "CLOSED",
    "OPEN",
    "Interval",
    "closed",
    "closedopen",
    "empty",
    "inf",
    "open",
    "openclosed",
    "singleton",
]

CLOSED = Bound.CLOSED
OPEN = Bound.OPEN
