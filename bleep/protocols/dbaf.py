"""Bluetooth Core 6.0 Decision-Based Advertising Filtering (DBAF) — HCI command decode (DBAF-0).

Pure protocol layer: the **host-side** DBAF HCI commands, their parameter parsers, and byte-exact
builders for round-trip testing. There is **no HCI I/O here** — feed these parsers the command
parameters read elsewhere (an HCI user channel / mgmt 0x5B / a btmon or :mod:`bleep.protocols.iso`
HCI-monitor capture via :func:`bleep.protocols.iso._parse_hci_mon_command`).

DBAF lets an advertiser attach *decision data* to extended-advertising PDUs and a scanner/initiator
apply *decision instructions* (a list of tests) to each received ``ADV_DECISION_IND`` PDU, deciding
whether to fetch the AUX payload — a controller-side primary-channel filter. This module decodes both
the two HCI configuration commands (**DBAF-0**) and the on-air ``ADV_DECISION_IND`` Decision Data field
(**DBAF-1**): :func:`parse_decision_data` splits the Decision Type Flags, the optional Resolvable Tag,
and the trailing Arbitrary Data. DBAF-1 lives here (not in ``analysis/adv_dissect``) because the
Decision Data field is a **Link-Layer PDU** field carried in the primary-channel decision PDU — BlueZ
never surfaces it as a GAP AD structure, so it only arrives from a raw LL capture, the same capture
provenance as the HCI decoders. (A full ``ADV_DECISION_IND`` Extended-Header parse — the Common
Extended Advertising Payload Format, §2.3.4, shared across every extended PDU — remains out of scope.)

Provenance (verified against **Bluetooth Core Specification 6.0, Vol 4, Part E**, the Host Controller
Interface Functional Specification; parameter tables read from the rendered spec, 2026-10-28):

* **LE Set Decision Data** — opcode **0x2080** (OGF 0x08 / OCF 0x0080), **§7.8.144**:
  ``Advertising_Handle``(1) ``Decision_Type_Flags``(1) ``Decision_Data_Length``(1, 0–8)
  ``Decision_Data``(Decision_Data_Length). ``Decision_Type_Flags`` bit 0 = a Resolvable Tag subfield
  is present in the decision data.
* **LE Set Decision Instructions** — opcode **0x2081** (OGF 0x08 / OCF 0x0081), **§7.8.145**:
  ``Num_Tests``(1) then three parallel arrays — ``Test_Flags[i]``(Num_Tests×1), ``Test_Field[i]``
  (Num_Tests×1), ``Test_Parameters[i]``(Num_Tests×16). Per-test size = 18 octets, so the whole
  command is ``1 + 18·Num_Tests`` octets.
  * ``Test_Flags[i]`` bits: 0 = start of a new test group; 1 = pass if the relevant field is present
    and the check passes; 2 = pass if present and the check fails; 3 = pass if the field is absent
    (Table 7.5).
  * ``Test_Field[i]`` (the "relevant field"): 0 = Resolvable Tag, 6 = AdvMode, 7 = RSSI, 8 = path loss,
    9 = AdvA, 17–24 = Arbitrary Data of exactly N−16 octets, 33–40 = Arbitrary Data of at least N−32
    octets, 49–56 = Arbitrary Data of 1..N−48 octets, 240–255 = vendor-specific.

On-air layout (verified against **Bluetooth Core Specification 6.0, Vol 6, Part B**, the Link Layer
Specification; captured 2026-10-31):

* **ADV_DECISION_IND** — advertising physical channel PDU Type **0b1001** (**Table 2.3**), a
  primary-channel "decision PDU". Its Payload is the Common Extended Advertising Payload Format
  (Extended Header + Decision Data) — **§2.3.1.11**.
* **Decision Data** field (§2.3.1.11): ``Decision_Type_Flags`` then, for each flag bit that is set, its
  subfield, then the trailing ``Arbitrary Data`` ("Any octets of the Decision Data following these
  subfields form the Arbitrary Data subfield"). Bit 0 = a Resolvable Tag subfield is present (**Table
  2.11**); all other bits are RFU. The Decision Type Flags field is **1 octet** (per the HCI
  ``Decision_Type_Flags``, §7.8.144; Figures 2.10–2.11 are non-textual images).
* **Resolvable Tag** (§2.3.1.11, Figure 2.12) = ``Prand`` ∥ ``Hash``; a tag resolves against a Host key
  when ``Hash == ah(key, prand)``. The ``ah`` function (**[Vol 3] Part H §2.2.2**) takes a 24-bit ``r``
  and yields a 24-bit value, so ``Prand`` and ``Hash`` are **3 octets each → a 6-octet tag**
  (corroborated by the RPA definition in [Vol 6] Part B §1.3.2.2: "a 24-bit random part (prand) and a
  24-bit hash part"). Figure 2.12 is a non-textual image, so the decoder exposes the 6-octet tag whole
  and does not assert the internal Prand/Hash octet order; resolution (the ``ah`` check) is a host-side
  step outside this pure decoder.

The parsers never raise: short/malformed input is reported via a ``truncated`` flag (and an ``error``
string where nothing could be parsed), mirroring the CS subevent-result parser. See
``bleep/docs/channel_sounding.md`` for the sibling CS layer and the DBAF/ISOAL plan.
"""
from __future__ import annotations

