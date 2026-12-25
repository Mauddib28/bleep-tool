"""bleep.protocols – Low-level protocol implementations.

This package contains protocol-layer code that operates *below* the D-Bus
layer — directly on raw sockets (RFCOMM, L2CAP) rather than through BlueZ
obexd or other system daemons.

Modules:

* :mod:`bleep.protocols.obex` — transport-agnostic OBEX packet codec
  (``ObexHeader`` / ``ObexPacket``), design ``obex_design.md`` (bc-50 / BP-0a).
* :mod:`bleep.protocols.l2cap` — raw L2CAP socket helpers (``l2cap_open`` /
  ``l2cap_listen`` / ``L2capConnection``), design ``l2cap_design.md`` (bc-51 / BP-5).
* :mod:`bleep.protocols.pcap` — pure-stdlib libpcap writer (``PcapWriter`` +
  DLT constants / ``build_le_ll_phdr``) for Wireshark-readable BLE/host
  captures (A-1).
* :mod:`bleep.protocols.hci_monitor` — passive Linux HCI *monitor* socket +
  ``DLT_BLUETOOTH_LINUX_MONITOR`` framing feeding the A-1 writer; backs the
  ``bleep capture`` mode (A-2; §A-2).
"""
