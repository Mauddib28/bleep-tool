"""Bluetooth Mesh **access layer** + Foundation **Configuration model** codec (pure, hardware-free).

BlueZ ``bluetooth-meshd`` carries the network + transport layers; an application exchanges raw
**access-layer PDUs** with it — ``org.bluez.mesh.Node1.Send`` / ``DevKeySend`` take the access PDU
bytes, and ``org.bluez.mesh.Element1.MessageReceived`` / ``DevKeyMessageReceived`` deliver them (see
:mod:`bleep.mesh.node` / :mod:`bleep.mesh.element`). This module is the missing codec for those bytes:
it builds **Config-Client** request PDUs and parses **Config-Server** response PDUs, so a provisioned
BLEEP node can enumerate a peer's configuration (composition data, keys, model bindings, relay/proxy/
friend/beacon state) and so a captured access PDU can be dissected offline.

It is a **pure byte codec** — no D-Bus, no meshd, no crypto (meshd owns the keys and the network/upper-
transport security); every function is unit-testable without hardware, the same way the HCI-layer CS /
DBAF parsers are. Driving it against a live node (a ``mesh config`` verb over ``DevKeySend`` with the
node's DevKey) is the hardware-gated follow-up.

Provenance (verified 2026-10-28):
  * **Access opcode format** (1 / 2 / 3 octets; vendor opcodes carry a little-endian Company ID) —
    Bluetooth **Mesh Profile 1.0.1 §3.7.3.1** (Table 3.43), cross-checked against the Zephyr/Nordic
    mesh stacks.
  * **Configuration opcodes** — pinned verbatim from BlueZ upstream ``tools/mesh/config-model.h``
    (``OP_*``), the authoritative implementation table.
  * **Composition Data Page 0** (CID/PID/VID/CRPL/Features, then per element Loc/NumS/NumV + the SIG
    [2-octet] and vendor [4-octet] model IDs; all little-endian; Features bits 0..3 =
    relay/proxy/friend/low-power) — Mesh Profile **§4.2.1**.
  * **Key-index packing** (two 12-bit indexes per three octets: octet0 = idx0[7:0]; octet1 =
    idx0[11:8] | idx1[3:0]<<4; octet2 = idx1[11:4]; a trailing single = 2 octets, 12-bit) — Mesh
    Profile **§4.3.1.1**, matching Zephyr ``key_idx_pack_pair`` / ``key_idx_unpack_pair``.

Parsers never raise: short/malformed input is reported via ``error``/``truncated`` keys (mirroring the
CS / DBAF parsers). See ``bleep/docs/mesh_access.md``.
"""
from __future__ import annotations

import struct
from typing import Dict, List, Optional, Tuple

__all__ = [
    "CONFIG_OPCODES", "OPCODE_NAMES", "FEATURE_BITS", "CONFIG_GET_REQUESTS",
    "encode_opcode", "decode_opcode", "split_access_pdu", "build_access_pdu", "opcode_name",
    "pack_key_index", "unpack_key_index", "pack_key_index_list", "unpack_key_index_list",
    # Config-Client request builders
    "config_composition_data_get", "config_default_ttl_get", "config_beacon_get",
    "config_gatt_proxy_get", "config_relay_get", "config_friend_get",
    "config_network_transmit_get", "config_netkey_get", "config_appkey_get",
    "config_sig_model_app_get", "config_node_identity_get", "config_heartbeat_pub_get",
    "config_heartbeat_sub_get", "config_node_reset",
    # Config-Server response parsers + dispatcher
    "parse_composition_data_status", "parse_default_ttl_status", "parse_beacon_status",
    "parse_gatt_proxy_status", "parse_relay_status", "parse_friend_status",
    "parse_network_transmit_status", "parse_netkey_list", "parse_appkey_list",
    "parse_sig_model_app_list", "parse_access_message",
]

