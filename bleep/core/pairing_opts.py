"""Operator-selectable pairing / connection robustness (WI-1..WI-3, WI-5).

Lets the operator choose between **robust** (retry with back-off / per-profile fallback) and
**quick** (single attempt, fail-fast / test-and-move-on) pairing & connection, without changing
any default behaviour. The design mirrors :mod:`bleep.core.filters` / :mod:`bleep.core.demo`:
a frozen options object plus a process-wide *active* engine with a context manager, installed
once per mode at the CLI dispatch, and read by the low-level primitives
(``device_classic.pair``/``connect`` and the classic-connect retry sites).

**Defaults are preserved:** an unset flag leaves the active options at their defaults
(``pair_retries=3``, ``profile_fallback=True``, ``connect_retries=None`` → the existing call-site
retry), so a run with no robustness flags behaves exactly as before.

Flags (see :func:`add_pair_robustness_arguments` / :func:`add_connect_robustness_arguments`):
* ``--pair-retries N`` — max pairing attempts (robust back-off, FW4). Default 3.
* ``--quick-pair`` — single pairing attempt, fail-fast (wins over ``--pair-retries``).
* ``--connection-mode passive|naggy`` — ``passive`` = single connect attempt; ``naggy`` = retries
  (mirrors ``explore``). Unset = the current per-call-site default (unchanged).
* ``--connect-retries N`` — explicit connect retry count for ``naggy``.
* ``--no-profile-fallback`` — disable the F1 per-UUID ``ConnectProfile()`` fallback.
"""
from __future__ import annotations

import contextlib
import threading
from dataclasses import dataclass
from typing import Optional

_DEFAULT_PAIR_RETRIES = 3


@dataclass(frozen=True)
class PairingOptions:
    pair_retries: int = _DEFAULT_PAIR_RETRIES
    profile_fallback: bool = True
    connect_retries: Optional[int] = None   # None → use the call site's own default
    # WI-5: whether the operator *explicitly* chose a pairing-retry policy (--pair-retries or
    # --quick-pair). The async `bleep pair` path stays single-shot (its known-good default)
    # unless this is True AND pair_retries >= 2 — so its default behaviour is never changed.
    explicit: bool = False

    @classmethod
    def from_args(cls, args) -> "PairingOptions":
        """Resolve robustness options from parsed CLI args (all flags optional)."""
        quick = bool(getattr(args, "quick_pair", False))
        pr = getattr(args, "pair_retries", None)
        if quick:
            pair_retries = 1                           # --quick-pair wins
        else:
            pair_retries = int(pr) if pr is not None else _DEFAULT_PAIR_RETRIES
        explicit = quick or (pr is not None)
        profile_fallback = not bool(getattr(args, "no_profile_fallback", False))
        mode = getattr(args, "connection_mode", None)
        cr = getattr(args, "connect_retries", None)
        if mode == "passive":
            connect_retries = 1
        elif cr is not None:
            connect_retries = max(1, int(cr))          # clamp: a non-positive retry would make
        else:                                          # connect() a silent no-op (never Connect())
            connect_retries = None                     # unset → call-site default (unchanged)
        return cls(pair_retries=max(1, pair_retries),
                   profile_fallback=profile_fallback,
                   connect_retries=connect_retries,
                   explicit=explicit)


# ---------------------------------------------------------------------------
# Process-wide active options (installed per mode at dispatch; read by primitives)
# ---------------------------------------------------------------------------

_active: PairingOptions = PairingOptions()
_lock = threading.Lock()


def set_active(opts: Optional[PairingOptions]) -> None:
    global _active
    with _lock:
        _active = opts or PairingOptions()


def get_active() -> PairingOptions:
    return _active


def clear_active() -> None:
    set_active(PairingOptions())


@contextlib.contextmanager
def active(opts: Optional[PairingOptions]):
    """Install *opts* as the active pairing options for the duration of the block."""
    global _active
    with _lock:
        previous = _active
        _active = opts or PairingOptions()
    try:
        yield _active
    finally:
        with _lock:
            _active = previous


def pair_retries() -> int:
    """Active pairing-retry count (default 3)."""
    return _active.pair_retries


def profile_fallback_enabled() -> bool:
    """Whether the F1 per-UUID ConnectProfile() fallback is enabled (default True)."""
    return _active.profile_fallback


def connect_retries(default: int) -> int:
    """Active connect-retry count, falling back to the caller's *default* when unset."""
    cr = _active.connect_retries
    return cr if cr is not None else default


def robust_pairing_requested() -> bool:
    """WI-5: True only when the operator *explicitly* asked for multi-attempt pairing.

    The async ``bleep pair`` path uses this to stay single-shot (its known-good default) unless
    robustness was explicitly requested (``--pair-retries N>=2``); ``--quick-pair`` (retries=1)
    and the unflagged default both return False, preserving the original behaviour."""
    return _active.explicit and _active.pair_retries >= 2


# ---------------------------------------------------------------------------
# Shared CLI argument groups
# ---------------------------------------------------------------------------

def add_pair_robustness_arguments(parser) -> None:
    """Attach the pairing robustness flags to a mode that pairs (pair / aoi / classic-connect)."""
    parser.add_argument("--pair-retries", dest="pair_retries", type=int, default=None, metavar="N",
                        help="Max pairing attempts; a transient failure is retried with "
                             "exponential back-off (default: 3). 1 = single attempt.")
    parser.add_argument("--quick-pair", dest="quick_pair", action="store_true", default=False,
                        help="Quick/fail-fast pairing: a single attempt, no retry "
                             "(test-and-move-on). Wins over --pair-retries.")


def add_connect_robustness_arguments(parser) -> None:
    """Attach the connection robustness flags to a connect-capable mode (classic-connect / connect)."""
    parser.add_argument("--connection-mode", "--conn-mode", dest="connection_mode",
                        choices=["passive", "naggy"], default=None,
                        help="Connect robustness: 'passive' = single attempt; 'naggy' = retries "
                             "(--connect-retries). Unset keeps the current default behaviour.")
    parser.add_argument("--connect-retries", dest="connect_retries", type=int, default=None,
                        metavar="N", help="With --connection-mode naggy: connect retry count")
    parser.add_argument("--no-profile-fallback", dest="no_profile_fallback", action="store_true",
                        default=False,
                        help="Disable the per-UUID ConnectProfile() fallback after Connect() fails "
                             "(F1); do a pure single Connect()")
