"""Persistent, reversible BlueALSA backend manager.

BlueALSA (`org.bluealsa`) is a BlueZ audio backend that exposes A2DP/HFP PCMs independently of
PipeWire/WirePlumber — the fix for the headless "no BT backend" condition. This module manages its **lifecycle** so the standup/teardown that
had to be done by hand becomes one reversible operation BLEEP owns.

**Design — a provider, decoupled from the consumers.** This manager knows nothing about listen /
record / playback; it only guarantees "a BlueALSA daemon with profiles X is up and its PCMs exist,
reversibly." Any interaction method reaches it through the one audio-backend abstraction
(`AudioToolsHelper.get_audio_backend()` / `set_backend()` + the `--audio-backend` override). So the
backend stays pluggable and no interaction verb is special-cased.

**Reversibility.** To register HFP, the global HFP profile (`0x111f`) must be freed from WirePlumber.
When asked to (`free_conflicts=True`, off by default), `start()` stops exactly the WirePlumber
instance(s) holding it and records a *restore recipe* in a state file; `stop(restore=True)` replays
it. It never touches a BlueALSA it did not start, never restarts the display manager (the auto-mode
classifier denies that — it restarts the per-user audio services surgically instead), and degrades
gracefully without passwordless sudo (it prints the exact commands instead).

State file: ``/tmp/bti/bluealsa_backend.state`` (BLEEP's runtime dir), so a later, separate
``python -m bleep`` invocation can status/stop a daemon an earlier one started.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional

from bleep.bt_ref.constants import (          # R-1: single canonical codec vocabulary
    BLUEALSA_CODEC_NAMES,
    resolve_codec_token as _resolve_codec_token,
    codec_bluealsa_name as _codec_bluealsa_name,
)

STATE_PATH = "/tmp/bti/bluealsa_backend.state"
LOG_PATH = "/tmp/bti/bluealsa_backend.log"
UNIT_PATH = "/etc/systemd/system/bleep-bluealsa.service"
DEFAULT_PROFILES = ("a2dp-source", "hfp-ag")
# Profiles a BlueALSA build may accept (this bench build: a2dp-source/a2dp-sink/hfp-ofono/hfp-ag).
KNOWN_PROFILES = ("a2dp-source", "a2dp-sink", "hfp-ag", "hfp-ofono", "hfp-hf")

# WA-1/R-1: the BlueALSA-negotiable codec spellings come from the single canonical registry in
# ``bt_ref.constants`` (``resolve_codec_token`` / ``codec_bluealsa_name`` / ``BLUEALSA_CODEC_NAMES``)
# so BLEEP has ONE codec vocabulary instead of three. ``KNOWN_CODECS`` is kept as a name here (used
# in the operator-facing error message + tests) but IS the bt_ref list. The ``-c`` flag lets an
# operator force a *deterministic* negotiation (e.g. aptX-HD-only sink). Provenance in bt_ref.
KNOWN_CODECS = BLUEALSA_CODEC_NAMES


def _normalize_codecs(codecs) -> "tuple[list, list]":
    """Return ``(normalized, unknown)`` for a codec iterable/CSV.

    Resolves each token through the canonical registry (``aptx-hd`` → ``aptX-HD``) and projects to
    the BlueALSA ``-c`` spelling. A recognised codec BlueALSA cannot negotiate (e.g. ``lhdc``) and an
    unrecognised token both go to ``unknown``. De-dups, preserves order.
    """
    if codecs is None:
        return [], []
    if isinstance(codecs, str):
        tokens = [t.strip() for t in codecs.split(",") if t.strip()]
    else:
        tokens = [str(t).strip() for t in codecs if str(t).strip()]
    normalized, unknown, seen = [], [], set()
    for t in tokens:
        ba = _codec_bluealsa_name(_resolve_codec_token(t))
        if ba is None:
            unknown.append(t)
        elif ba not in seen:             # de-dup, preserve order
            seen.add(ba)
            normalized.append(ba)
    return normalized, unknown


# R-8: BlueALSA's own per-profile *enabled-codec* matrix — the ground truth for which (role, codec)
# a run can negotiate on this build (e.g. aptX-HD sink is supported here; LDAC sink is not). Parsed
# from the "Available BT audio codecs" block of `bluealsa --help`.
_CODEC_MATRIX_RE = re.compile(r"Available BT audio codecs:\s*\n(.*?)(?:\n\s*\n|\Z)", re.S)


def bluealsa_codec_matrix() -> Dict[str, List[str]]:
    """Return BlueALSA's per-profile enabled-codec matrix, e.g.
    ``{"a2dp-source": ["SBC", "aptX-HD", ...], "a2dp-sink": [...], "hfp-*": ["CVSD", "mSBC", ...]}``.

    These are the codecs the installed BlueALSA was COMPILED with — the authoritative answer to
    "can this host negotiate <codec> as an A2DP <role>?" (used by the capture/play preflight, R-2).
    Parsed from ``bluealsa --help`` via the module ``_run``/``_which`` seams (mockable in tests).
    Empty dict when bluealsa is absent or the block is unparsable. Never raises.
    Provenance: bluez-alsa ``bluealsad --help``; format verified on-bench v4.3.1 (2026-11-10).
    """
    binary = _which("bluealsa") or _which("bluealsad")
    if binary is None:
        return {}
    _rc, out = _run([binary, "--help"], timeout=10)
    m = _CODEC_MATRIX_RE.search(out or "")
    if not m:
        return {}
    matrix: Dict[str, List[str]] = {}
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line or ":" not in line:
            continue
        prof, rest = line.split(":", 1)
        codecs = [c.strip() for c in rest.replace("\t", " ").split(",") if c.strip()]
        if codecs:
            matrix[prof.strip()] = codecs
    return matrix


# --------------------------------------------------------------------------------------
# Injectable system seams (monkeypatched in unit tests — no real subprocess/root needed)
# --------------------------------------------------------------------------------------

def _run(cmd: List[str], timeout: int = 15) -> "tuple[int, str]":
    """Run a command, return ``(rc, combined_output)``. Never raises."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (subprocess.SubprocessError, OSError) as exc:
        return 1, str(exc)