# -- Configuration opcodes (BlueZ tools/mesh/config-model.h, verbatim) -------
CONFIG_OPCODES: Dict[str, int] = {
    "APPKEY_ADD": 0x00, "APPKEY_UPDATE": 0x01, "APPKEY_DELETE": 0x8000,
    "APPKEY_GET": 0x8001, "APPKEY_LIST": 0x8002, "APPKEY_STATUS": 0x8003,
    "DEV_COMP_GET": 0x8008, "DEV_COMP_STATUS": 0x02,
    "CONFIG_BEACON_GET": 0x8009, "CONFIG_BEACON_SET": 0x800A, "CONFIG_BEACON_STATUS": 0x800B,
    "CONFIG_DEFAULT_TTL_GET": 0x800C, "CONFIG_DEFAULT_TTL_SET": 0x800D,
    "CONFIG_DEFAULT_TTL_STATUS": 0x800E,
    "CONFIG_FRIEND_GET": 0x800F, "CONFIG_FRIEND_SET": 0x8010, "CONFIG_FRIEND_STATUS": 0x8011,
    "CONFIG_PROXY_GET": 0x8012, "CONFIG_PROXY_SET": 0x8013, "CONFIG_PROXY_STATUS": 0x8014,
    "CONFIG_KEY_REFRESH_PHASE_GET": 0x8015, "CONFIG_KEY_REFRESH_PHASE_SET": 0x8016,
    "CONFIG_KEY_REFRESH_PHASE_STATUS": 0x8017,
    "CONFIG_MODEL_PUB_GET": 0x8018, "CONFIG_MODEL_PUB_SET": 0x03, "CONFIG_MODEL_PUB_STATUS": 0x8019,
    "CONFIG_MODEL_PUB_VIRT_SET": 0x801A,
    "CONFIG_MODEL_SUB_ADD": 0x801B, "CONFIG_MODEL_SUB_DELETE": 0x801C,
    "CONFIG_MODEL_SUB_DELETE_ALL": 0x801D, "CONFIG_MODEL_SUB_OVERWRITE": 0x801E,
    "CONFIG_MODEL_SUB_STATUS": 0x801F, "CONFIG_MODEL_SUB_VIRT_ADD": 0x8020,
    "CONFIG_MODEL_SUB_VIRT_DELETE": 0x8021, "CONFIG_MODEL_SUB_VIRT_OVERWRITE": 0x8022,
    "CONFIG_NETWORK_TRANSMIT_GET": 0x8023, "CONFIG_NETWORK_TRANSMIT_SET": 0x8024,
    "CONFIG_NETWORK_TRANSMIT_STATUS": 0x8025,
    "CONFIG_RELAY_GET": 0x8026, "CONFIG_RELAY_SET": 0x8027, "CONFIG_RELAY_STATUS": 0x8028,
    "CONFIG_MODEL_SUB_GET": 0x8029, "CONFIG_MODEL_SUB_LIST": 0x802A,
    "CONFIG_VEND_MODEL_SUB_GET": 0x802B, "CONFIG_VEND_MODEL_SUB_LIST": 0x802C,
    "CONFIG_POLL_TIMEOUT_LIST": 0x802D, "CONFIG_POLL_TIMEOUT_STATUS": 0x802E,
    "CONFIG_HEARTBEAT_PUB_GET": 0x8038, "CONFIG_HEARTBEAT_PUB_SET": 0x8039,
    "CONFIG_HEARTBEAT_PUB_STATUS": 0x06,
    "CONFIG_HEARTBEAT_SUB_GET": 0x803A, "CONFIG_HEARTBEAT_SUB_SET": 0x803B,
    "CONFIG_HEARTBEAT_SUB_STATUS": 0x803C,
    "MODEL_APP_BIND": 0x803D, "MODEL_APP_STATUS": 0x803E, "MODEL_APP_UNBIND": 0x803F,
    "NETKEY_ADD": 0x8040, "NETKEY_DELETE": 0x8041, "NETKEY_GET": 0x8042,
    "NETKEY_LIST": 0x8043, "NETKEY_STATUS": 0x8044, "NETKEY_UPDATE": 0x8045,
    "NODE_IDENTITY_GET": 0x8046, "NODE_IDENTITY_SET": 0x8047, "NODE_IDENTITY_STATUS": 0x8048,
    "NODE_RESET": 0x8049, "NODE_RESET_STATUS": 0x804A,
    "MODEL_APP_GET": 0x804B, "MODEL_APP_LIST": 0x804C,
    "VEND_MODEL_APP_GET": 0x804D, "VEND_MODEL_APP_LIST": 0x804E,
}
OPCODE_NAMES: Dict[int, str] = {v: k for k, v in CONFIG_OPCODES.items()}