from typing import Dict, List, Optional

__all__ = [
    "HCI_OP_LE_SET_DECISION_DATA", "HCI_OP_LE_SET_DECISION_INSTRUCTIONS",
    "DBAF_OPCODES", "DECISION_DATA_MAX_LEN", "TEST_PARAMETERS_LEN", "PER_TEST_LEN",
    "DECISION_TYPE_RESOLVABLE_TAG", "ADV_DECISION_IND_PDU_TYPE", "RESOLVABLE_TAG_LEN",
    "test_field_name", "parse_set_decision_data", "parse_set_decision_instructions",
    "decode_dbaf_command", "build_set_decision_data", "build_set_decision_instructions",
    "parse_decision_data", "build_decision_data",
]

# -- HCI command opcodes (OGF 0x08) -----------------------------------------
HCI_OP_LE_SET_DECISION_DATA = 0x2080          # §7.8.144 (OCF 0x0080)
HCI_OP_LE_SET_DECISION_INSTRUCTIONS = 0x2081  # §7.8.145 (OCF 0x0081)
DBAF_OPCODES = {HCI_OP_LE_SET_DECISION_DATA, HCI_OP_LE_SET_DECISION_INSTRUCTIONS}

# -- sizes / flags (verified §7.8.144 / §7.8.145) ---------------------------
DECISION_DATA_MAX_LEN = 8      # Decision_Data_Length range 0..8 (§7.8.144)
TEST_PARAMETERS_LEN = 16       # Test_Parameters[i] is 16 octets (§7.8.145)
PER_TEST_LEN = 1 + 1 + TEST_PARAMETERS_LEN   # Test_Flags(1) + Test_Field(1) + Test_Parameters(16) = 18
DECISION_TYPE_RESOLVABLE_TAG = 0x01          # Decision_Type_Flags bit 0

# -- on-air ADV_DECISION_IND PDU + Decision Data (DBAF-1, [Vol 6] Part B) ----
ADV_DECISION_IND_PDU_TYPE = 0x09   # advertising-channel PDU Type 0b1001 (Vol 6 Part B, Table 2.3)
RESOLVABLE_TAG_LEN = 6             # Prand(3) ∥ Hash(3) — see parse_decision_data / module docstring


def test_field_name(value: int) -> str:
    """Human name for a ``Test_Field[i]`` value (§7.8.145). Covers the enumerated fields and the three
    banded Arbitrary-Data ranges; unknown values are reported as reserved/vendor."""
    v = int(value) & 0xFF
    fixed = {0: "Resolvable Tag", 6: "AdvMode", 7: "RSSI", 8: "path loss", 9: "AdvA"}
    if v in fixed:
        return fixed[v]
    if 17 <= v <= 24:
        return f"Arbitrary Data (exactly {v - 16} octets)"
    if 33 <= v <= 40:
        return f"Arbitrary Data (at least {v - 32} octets)"
    if 49 <= v <= 56:
        return f"Arbitrary Data (1..{v - 48} octets)"
    if 240 <= v <= 255:
        return "vendor-specific"
    return "reserved"


def parse_set_decision_data(params: bytes) -> Dict:
    """Decode **LE Set Decision Data** (0x2080, §7.8.144) command parameters.

    Returns ``{advertising_handle, decision_type_flags, resolvable_tag_present, decision_data_length,
    decision_data (hex), truncated}``. ``truncated`` is True when the buffer is shorter than the
    fixed header or than the declared ``Decision_Data_Length``. Never raises; a buffer too short even
    for the 3-octet header returns ``{"error": ..., "truncated": True}``.
    """
    b = bytes(params or b"")
    if len(b) < 3:
        return {"error": "short: need >= 3 octets for Advertising_Handle/Decision_Type_Flags/Length",
                "truncated": True}
    handle, type_flags, data_len = b[0], b[1], b[2]
    data = b[3:3 + data_len]
    return {
        "advertising_handle": handle,
        "decision_type_flags": type_flags,
        "resolvable_tag_present": bool(type_flags & DECISION_TYPE_RESOLVABLE_TAG),
        "decision_data_length": data_len,
        "decision_data": data.hex(),
        "truncated": len(data) < data_len,
    }


