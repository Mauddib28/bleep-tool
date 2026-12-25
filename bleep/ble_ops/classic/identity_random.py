"""Honeypot identity randomiser (G8) — name + Class-of-Device rotation logic.

A long-lived honeypot that keeps a single advertised name / CoD is trivially correlatable
across time and scans. G8 rotates the presented **identity** so an observer cannot track the
decoy by its friendly name or device class. This module is the **pure logic** (archetype
model + randomiser + a dependency-injected rotation driver) — fully testable with no radio;
the radio effect is the injected ``apply_fn`` (defaults to
:func:`bleep.ble_ops.classic.mimicry.apply_mimic_identity`, name/CoD only — no BD_ADDR, so no
controller power-cycle between rotations).

Key fidelity rule: **name and CoD stay consistent.** A headset name paired with a phone
Class-of-Device is itself a tell, so each rotation picks a device *archetype* first, then a
plausible name and the archetype's matching CoD.

Provenance of the class values:
* major / minor device-class indices — :mod:`bleep.bt_ref.cod`
  (``COD_MAJOR_DEVICE_CLASS`` / ``COD_MINOR_DEVICE_CLASS``, generated from the Bluetooth SIG
  Assigned Numbers, Baseband);
* the 24-bit CoD layout ``service(23:13) | major(12:8) | minor(7:2) | format(1:0)`` and the
  Service-Class field bits below — Bluetooth Assigned Numbers, Baseband (Class of Device).
Names are **generic, non-PII** templates (no real device owner / trademark baked in).
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from bleep.bt_ref.cod import COD_MAJOR_DEVICE_CLASS, COD_MINOR_DEVICE_CLASS

# --- Service Class field bits (CoD bits 23:13) — BT Assigned Numbers, Baseband ------------
_SVC_NETWORKING = 0x020000
_SVC_RENDERING = 0x040000
_SVC_CAPTURING = 0x080000
_SVC_OBJECT_XFER = 0x100000
_SVC_AUDIO = 0x200000
_SVC_TELEPHONY = 0x400000


@dataclass(frozen=True)
class Archetype:
    """A plausible nearby-device class: a (major, minor) device class + service-class mask
    and a pool of generic name templates (``{s}`` → a random short suffix)."""
    key: str
    major: int
    minor: int
    service: int
    name_templates: Tuple[str, ...]

    @property
    def cod(self) -> int:
        """24-bit Class-of-Device: ``service | major<<8 | minor<<2`` (format bits 0)."""
        return self.service | (self.major << 8) | (self.minor << 2)


# Archetypes keep name↔CoD consistent. Indices are SIG-assigned (see module header):
#   Audio/Video major=4: minor 1 Wearable Headset, 5 Loudspeaker, 6 Headphones;
#   Phone major=2: minor 3 Smartphone; Wearable major=7: minor 1 Wristwatch.
ARCHETYPES: Tuple[Archetype, ...] = (
    Archetype("earbuds", 4, 1, _SVC_AUDIO | _SVC_RENDERING | _SVC_CAPTURING,
              ("Earbuds {s}", "Buds {s}", "TWS {s}")),
    Archetype("headphones", 4, 6, _SVC_AUDIO | _SVC_RENDERING,
              ("Headphones {s}", "WH-{s}", "Wireless HP {s}")),
    Archetype("speaker", 4, 5, _SVC_AUDIO | _SVC_RENDERING,
              ("Speaker {s}", "SoundBox {s}", "BT Speaker {s}")),
    Archetype("smartphone", 2, 3,
              _SVC_TELEPHONY | _SVC_OBJECT_XFER | _SVC_CAPTURING | _SVC_NETWORKING,
              ("Phone {s}", "BT Phone {s}")),
    Archetype("smartwatch", 7, 1, 0,
              ("Watch {s}", "Band {s}", "Fit {s}")),
)

_SUFFIX_ALPHABET = "0123456789ABCDEF"


class IdentityRandomiser:
    """Produces a stream of randomised, internally-consistent ``{bt_name, class_of_device}``
    identities for honeypot rotation. Deterministic when given a seeded ``rng`` (for tests)."""

    def __init__(self, *, archetypes: Optional[Tuple[Archetype, ...]] = None,
                 rng: Optional[random.Random] = None, avoid_repeat: bool = True) -> None:
        self._archetypes = ARCHETYPES if archetypes is None else tuple(archetypes)
        if not self._archetypes:
            raise ValueError("IdentityRandomiser needs at least one archetype")
        self._rng = rng or random.Random()
        self._avoid_repeat = avoid_repeat
        self._last_name: Optional[str] = None

    def _suffix(self) -> str:
        return "".join(self._rng.choice(_SUFFIX_ALPHABET) for _ in range(4))

    def _make(self) -> Dict[str, object]:
        arch = self._rng.choice(self._archetypes)
        name = self._rng.choice(arch.name_templates).format(s=self._suffix())
        return {"bt_name": name,
                "class_of_device": f"0x{arch.cod:06X}",
                "archetype": arch.key}

    def next(self) -> Dict[str, object]:
        """Return a fresh identity; never repeats the previous ``bt_name`` back-to-back."""
        ident = self._make()
        if self._avoid_repeat:
            for _ in range(8):
                if ident["bt_name"] != self._last_name:
                    break
                ident = self._make()
        self._last_name = ident["bt_name"]  # type: ignore[assignment]
        return ident


def rotate_identities(adapter_name: str, *, interval: float, stop,
                      randomiser: Optional[IdentityRandomiser] = None,
                      apply_fn: Optional[Callable[[str, Dict], Callable[[], None]]] = None) -> None:
    """Rotate *adapter_name*'s presented identity every *interval* seconds until *stop* is set.

    *stop* is an :class:`threading.Event`-like object (``wait(timeout) -> bool``). *apply_fn*
    is ``apply_fn(adapter_name, identity) -> restore()`` and defaults to
    :func:`bleep.ble_ops.classic.mimicry.apply_mimic_identity` (name/CoD only — no BD_ADDR, so
    no power-cycle between rotations). Injecting *apply_fn* makes the loop testable with no
    radio. Each new identity reverts the previous one first (so the saved *original* stays the
    pre-honeypot identity), and the final identity is reverted on exit. Never raises on an
    ``apply``/``restore`` error — rotation must not crash the honeypot."""
    rnd = randomiser or IdentityRandomiser()
    if apply_fn is None:
        from bleep.ble_ops.classic.mimicry import apply_mimic_identity as apply_fn

    def _apply(ident):
        try:
            return apply_fn(adapter_name, ident)
        except Exception:  # noqa: BLE001 — a bad apply must not kill the loop
            return None

    def _restore(fn):
        if fn is not None:
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass

    restore = _apply(rnd.next())
    try:
        while not stop.wait(interval):
            ident = rnd.next()
            _restore(restore)            # revert the previous identity first
            restore = _apply(ident)
    finally:
        _restore(restore)