# Composition Data Page 0 Features bits (Mesh Profile §4.2.1.5).
FEATURE_BITS = {0: "relay", 1: "proxy", 2: "friend", 3: "low_power"}

# The read-only Config-Client **recon GET** requests the live ``mesh config`` verb supports, each
# mapped to the Config-Server status/list opcode **name** its reply carries (resolve to an int via
# ``CONFIG_OPCODES``). Pure + dbus-free so the CLI parser can list the choices without importing the
# dbus-dependent mesh mode. ``NODE_RESET`` is deliberately absent — it is destructive and stays behind
# ``config-build`` + ``send`` under explicit operator control.
CONFIG_GET_REQUESTS: Dict[str, str] = {
    "composition-data-get": "DEV_COMP_STATUS",
    "default-ttl-get": "CONFIG_DEFAULT_TTL_STATUS",
    "beacon-get": "CONFIG_BEACON_STATUS",
    "gatt-proxy-get": "CONFIG_PROXY_STATUS",
    "relay-get": "CONFIG_RELAY_STATUS",
    "friend-get": "CONFIG_FRIEND_STATUS",
    "network-transmit-get": "CONFIG_NETWORK_TRANSMIT_STATUS",
    "netkey-get": "NETKEY_LIST",
    "appkey-get": "APPKEY_LIST",
    "sig-model-app-get": "MODEL_APP_LIST",
    "node-identity-get": "NODE_IDENTITY_STATUS",
    "heartbeat-pub-get": "CONFIG_HEARTBEAT_PUB_STATUS",
    "heartbeat-sub-get": "CONFIG_HEARTBEAT_SUB_STATUS",
}


# ===========================================================================
# Access-layer opcode codec (Mesh Profile §3.7.3.1)
# ===========================================================================

def encode_opcode(opcode: int, company_id: Optional[int] = None) -> bytes:
    """Encode an access opcode to its on-air octets.

    * SIG 1-octet: ``0x00``–``0x7F`` (except ``0x7F``, reserved) → one octet.
    * SIG 2-octet: ``0x8000``–``0xBFFF`` → two octets, **big-endian** (the top two bits are ``10``).
    * Vendor 3-octet: pass *company_id* (the opcode is then the 6-bit value ``0x00``–``0x3F``); emits
      ``0b11xxxxxx`` then the Company ID **little-endian**. Alternatively pass a pre-formed value whose
      top two bits are ``11`` with *company_id* ``None``.
    Raises ``ValueError`` on an out-of-range/reserved opcode."""
    if company_id is not None:
        if not 0x00 <= opcode <= 0x3F:
            raise ValueError(f"vendor opcode must be 6-bit (0x00..0x3F), got {opcode:#x}")
        return bytes([0xC0 | opcode]) + struct.pack("<H", company_id & 0xFFFF)
    op = int(opcode)
    if 0x00 <= op <= 0x7E:
        return bytes([op])
    if op == 0x7F:
        raise ValueError("opcode 0x7F is reserved")
    if 0x8000 <= op <= 0xBFFF:
        return struct.pack(">H", op)
    if 0xC00000 <= op <= 0xFFFFFF:
        # Pre-formed 3-octet vendor opcode: first octet 0b11xxxxxx, then CID little-endian.
        first = (op >> 16) & 0xFF
        cid = op & 0xFFFF
        return bytes([first]) + struct.pack("<H", cid)
    raise ValueError(f"opcode out of range: {op:#x}")


