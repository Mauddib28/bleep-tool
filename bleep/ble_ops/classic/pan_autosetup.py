"""N-F — root-gated host-networking auto-setup for a BLEEP NAP host (B2, D-net-3).

``NetworkServer1.Register`` only makes BlueZ bridge inbound BNEP clients onto a
Linux bridge; it does **not** give those clients working IP connectivity. For a
functional tether a NAP host also needs host networking: the bridge created and
up with an address, IPv4 forwarding enabled, and NAT (plus FORWARD rules) out a
WAN interface — optionally a DHCP server for clients.

``classic-pan server-reg --auto-setup`` performs exactly those steps and
**reverses every one of them on teardown**. It is opt-in and **root-gated**
(these operations need ``CAP_NET_ADMIN``); without it the operator configures
host networking manually (the PAN preflight prints the exact commands). This is
the only PAN path that mutates host networking, and it never does so unless
``--auto-setup`` is passed.

Provenance: BlueZ ``doc/org.bluez.NetworkServer.rst`` (bridge handoff);
iproute2 ``ip-link(8)``/``ip-address(8)``; ``sysctl(8)`` net.ipv4.ip_forward;
netfilter ``iptables(8)`` nat POSTROUTING MASQUERADE + FORWARD; ``dnsmasq(8)``.
"""
from __future__ import annotations

import ipaddress
import os
import shutil
from typing import Callable, List, Optional, Tuple

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__USER

# A runner takes an argv list and returns (rc, stdout, stderr).
Runner = Callable[[List[str]], Tuple[int, str, str]]


class NapAutoSetupError(RuntimeError):
    """Raised when a required auto-setup step fails (apply aborts; teardown runs)."""


def _default_runner(argv: List[str]) -> Tuple[int, str, str]:
    import subprocess
    proc = subprocess.run(argv, capture_output=True, text=True)  # noqa: S603
    return proc.returncode, proc.stdout, proc.stderr