def parse_set_decision_instructions(params: bytes) -> Dict:
    """Decode **LE Set Decision Instructions** (0x2081, §7.8.145) command parameters.

    Layout: ``Num_Tests``(1) then the parallel arrays ``Test_Flags[N]``, ``Test_Field[N]``,
    ``Test_Parameters[N·16]``. Returns ``{num_tests, tests:[...], truncated}`` where each test is
    ``{index, test_flags, start_of_group, pass_if_present_and_pass, pass_if_present_and_fail,
    pass_if_absent, test_field, test_field_name, test_parameters (hex)}``. Parses as many whole tests
    as the buffer holds and sets ``truncated`` if fewer than ``Num_Tests`` are present. Never raises.
    """
    b = bytes(params or b"")
    if len(b) < 1:
        return {"error": "short: need >= 1 octet for Num_Tests", "truncated": True}
    num_tests = b[0]
    body = b[1:]
    # The three arrays are stored consecutively, each Num_Tests long (16× for Test_Parameters).
    flags_off = 0
    field_off = num_tests
    param_off = num_tests * 2
    available = len(body)
    tests: List[Dict] = []
    for i in range(num_tests):
        fo, do = flags_off + i, field_off + i
        po = param_off + i * TEST_PARAMETERS_LEN
        if do >= available or po + TEST_PARAMETERS_LEN > available:
            break   # buffer does not hold this whole test
        flags = body[fo]
        field = body[do]
        tests.append({
            "index": i,
            "test_flags": flags,
            "start_of_group": bool(flags & 0x01),
            "pass_if_present_and_pass": bool(flags & 0x02),
            "pass_if_present_and_fail": bool(flags & 0x04),
            "pass_if_absent": bool(flags & 0x08),
            "test_field": field,
            "test_field_name": test_field_name(field),
            "test_parameters": body[po:po + TEST_PARAMETERS_LEN].hex(),
        })
    return {"num_tests": num_tests, "tests": tests, "truncated": len(tests) < num_tests}


def decode_dbaf_command(hci_opcode: int, params: bytes) -> Optional[Dict]:
    """Dispatch a captured HCI command to the matching DBAF parser. Returns the decoded dict with a
    ``command``/``opcode`` tag, or ``None`` if *hci_opcode* is not a DBAF command (so a monitor
    consumer can ignore non-DBAF traffic cheaply)."""
    op = int(hci_opcode)
    if op == HCI_OP_LE_SET_DECISION_DATA:
        out = parse_set_decision_data(params)
        out.update(command="LE Set Decision Data", opcode=op)
        return out
    if op == HCI_OP_LE_SET_DECISION_INSTRUCTIONS:
        out = parse_set_decision_instructions(params)
        out.update(command="LE Set Decision Instructions", opcode=op)
        return out
    return None


# -- builders (byte-exact; for round-trip tests and any future accept-probe) --

def build_set_decision_data(advertising_handle: int, decision_type_flags: int,
                            decision_data: bytes = b"") -> bytes:
    """Build the **LE Set Decision Data** (0x2080) command parameters (§7.8.144). Raises ``ValueError``
    on an out-of-range handle (0x00–0xEF) or decision data longer than 8 octets."""
    if not 0x00 <= int(advertising_handle) <= 0xEF:
        raise ValueError(f"Advertising_Handle out of range 0x00..0xEF: {advertising_handle:#x}")
    data = bytes(decision_data)
    if len(data) > DECISION_DATA_MAX_LEN:
        raise ValueError(f"Decision_Data too long: {len(data)} > {DECISION_DATA_MAX_LEN}")
    return bytes([int(advertising_handle) & 0xFF, int(decision_type_flags) & 0xFF, len(data)]) + data