def decode_opcode(data: bytes) -> Tuple[Optional[int], int, Optional[int]]:
    """Decode the leading access opcode from *data*.

    Returns ``(opcode, length, company_id)``: *length* is the opcode's octet count (1/2/3), and
    *company_id* is set only for a vendor (3-octet) opcode (little-endian). For a vendor opcode the
    returned *opcode* is the full 3-octet value (first octet << 16 | CID), so it round-trips through
    :func:`encode_opcode`. ``(None, 0, None)`` for empty input or the reserved ``0x7F``."""
    b = bytes(data or b"")
    if not b:
        return None, 0, None
    first = b[0]
    if first == 0x7F:
        return None, 0, None                      # reserved
    if first & 0x80 == 0x00:                       # 1-octet SIG
        return first, 1, None
    if first & 0xC0 == 0x80:                       # 2-octet SIG (0b10......)
        if len(b) < 2:
            return None, 0, None
        return struct.unpack_from(">H", b, 0)[0], 2, None
    # 0b11...... → 3-octet vendor
    if len(b) < 3:
        return None, 0, None
    cid = struct.unpack_from("<H", b, 1)[0]
    return (first << 16) | cid, 3, cid


def split_access_pdu(data: bytes) -> Tuple[Optional[int], bytes, Optional[int]]:
    """Split an access PDU into ``(opcode, parameters, company_id)``. ``(None, b"", None)`` if the
    opcode cannot be decoded."""
    op, n, cid = decode_opcode(data)
    if op is None:
        return None, b"", None
    return op, bytes(data)[n:], cid


def build_access_pdu(opcode: int, params: bytes = b"", company_id: Optional[int] = None) -> bytes:
    """Build an access PDU from an opcode (+ optional vendor *company_id*) and parameter bytes."""
    return encode_opcode(opcode, company_id) + bytes(params)


def opcode_name(opcode: Optional[int]) -> Optional[str]:
    """Human name for a known Configuration opcode, else ``None``."""
    return OPCODE_NAMES.get(opcode) if opcode is not None else None


# ===========================================================================
# Key-index packing (Mesh Profile §4.3.1.1)
# ===========================================================================

def pack_key_index(index: int) -> bytes:
    """Pack a single 12-bit key index into 2 octets (little-endian, top 4 bits zero)."""
    return struct.pack("<H", int(index) & 0x0FFF)


def unpack_key_index(data: bytes) -> Optional[int]:
    """Unpack a single 12-bit key index from the first 2 octets. ``None`` if too short."""
    b = bytes(data or b"")
    if len(b) < 2:
        return None
    return struct.unpack_from("<H", b, 0)[0] & 0x0FFF


def pack_key_index_list(indexes) -> bytes:
    """Pack a list of 12-bit key indexes: each consecutive pair → 3 octets, a trailing single → 2."""
    idx = [int(i) & 0x0FFF for i in indexes]
    out = bytearray()
    i = 0
    while i + 1 < len(idx):
        a, b = idx[i], idx[i + 1]
        out += struct.pack("<H", a | ((b & 0x00F) << 12))   # octet0 + octet1-low
        out.append(b >> 4)                                   # octet2 (idx1[11:4])
        i += 2
    if i < len(idx):
        out += struct.pack("<H", idx[i])
    return bytes(out)


def unpack_key_index_list(data: bytes) -> List[int]:
    """Unpack a packed key-index list (§4.3.1.1): 3-octet pairs, then an optional 2-octet single."""
    b = bytes(data or b"")
    out: List[int] = []
    i = 0
    while i + 3 <= len(b):
        a = struct.unpack_from("<H", b, i)[0] & 0x0FFF
        c = struct.unpack_from("<H", b, i + 1)[0] >> 4
        out.extend((a, c))
        i += 3
    if len(b) - i >= 2:
        out.append(struct.unpack_from("<H", b, i)[0] & 0x0FFF)
    return out