class NapHostSetup:
    """Apply and reverse the host networking a functional NAP tether needs.

    Every mutating step records its inverse; :meth:`teardown` replays those in
    LIFO order, best-effort (it never raises), so a failed or finished session
    leaves the host as it was found. Only resources this object *created* are
    removed (e.g. a pre-existing bridge is left in place).
    """

    def __init__(
        self,
        bridge: str,
        *,
        bridge_addr: str = "10.45.0.1/24",
        wan: Optional[str] = None,
        dhcp: bool = False,
        dhcp_range: str = "10.45.0.50,10.45.0.150,12h",
        runner: Optional[Runner] = None,
        require_root: bool = True,
        bridge_exists: Optional[Callable[[str], bool]] = None,
    ):
        self.bridge = bridge
        self.bridge_addr = bridge_addr
        self.wan = wan
        self.dhcp = dhcp
        self.dhcp_range = dhcp_range
        self._run_cmd: Runner = runner or _default_runner
        self._require_root = require_root
        self._bridge_exists = bridge_exists or (lambda b: os.path.isdir(f"/sys/class/net/{b}"))
        # list of (description, argv) inverses, replayed LIFO on teardown
        self._undo: List[Tuple[str, List[str]]] = []
        self._applied = False
        self._pidfile = f"/run/bleep-nap-dnsmasq-{bridge}.pid"

    # -- helpers -----------------------------------------------------------
    @property
    def subnet(self) -> str:
        """CIDR network of the bridge address, e.g. 10.45.0.1/24 -> 10.45.0.0/24."""
        return str(ipaddress.ip_interface(self.bridge_addr).network)

    def _do(self, argv: List[str], *, undo: Optional[List[str]] = None, check: bool = True):
        rc, out, err = self._run_cmd(argv)
        if check and rc != 0:
            raise NapAutoSetupError(f"`{' '.join(argv)}` failed (rc={rc}): {err.strip() or out.strip()}")
        if undo is not None:
            self._undo.append((" ".join(argv), undo))
        return rc, out, err

    def detect_wan(self) -> Optional[str]:
        """Return the default-route egress interface, or None if undetectable."""
        rc, out, _ = self._run_cmd(["ip", "route", "show", "default"])
        if rc != 0 or not out:
            return None
        # "default via 192.168.1.1 dev eth0 proto dhcp ..."
        toks = out.split()
        if "dev" in toks:
            return toks[toks.index("dev") + 1]
        return None

    # -- apply / teardown --------------------------------------------------
    def apply(self) -> None:
        """Create/bring up the bridge, enable forwarding, add NAT (+ optional DHCP).

        Root-gated. Raises :class:`NapAutoSetupError` on the first required
        failure (already-applied steps are recorded so :meth:`teardown` can
        still reverse them)."""
        if self._require_root and os.geteuid() != 0:
            raise NapAutoSetupError(
                "--auto-setup requires root (CAP_NET_ADMIN) to create the bridge, enable "
                "IPv4 forwarding, and add NAT rules. Re-run with sudo, or configure host "
                "networking manually (see the PAN preflight output).")

        wan = self.wan or self.detect_wan()
        if not wan:
            raise NapAutoSetupError(
                "could not determine the WAN interface for NAT; pass --wan <iface> explicitly.")
        self.wan = wan

        # 1. bridge (only create — and only schedule deletion — if absent)
        if not self._bridge_exists(self.bridge):
            self._do(["ip", "link", "add", self.bridge, "type", "bridge"],
                     undo=["ip", "link", "del", self.bridge])
        # 2. bridge up
        self._do(["ip", "link", "set", self.bridge, "up"])
        # 3. bridge address
        self._do(["ip", "addr", "add", self.bridge_addr, "dev", self.bridge],
                 undo=["ip", "addr", "del", self.bridge_addr, "dev", self.bridge])
        # 4. IPv4 forwarding (save prior value; restore on teardown only if we changed it)
        rc, prior, _ = self._run_cmd(["sysctl", "-n", "net.ipv4.ip_forward"])
        prior = (prior or "").strip() or "0"
        if prior != "1":
            self._do(["sysctl", "-w", "net.ipv4.ip_forward=1"],
                     undo=["sysctl", "-w", f"net.ipv4.ip_forward={prior}"])
        # 5. NAT: MASQUERADE the bridge subnet out the WAN, plus the FORWARD pair
        self._do(["iptables", "-t", "nat", "-A", "POSTROUTING", "-s", self.subnet, "-o", wan,
                  "-j", "MASQUERADE"],
                 undo=["iptables", "-t", "nat", "-D", "POSTROUTING", "-s", self.subnet, "-o", wan,
                       "-j", "MASQUERADE"])
        self._do(["iptables", "-A", "FORWARD", "-i", self.bridge, "-o", wan, "-j", "ACCEPT"],
                 undo=["iptables", "-D", "FORWARD", "-i", self.bridge, "-o", wan, "-j", "ACCEPT"])
        self._do(["iptables", "-A", "FORWARD", "-i", wan, "-o", self.bridge,
                  "-m", "state", "--state", "RELATED,ESTABLISHED", "-j", "ACCEPT"],
                 undo=["iptables", "-D", "FORWARD", "-i", wan, "-o", self.bridge,
                       "-m", "state", "--state", "RELATED,ESTABLISHED", "-j", "ACCEPT"])
        # 6. optional DHCP via dnsmasq (skipped with a warning if unavailable)
        if self.dhcp:
            if shutil.which("dnsmasq") is None:
                print_and_log(
                    "[pan] --dhcp requested but dnsmasq not found; clients must use static IPs "
                    f"on {self.subnet}. Install dnsmasq to serve DHCP.", LOG__USER)
            else:
                self._do(["dnsmasq", f"--interface={self.bridge}", "--bind-interfaces",
                          f"--dhcp-range={self.dhcp_range}", "--except-interface=lo",
                          f"--pid-file={self._pidfile}"],
                         undo=["sh", "-c", f"kill \"$(cat {self._pidfile} 2>/dev/null)\" 2>/dev/null || true"])
        self._applied = True
        print_and_log(
            f"[pan] NAP auto-setup: bridge {self.bridge} {self.bridge_addr}, NAT via {wan}"
            f"{', DHCP ' + self.dhcp_range if self.dhcp else ''}", LOG__GENERAL)

    def teardown(self) -> None:
        """Reverse every applied step, LIFO, best-effort (never raises)."""
        while self._undo:
            desc, argv = self._undo.pop()
            try:
                self._run_cmd(argv)
            except Exception as exc:  # noqa: BLE001
                print_and_log(f"[pan] auto-setup teardown: undo of `{desc}` failed: {exc}", LOG__USER)
        self._applied = False