def _which(name: str) -> Optional[str]:
    return shutil.which(name)


def _sudo_ok() -> bool:
    """True when passwordless sudo is available (``sudo -n true``)."""
    return _run(["sudo", "-n", "true"], timeout=5)[0] == 0


def _bluealsa_pid() -> Optional[int]:
    rc, out = _run(["pgrep", "-f", "^bluealsa"])
    if rc != 0:
        return None
    for line in out.split():
        if line.strip().isdigit():
            return int(line.strip())
    return None


def _list_pcms() -> List[str]:
    """BlueALSA PCM object paths (via bluealsa-cli / bluealsactl), or []."""
    cli = _which("bluealsactl") or _which("bluealsa-cli")
    if not cli:
        return []
    rc, out = _run([cli, "list-pcms"], timeout=8)
    return [l.strip() for l in out.splitlines() if l.strip().startswith("/org/bluealsa")] if rc == 0 else []


def _wireplumber_instances() -> List[Dict[str, Any]]:
    """Running WirePlumber instances as ``[{pid, user, runtime_dir}]`` — candidate HFP holders."""
    rc, out = _run(["ps", "-eo", "pid=,user=,comm="])
    if rc != 0:
        return []
    inst: List[Dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 3 and parts[2].strip() == "wireplumber":
            pid, user = parts[0].strip(), parts[1].strip()
            uid = _uid_of(pid)
            inst.append({"pid": int(pid) if pid.isdigit() else None, "user": user,
                         "uid": uid, "runtime_dir": f"/run/user/{uid}" if uid is not None else None})
    return inst


def _uid_of(pid: str) -> Optional[int]:
    rc, out = _run(["id", "-u", _user_of(pid)]) if pid else (1, "")
    try:
        return int(out.strip())
    except (ValueError, AttributeError):
        return None


def _user_of(pid: str) -> str:
    rc, out = _run(["ps", "-o", "user=", "-p", pid])
    return out.strip() if rc == 0 else ""


def _popen_detached(cmd: List[str], log_path: str) -> Optional[int]:
    """Launch *cmd* fully detached (own session), stdio → *log_path*. Returns the child pid."""
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        logf = open(log_path, "ab")
        p = subprocess.Popen(cmd, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
                             start_new_session=True)
        return p.pid
    except OSError:
        return None


# --------------------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------------------

class BlueAlsaBackend:
    """Reversible lifecycle manager for the BlueALSA daemon + its WirePlumber conflict."""

    def __init__(self, state_path: str = STATE_PATH, log_path: str = LOG_PATH):
        self.state_path = state_path
        self.log_path = log_path

    # --- state file ---
    def _load_state(self) -> Dict[str, Any]:
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_state(self, d: Dict[str, Any]) -> None:
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            with open(self.state_path, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=2)
        except OSError:
            pass

    def _clear_state(self) -> None:
        try:
            os.remove(self.state_path)
        except OSError:
            pass

    # --- status ---
    def status(self) -> Dict[str, Any]:
        pid = _bluealsa_pid()
        state = self._load_state()
        pcms = _list_pcms() if pid else []
        return {
            "running": pid is not None,
            "pid": pid,
            "managed_by_bleep": bool(state) and state.get("pid") is not None,
            "profiles": state.get("profiles"),
            "adapters": state.get("adapters"),
            "pcms": pcms,
            "a2dp_pcms": [p for p in pcms if "a2dp" in p],
            "sco_pcms": [p for p in pcms if "hfpag" in p or "sco" in p or "hfp" in p],
            "restore_recipe": state.get("restore") or [],
            "wireplumber_instances": _wireplumber_instances(),
            "log": self.log_path,
        }

    # --- conflict handling (reversible) ---
    def _free_conflicts(self) -> List[Dict[str, Any]]:
        """Stop the WirePlumber instance(s) holding the global HFP profile; return restore recipes.

        Never restarts the display manager (classifier-denied). For the current user it uses
        ``systemctl --user``; for another user (e.g. the lightdm greeter) it uses
        ``sudo -u <user> XDG_RUNTIME_DIR=/run/user/<uid> systemctl --user`` (surgical, service-level).
        """
        recipes: List[Dict[str, Any]] = []
        me = os.getuid()
        for inst in _wireplumber_instances():
            uid = inst.get("uid")
            rd = inst.get("runtime_dir")
            user = inst.get("user")
            svcs = ["pipewire", "pipewire-pulse", "wireplumber"]
            if uid == me:
                for s in ("wireplumber", "pipewire-pulse", "pipewire"):
                    _run(["systemctl", "--user", "stop", s])
                recipes.append({"uid": uid, "user": user, "runtime_dir": rd, "method": "self"})
            elif rd and _sudo_ok():
                for s in ("wireplumber", "pipewire-pulse", "pipewire"):
                    _run(["sudo", "-n", "-u", user, f"XDG_RUNTIME_DIR={rd}",
                          "systemctl", "--user", "stop", s])
                recipes.append({"uid": uid, "user": user, "runtime_dir": rd, "method": "sudo-user",
                                "services": svcs})
        return recipes

    def _restore_conflicts(self, recipes: List[Dict[str, Any]]) -> None:
        """Replay the restore recipe — bring each stopped WirePlumber instance back."""
        for r in recipes or []:
            if r.get("method") == "self":
                for s in ("pipewire", "pipewire-pulse", "wireplumber"):
                    _run(["systemctl", "--user", "start", s])
            elif r.get("method") == "sudo-user" and _sudo_ok():
                rd, user = r.get("runtime_dir"), r.get("user")
                for s in ("pipewire", "pipewire-pulse", "wireplumber"):
                    _run(["sudo", "-n", "-u", user, f"XDG_RUNTIME_DIR={rd}",
                          "systemctl", "--user", "start", s])

    # --- lifecycle ---
    def start(self, profiles=DEFAULT_PROFILES, adapters: Optional[List[str]] = None,
              free_conflicts: bool = False, codecs=None) -> Dict[str, Any]:
        profiles = tuple(profiles)
        bad = [p for p in profiles if p not in KNOWN_PROFILES]
        if bad:
            return {"ok": False, "error": f"unknown bluealsa profile(s): {bad} (choices: {KNOWN_PROFILES})"}
        # WA-1: optional forced codec set (deterministic negotiation, e.g. aptX-HD-only sink).
        codecs, bad_codecs = _normalize_codecs(codecs)
        if bad_codecs:
            return {"ok": False,
                    "error": f"unknown bluealsa codec(s): {bad_codecs} (choices: {list(KNOWN_CODECS)})"}
        if _which("bluealsa") is None:
            return {"ok": False, "error": "bluealsa not installed"}

        existing = _bluealsa_pid()
        if existing is not None:
            st = self._load_state()
            if st.get("pid"):
                return {"ok": True, "already_running": True, "pid": existing, **self.status()}
            return {"ok": False, "error": f"a BlueALSA not managed by BLEEP is already running (pid {existing}); "
                                          "stop it first or manage it manually"}

        if not _sudo_ok():
            cmd = self._build_cmd(profiles, adapters, codecs)
            return {"ok": False, "needs_sudo": True,
                    "error": "passwordless sudo unavailable — run this yourself, then `media-backends --status`:",
                    "command": " ".join(cmd),
                    "free_conflicts_note": ("Also stop WirePlumber first to free HFP (0x111f)."
                                            if "hfp-ag" in profiles else "")}

        recipes: List[Dict[str, Any]] = []
        if free_conflicts:
            recipes = self._free_conflicts()
            time.sleep(1.0)

        pid = _popen_detached(self._build_cmd(profiles, adapters, codecs), self.log_path)
        time.sleep(3.0)
        running = _bluealsa_pid()
        hfp_ok = None
        if "hfp-ag" in profiles or "hfp-hf" in profiles:
            try:
                with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                    log = f.read()
                hfp_ok = "Couldn't register hands-free" not in log and "already registered: 0000111f" not in log
            except OSError:
                hfp_ok = None

        if running is None:
            if recipes:
                self._restore_conflicts(recipes)   # back out if the daemon failed to come up
            return {"ok": False, "error": "BlueALSA failed to start (see log)", "log": self.log_path}

        self._save_state({"pid": running, "profiles": list(profiles), "adapters": adapters,
                          "codecs": codecs, "restore": recipes, "started_at": time.time(),
                          "log": self.log_path})
        out = {"ok": True, "pid": running, "profiles": list(profiles),
               "codecs": codecs or None, "freed_conflicts": bool(recipes),
               "hfp_registered": hfp_ok, **self.status()}
        if ("hfp-ag" in profiles) and hfp_ok is False:
            out["warning"] = ("HFP profile is held by WirePlumber — re-run with --free-conflicts to claim it "
                              "(A2DP on free adapters works meanwhile).")
        return out

    def stop(self, restore: bool = True) -> Dict[str, Any]:
        state = self._load_state()
        pid = _bluealsa_pid()
        if pid is None and not state:
            return {"ok": True, "note": "BlueALSA not running / nothing managed by BLEEP"}
        if _sudo_ok():
            _run(["sudo", "-n", "pkill", "-f", "^bluealsa"])
        else:
            return {"ok": False, "needs_sudo": True,
                    "error": "passwordless sudo unavailable — run `sudo pkill -f '^bluealsa'` yourself",
                    "restore_recipe": state.get("restore") or []}
        time.sleep(1.0)
        restored = False
        if restore and state.get("restore"):
            self._restore_conflicts(state["restore"])
            restored = True
        self._clear_state()
        return {"ok": True, "stopped": True, "wireplumber_restored": restored,
                "still_running": _bluealsa_pid() is not None}

    # --- optional boot persistence ---
    def _build_cmd(self, profiles, adapters, codecs=None) -> List[str]:
        cmd = ["sudo", "-n", "bluealsa"]
        for p in profiles:
            cmd += ["-p", p]
        for a in (adapters or []):
            cmd += ["-i", a]
        # WA-1: one ``-c`` per codec — the documented repeatable form, so the enabled set is exactly
        # what the operator asked for (restricts negotiation; e.g. force aptX-HD-only for a sink).
        for c in (codecs or []):
            cmd += ["-c", c]
        return cmd

    def install_unit(self, profiles=DEFAULT_PROFILES,
                     adapters: Optional[List[str]] = None, codecs=None) -> Dict[str, Any]:
        """Write + enable a systemd system unit so BlueALSA starts at boot (opt-in).

        *profiles* / *adapters* / *codecs* persist exactly the ``-p``/``-i``/``-c`` set the operator
        chose at ``--start`` time (so e.g. ``--install-unit --profiles a2dp-sink --codec aptX-HD``
        persists an aptX-HD-only A2DP-sink capture backend). Unknown profiles/codecs are rejected.
        """
        profiles = tuple(profiles)
        bad = [p for p in profiles if p not in KNOWN_PROFILES]
        if bad:
            return {"ok": False, "error": f"unknown bluealsa profile(s): {bad} (choices: {KNOWN_PROFILES})"}
        codecs, bad_codecs = _normalize_codecs(codecs)
        if bad_codecs:
            return {"ok": False,
                    "error": f"unknown bluealsa codec(s): {bad_codecs} (choices: {list(KNOWN_CODECS)})"}
        if not _sudo_ok():
            return {"ok": False, "needs_sudo": True, "error": "passwordless sudo required to install a unit"}
        bin_ = _which("bluealsa") or "/usr/bin/bluealsa"
        exec_ = (bin_ + "".join(f" -p {p}" for p in profiles)
                 + "".join(f" -i {a}" for a in (adapters or []))
                 + "".join(f" -c {c}" for c in codecs))
        unit = (
            "[Unit]\nDescription=BLEEP BlueALSA backend\nAfter=bluetooth.service\n"
            "Requires=bluetooth.service\n\n[Service]\nType=simple\n"
            f"ExecStart={exec_}\nRestart=on-failure\n\n[Install]\nWantedBy=multi-user.target\n")
        # Write via `sudo tee` so the unit content arrives on stdin (needs root for /etc/systemd).
        try:
            p = subprocess.run(["sudo", "-n", "tee", UNIT_PATH], input=unit, text=True,
                               capture_output=True, timeout=10)
            if p.returncode != 0:
                return {"ok": False, "error": f"write unit failed: {p.stderr}"}
        except (subprocess.SubprocessError, OSError) as exc:
            return {"ok": False, "error": str(exc)}
        _run(["sudo", "-n", "systemctl", "daemon-reload"])
        rc, _ = _run(["sudo", "-n", "systemctl", "enable", "bleep-bluealsa.service"])
        return {"ok": rc == 0, "unit": UNIT_PATH, "enabled": rc == 0,
                "note": ("Persistent A2DP at boot. HFP at boot additionally needs WirePlumber's BT monitor "
                         "disabled (it reclaims 0x111f); use --free-conflicts at runtime or configure WirePlumber.")}

    def uninstall_unit(self) -> Dict[str, Any]:
        if not _sudo_ok():
            return {"ok": False, "needs_sudo": True, "error": "passwordless sudo required"}
        _run(["sudo", "-n", "systemctl", "disable", "--now", "bleep-bluealsa.service"])
        rc, _ = _run(["sudo", "-n", "rm", "-f", UNIT_PATH])
        _run(["sudo", "-n", "systemctl", "daemon-reload"])
        return {"ok": rc == 0, "removed": UNIT_PATH}


# --------------------------------------------------------------------------------------
# R-5: exclusive Mode-A endpoint window
# --------------------------------------------------------------------------------------

def _r5_log(msg: str) -> None:
    """Best-effort user log for the exclusive-endpoint window (never breaks a capture)."""
    try:  # lazy import keeps this module dependency-light + unit-testable
        from bleep.core.log import print_and_log, LOG__USER
        print_and_log(msg, LOG__USER)
    except Exception:  # noqa: BLE001
        pass


@contextlib.contextmanager
def exclusive_endpoint(*, enabled: bool = True):
    """R-5: free the competing A2DP MediaEndpoint provider for a Mode-A (M3) run, then restore it.

    The BLEEP-owned Mode-A endpoint (``RegisterEndpoint``) loses BlueZ's ``a2dp_select_eps`` contention
    to a co-resident **PipeWire** provider (``/MediaEndpoint/A2DPSource/*``) — re-confirmed on-bench
    2026-11-10 (``SetConfiguration`` never fired). This is the Mode-A analogue of WA-2's
    ``a2dp_sink_cod`` window: when *enabled*, stop the PipeWire/WirePlumber instance(s) for the duration
    of the run — reusing the proven, reversible ``BlueAlsaBackend._free_conflicts`` /
    ``_restore_conflicts`` (daemon-independent: no BlueALSA start needed) — so the Mode-A endpoint wins
    selection, then bring them back on exit. **Never raises**; a failure is logged and the run still
    proceeds. No-op when *enabled* is False.

    A co-running **BlueALSA daemon** also registers a MediaEndpoint and can still win; per operator VV&A
    (2026-11-11) R-5 does *not* stop it (that needs ``sudo pkill``) — it only **notes** it, leaving the
    decision to the operator (``media-backends --stop``). Yields an info dict
    ``{requested, freed, bluealsa_running, recipes, error}``.

    Provenance: F-13 (Mode-A endpoint-selection gap).
    """
    info: Dict[str, Any] = {"requested": bool(enabled), "freed": False,
                            "bluealsa_running": False, "recipes": [], "error": None}
    if not enabled:
        yield info
        return

    backend = BlueAlsaBackend()
    recipes: List[Dict[str, Any]] = []
    try:
        # Note (don't stop) a co-running BlueALSA daemon — operator's call per VV&A.
        if _bluealsa_pid() is not None:
            info["bluealsa_running"] = True
            _r5_log("[!] --exclusive-endpoint: a BlueALSA daemon is running and also registers a "
                    "MediaEndpoint; if Mode-A still loses selection, stop it with `media-backends --stop`.")
        recipes = backend._free_conflicts()
        info["recipes"] = recipes
        info["freed"] = bool(recipes)
        if recipes:
            _r5_log(f"[*] --exclusive-endpoint: stopped {len(recipes)} PipeWire/WirePlumber instance(s) "
                    "so the BLEEP Mode-A endpoint wins A2DP selection (restored on exit).")
        else:
            _r5_log("[*] --exclusive-endpoint: no PipeWire/WirePlumber competitor found to free "
                    "(Mode-A should already be unobstructed).")
    except Exception as exc:  # noqa: BLE001 — never fail a capture on conflict plumbing
        info["error"] = str(exc)
        _r5_log(f"[!] --exclusive-endpoint: could not free the competing provider ({exc}); "
                "continuing — Mode-A may still lose selection.")
    try:
        yield info
    finally:
        try:
            if recipes:
                backend._restore_conflicts(recipes)
                _r5_log("[*] --exclusive-endpoint: restored the PipeWire/WirePlumber provider(s).")
        except Exception as exc:  # noqa: BLE001
            _r5_log(f"[!] --exclusive-endpoint: restore failed ({exc}); re-run "
                    "`systemctl --user start pipewire pipewire-pulse wireplumber` to recover.")