# ===========================================================================
# Config-Client request builders (recon / enumeration focus)
# ===========================================================================

def config_composition_data_get(page: int = 0) -> bytes:
    """Config Composition Data Get (0x8008) — enumerate a node's elements + models (page, 1 octet)."""
    return build_access_pdu(CONFIG_OPCODES["DEV_COMP_GET"], bytes([page & 0xFF]))


def config_default_ttl_get() -> bytes:
    return build_access_pdu(CONFIG_OPCODES["CONFIG_DEFAULT_TTL_GET"])


def config_beacon_get() -> bytes:
    return build_access_pdu(CONFIG_OPCODES["CONFIG_BEACON_GET"])


def config_gatt_proxy_get() -> bytes:
    return build_access_pdu(CONFIG_OPCODES["CONFIG_PROXY_GET"])


def config_relay_get() -> bytes:
    return build_access_pdu(CONFIG_OPCODES["CONFIG_RELAY_GET"])


def config_friend_get() -> bytes:
    return build_access_pdu(CONFIG_OPCODES["CONFIG_FRIEND_GET"])


def config_network_transmit_get() -> bytes:
    return build_access_pdu(CONFIG_OPCODES["CONFIG_NETWORK_TRANSMIT_GET"])


def config_netkey_get() -> bytes:
    """Config NetKey Get (0x8042) — list the node's NetKey indexes."""
    return build_access_pdu(CONFIG_OPCODES["NETKEY_GET"])


def config_appkey_get(net_index: int) -> bytes:
    """Config AppKey Get (0x8001) — list the AppKeys bound to *net_index* (packed NetKeyIndex)."""
    return build_access_pdu(CONFIG_OPCODES["APPKEY_GET"], pack_key_index(net_index))


def config_sig_model_app_get(element_addr: int, model_id: int) -> bytes:
    """Config SIG Model App Get (0x804B) — list the AppKeys bound to a SIG model.
    ElementAddress (2, LE) + ModelIdentifier (2, LE)."""
    return build_access_pdu(CONFIG_OPCODES["MODEL_APP_GET"],
                            struct.pack("<HH", element_addr & 0xFFFF, model_id & 0xFFFF))


def config_node_identity_get(net_index: int) -> bytes:
    """Config Node Identity Get (0x8046) — NetKeyIndex (packed, 2 octets)."""
    return build_access_pdu(CONFIG_OPCODES["NODE_IDENTITY_GET"], pack_key_index(net_index))


def config_heartbeat_pub_get() -> bytes:
    return build_access_pdu(CONFIG_OPCODES["CONFIG_HEARTBEAT_PUB_GET"])


def config_heartbeat_sub_get() -> bytes:
    return build_access_pdu(CONFIG_OPCODES["CONFIG_HEARTBEAT_SUB_GET"])


def config_node_reset() -> bytes:
    """Config Node Reset (0x8049) — remove the node from the network. **Destructive** to the peer's
    provisioning; a caller must gate this behind explicit authorization at the verb layer."""
    return build_access_pdu(CONFIG_OPCODES["NODE_RESET"])


# ===========================================================================
# Config-Server response parsers
# ===========================================================================