def build_set_decision_instructions(tests) -> bytes:
    """Build the **LE Set Decision Instructions** (0x2081) command parameters (§7.8.145) from an
    iterable of ``(test_flags, test_field, test_parameters)`` tuples. Each ``test_parameters`` is
    right-zero-padded / truncated to 16 octets. Raises ``ValueError`` on an empty list (Num_Tests 0 is
    Reserved) or a > 16-octet Test_Parameters."""
    tests = list(tests)
    if not tests:
        raise ValueError("Num_Tests must be >= 1 (0 is Reserved for future use)")
    flags_arr, field_arr, param_arr = bytearray(), bytearray(), bytearray()
    for flags, field, tp in tests:
        tp = bytes(tp)
        if len(tp) > TEST_PARAMETERS_LEN:
            raise ValueError(f"Test_Parameters too long: {len(tp)} > {TEST_PARAMETERS_LEN}")
        flags_arr.append(int(flags) & 0xFF)
        field_arr.append(int(field) & 0xFF)
        param_arr += tp.ljust(TEST_PARAMETERS_LEN, b"\x00")
    return bytes([len(tests) & 0xFF]) + bytes(flags_arr) + bytes(field_arr) + bytes(param_arr)


# -- on-air ADV_DECISION_IND Decision Data decode (DBAF-1, [Vol 6] Part B) ----

def parse_decision_data(data: bytes) -> Dict:
    """Decode the on-air **Decision Data** field of an ``ADV_DECISION_IND`` PDU (Vol 6 Part B §2.3.1.11).

    Layout: ``Decision_Type_Flags``(1) then, for each flag bit set, its subfield, then the trailing
    ``Arbitrary Data``. Only bit 0 (Resolvable Tag — a 6-octet ``Prand``∥``Hash`` subfield) is defined;
    all other bits are RFU.

    Returns ``{decision_type_flags, resolvable_tag_present, reserved_flags, resolvable_tag (hex, when
    present), arbitrary_data (hex), truncated}``. When a reserved flag bit is set the undefined subfield
    sizes make the remainder unattributable, so ``undecoded`` (hex) carries the bytes after the flags and
    ``arbitrary_data`` is omitted. Never raises; a buffer too short for the 1-octet flags returns
    ``{"error": ..., "truncated": True}``.
    """
    b = bytes(data or b"")
    if len(b) < 1:
        return {"error": "short: need >= 1 octet for Decision_Type_Flags", "truncated": True}
    flags = b[0]
    reserved = flags & ~DECISION_TYPE_RESOLVABLE_TAG
    out: Dict = {
        "decision_type_flags": flags,
        "resolvable_tag_present": bool(flags & DECISION_TYPE_RESOLVABLE_TAG),
        "reserved_flags": reserved,
        "truncated": False,
    }
    off = 1
    if flags & DECISION_TYPE_RESOLVABLE_TAG:
        tag = b[off:off + RESOLVABLE_TAG_LEN]
        out["resolvable_tag"] = tag.hex()
        if len(tag) < RESOLVABLE_TAG_LEN:
            out["truncated"] = True
            return out      # tag incomplete -> cannot locate what follows
        off += RESOLVABLE_TAG_LEN
    if reserved:
        # RFU subfields sit between the known subfields and the Arbitrary Data; their sizes are not
        # defined, so the remainder cannot be safely attributed to Arbitrary Data.
        out["undecoded"] = b[off:].hex()
        return out
    out["arbitrary_data"] = b[off:].hex()
    return out


def build_decision_data(decision_type_flags: int, resolvable_tag: bytes = b"",
                        arbitrary_data: bytes = b"") -> bytes:
    """Build an on-air **Decision Data** field (§2.3.1.11) for round-trip tests. ``resolvable_tag`` must
    be exactly ``RESOLVABLE_TAG_LEN`` octets iff bit 0 of *decision_type_flags* is set, and empty
    otherwise. Raises ``ValueError`` on a mismatch or on reserved flag bits (whose layout is undefined)."""
    flags = int(decision_type_flags) & 0xFF
    if flags & ~DECISION_TYPE_RESOLVABLE_TAG:
        raise ValueError(f"reserved Decision_Type_Flags bits set: {flags:#04x} (subfield layout undefined)")
    tag = bytes(resolvable_tag)
    if flags & DECISION_TYPE_RESOLVABLE_TAG:
        if len(tag) != RESOLVABLE_TAG_LEN:
            raise ValueError(f"Resolvable Tag must be {RESOLVABLE_TAG_LEN} octets when bit 0 is set, "
                             f"got {len(tag)}")
    elif tag:
        raise ValueError("Resolvable Tag given but bit 0 of Decision_Type_Flags is clear")
    return bytes([flags]) + tag + bytes(arbitrary_data)