def parse_composition_data_status(params: bytes) -> Dict:
    """Parse Config Composition Data Status (0x02), Page 0 (Mesh Profile §4.2.1).

    Returns ``{page, cid, pid, vid, crpl, features:{relay,proxy,friend,low_power}, features_raw,
    elements:[{index, location, num_sig, num_vendor, sig_models:[...], vendor_models:[{company_id,
    model_id}]}], truncated}``. SIG/vendor model IDs are little-endian; a vendor model id is
    ``company_id`` (2) + ``model_id`` (2). Only Page 0 is structured; other pages return the raw page
    bytes. Never raises."""
    b = bytes(params or b"")
    if len(b) < 1:
        return {"error": "short: no page octet", "truncated": True}
    page = b[0]
    body = b[1:]
    if page != 0:
        return {"page": page, "raw": body.hex(),
                "note": "only page 0 is structured by this parser"}
    if len(body) < 10:
        return {"page": page, "error": "short: need >= 10 octets for the page-0 header",
                "truncated": True}
    cid, pid, vid, crpl, feats = struct.unpack_from("<HHHHH", body, 0)
    elements: List[Dict] = []
    off = 10
    truncated = False
    idx = 0
    while off < len(body):
        if off + 4 > len(body):
            truncated = True
            break
        loc, num_s, num_v = struct.unpack_from("<HBB", body, off)
        off += 4
        sig_models: List[int] = []
        vendor_models: List[Dict] = []
        for _ in range(num_s):
            if off + 2 > len(body):
                truncated = True
                break
            sig_models.append(struct.unpack_from("<H", body, off)[0])
            off += 2
        if not truncated:
            for _ in range(num_v):
                if off + 4 > len(body):
                    truncated = True
                    break
                comp, mod = struct.unpack_from("<HH", body, off)
                vendor_models.append({"company_id": comp, "model_id": mod})
                off += 4
        elements.append({"index": idx, "location": loc, "num_sig": num_s, "num_vendor": num_v,
                         "sig_models": sig_models, "vendor_models": vendor_models})
        idx += 1
        if truncated:
            break
    return {
        "page": page, "cid": cid, "pid": pid, "vid": vid, "crpl": crpl,
        "features_raw": feats,
        "features": {name: bool(feats & (1 << bit)) for bit, name in FEATURE_BITS.items()},
        "elements": elements, "truncated": truncated,
    }


def _one_octet(params: bytes, field: str) -> Dict:
    b = bytes(params or b"")
    if len(b) < 1:
        return {"error": f"short: no {field} octet", "truncated": True}
    return {field: b[0], "truncated": False}


def parse_default_ttl_status(params: bytes) -> Dict:
    """Config Default TTL Status (0x800E): TTL (1 octet)."""
    return _one_octet(params, "ttl")


_ON_OFF = {0x00: "disabled", 0x01: "enabled", 0x02: "not_supported"}
# Secure Network Beacon state is binary (off/on) only — unlike GATT Proxy / Friend it has no
# "not supported" value (Mesh Profile §4.2.3.1), so it uses its own table and maps any other
# octet to "reserved" rather than borrowing _ON_OFF's 0x02 → "not_supported".
_BEACON_STATE = {0x00: "disabled", 0x01: "enabled"}


def parse_beacon_status(params: bytes) -> Dict:
    """Config Beacon Status (0x800B): Beacon (0 off / 1 on)."""
    r = _one_octet(params, "beacon")
    if "beacon" in r:
        r["state"] = _BEACON_STATE.get(r["beacon"], "reserved")
    return r


def parse_gatt_proxy_status(params: bytes) -> Dict:
    """Config GATT Proxy Status (0x8014): GATT Proxy (0 off / 1 on / 2 not-supported)."""
    r = _one_octet(params, "gatt_proxy")
    if "gatt_proxy" in r:
        r["state"] = _ON_OFF.get(r["gatt_proxy"], "reserved")
    return r


def parse_friend_status(params: bytes) -> Dict:
    """Config Friend Status (0x8011): Friend (0 off / 1 on / 2 not-supported)."""
    r = _one_octet(params, "friend")
    if "friend" in r:
        r["state"] = _ON_OFF.get(r["friend"], "reserved")
    return r


def _retransmit(octet: int) -> Dict:
    # Count (bits 0..2) + Interval Steps (bits 3..7); interval = (steps + 1) * 10 ms (§4.2.19/§4.2.18).
    count = octet & 0x07
    steps = (octet >> 3) & 0x1F
    return {"count": count, "steps": steps, "interval_ms": (steps + 1) * 10}


def parse_relay_status(params: bytes) -> Dict:
    """Config Relay Status (0x8028): Relay (1) + Relay Retransmit (count[0:3], steps[3:8])."""
    b = bytes(params or b"")
    if len(b) < 2:
        return {"error": "short: need 2 octets (relay + retransmit)", "truncated": True}
    return {"relay": b[0], "state": _ON_OFF.get(b[0], "reserved"),
            "retransmit": _retransmit(b[1]), "truncated": False}


def parse_network_transmit_status(params: bytes) -> Dict:
    """Config Network Transmit Status (0x8025): Network Transmit (count[0:3], steps[3:8])."""
    b = bytes(params or b"")
    if len(b) < 1:
        return {"error": "short: no transmit octet", "truncated": True}
    return {"transmit": _retransmit(b[0]), "truncated": False}


def parse_netkey_list(params: bytes) -> Dict:
    """Config NetKey List (0x8043): a packed list of NetKey indexes."""
    return {"netkey_indexes": unpack_key_index_list(params)}


def parse_appkey_list(params: bytes) -> Dict:
    """Config AppKey List (0x8002): Status (1) + NetKeyIndex (packed, 2) + packed AppKey indexes."""
    b = bytes(params or b"")
    if len(b) < 3:
        return {"error": "short: need >= 3 octets (status + netkey index)", "truncated": True}
    status = b[0]
    net_index = unpack_key_index(b[1:3])
    return {"status": status, "net_index": net_index,
            "appkey_indexes": unpack_key_index_list(b[3:])}


def parse_sig_model_app_list(params: bytes) -> Dict:
    """Config SIG Model App List (0x804C): Status (1) + ElementAddress (2) + ModelIdentifier (2) +
    packed AppKey indexes."""
    b = bytes(params or b"")
    if len(b) < 5:
        return {"error": "short: need >= 5 octets (status + element + model)", "truncated": True}
    status = b[0]
    element_addr, model_id = struct.unpack_from("<HH", b, 1)
    return {"status": status, "element_addr": element_addr, "model_id": model_id,
            "appkey_indexes": unpack_key_index_list(b[5:])}


# opcode -> parser for the Config-Server status/list messages this module structures.
_STATUS_PARSERS = {
    CONFIG_OPCODES["DEV_COMP_STATUS"]: parse_composition_data_status,
    CONFIG_OPCODES["CONFIG_DEFAULT_TTL_STATUS"]: parse_default_ttl_status,
    CONFIG_OPCODES["CONFIG_BEACON_STATUS"]: parse_beacon_status,
    CONFIG_OPCODES["CONFIG_PROXY_STATUS"]: parse_gatt_proxy_status,
    CONFIG_OPCODES["CONFIG_FRIEND_STATUS"]: parse_friend_status,
    CONFIG_OPCODES["CONFIG_RELAY_STATUS"]: parse_relay_status,
    CONFIG_OPCODES["CONFIG_NETWORK_TRANSMIT_STATUS"]: parse_network_transmit_status,
    CONFIG_OPCODES["NETKEY_LIST"]: parse_netkey_list,
    CONFIG_OPCODES["APPKEY_LIST"]: parse_appkey_list,
    CONFIG_OPCODES["MODEL_APP_LIST"]: parse_sig_model_app_list,
}


def parse_access_message(data: bytes) -> Dict:
    """Decode a captured access PDU: split the opcode, name it, and (for the Config-Server status/list
    messages this module structures) decode its parameters. Returns ``{opcode, opcode_name, company_id,
    params (hex), decoded?}``; for a vendor or unknown opcode the parameters are left as raw hex. Never
    raises — this is the offline access-layer dissector for a captured ``MessageReceived`` payload."""
    op, params, cid = split_access_pdu(data)
    if op is None:
        return {"error": "undecodable opcode", "raw": bytes(data or b"").hex()}
    out: Dict = {"opcode": op, "opcode_name": opcode_name(op),
                 "company_id": cid, "params": params.hex()}
    parser = _STATUS_PARSERS.get(op)
    if parser is not None:
        out["decoded"] = parser(params)
    return out
