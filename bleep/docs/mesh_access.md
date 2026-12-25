# Bluetooth Mesh — access-layer / Configuration-model codec

`bleep.mesh.access` is a **pure, hardware-free** codec for Bluetooth Mesh **access-layer PDUs** and the
Foundation **Configuration model** (Config-Client requests + Config-Server responses). It is the mesh
analogue of the HCI-layer CS / DBAF parsers: no D-Bus, no `bluetooth-meshd`, no crypto — just bytes in,
structured data out (and back).

## Why this layer

BlueZ's `bluetooth-meshd` owns the network and upper-transport layers (encryption, sequence numbers,
segmentation). An application exchanges only the **access-layer PDU** with it:

- send: `org.bluez.mesh.Node1.Send(element, dest, key_index, data)` /
  `DevKeySend(...)` — `data` is the access PDU (see `bleep/mesh/node.py`).
- receive: `org.bluez.mesh.Element1.MessageReceived(src, key_index, data)` /
  `DevKeyMessageReceived(...)` — `data` is the access PDU (see `bleep/mesh/element.py`).

Until now BLEEP had the D-Bus plumbing to move those bytes but **no codec to build or read them**. This
module fills that gap, so a provisioned BLEEP node can enumerate a peer's configuration and a captured
`MessageReceived` payload can be dissected offline.

## What it does

| Area | Functions |
|------|-----------|
| **Opcode codec** (§3.7.3.1) | `encode_opcode` / `decode_opcode` / `split_access_pdu` / `build_access_pdu` — 1/2/3-octet SIG + vendor (little-endian Company ID) opcodes |
| **Key-index packing** (§4.3.1.1) | `pack_key_index` / `unpack_key_index` / `pack_key_index_list` / `unpack_key_index_list` — two 12-bit indexes per three octets |
| **Config opcodes** | `CONFIG_OPCODES` / `OPCODE_NAMES` / `opcode_name` — the full `OP_*` table |
| **Config-Client requests** | `config_composition_data_get`, `config_default_ttl_get`, `config_beacon_get`, `config_gatt_proxy_get`, `config_relay_get`, `config_friend_get`, `config_network_transmit_get`, `config_netkey_get`, `config_appkey_get`, `config_sig_model_app_get`, `config_node_identity_get`, `config_heartbeat_pub_get`, `config_heartbeat_sub_get`, `config_node_reset` |
| **Config-Server responses** | `parse_composition_data_status` (Page 0 element/model enumeration), `parse_default_ttl_status`, `parse_beacon_status`, `parse_gatt_proxy_status`, `parse_relay_status`, `parse_friend_status`, `parse_network_transmit_status`, `parse_netkey_list`, `parse_appkey_list`, `parse_sig_model_app_list` |
| **Dispatcher** | `parse_access_message(data)` — split + name + decode a captured PDU |

The centrepiece is **`parse_composition_data_status`**: Composition Data Page 0 enumerates a node's
elements and, per element, its SIG (2-octet) and vendor (4-octet) model IDs plus the relay/proxy/friend/
low-power feature bits — the foundational map of a mesh node's attack surface (the "Config-Server
enumeration" recon that the mesh scoping flagged as missing).

Parsers never raise: short/malformed input is reported via `error` / `truncated` keys.

### Status `state` values

The single-octet on/off-style status parsers keep the raw octet (e.g. `beacon`, `gatt_proxy`,
`friend`, `relay`) **and** add a human `state` label. The Secure Network Beacon state is binary — it
has **no "not supported" value** (Mesh Profile §4.2.3.1) — whereas GATT Proxy, Friend and Relay each
define a `0x02` "not supported" state. Any other octet is `reserved`:

| Parser | `0x00` | `0x01` | `0x02` | other |
|--------|--------|--------|--------|-------|
| `parse_beacon_status` | `disabled` | `enabled` | `reserved` | `reserved` |
| `parse_gatt_proxy_status` | `disabled` | `enabled` | `not_supported` | `reserved` |
| `parse_friend_status` | `disabled` | `enabled` | `not_supported` | `reserved` |
| `parse_relay_status` | `disabled` | `enabled` | `not_supported` | `reserved` |

The raw octet is always preserved alongside `state`, so an out-of-spec value is still visible.
`parse_relay_status` additionally decodes the Relay Retransmit octet (`count`, interval `steps`,
`interval_ms`); `parse_default_ttl_status` returns the raw `ttl` octet (no `state`).

## Offline CLI verbs (hardware-free)

```
bleep mesh config-build <request> [--page N] [--net-index N] [--element A --model M]
bleep mesh config-decode <hex>
```

- **`config-build`** emits a Config-Client request PDU as hex, ready to feed to `mesh send --data`
  (once attached to a provisioned node). Requests: `composition-data-get`, `default-ttl-get`,
  `beacon-get`, `gatt-proxy-get`, `relay-get`, `friend-get`, `network-transmit-get`, `netkey-get`,
  `appkey-get`, `sig-model-app-get`, `node-identity-get`, `heartbeat-pub-get`, `heartbeat-sub-get`,
  `node-reset`.
- **`config-decode`** dissects a captured access PDU (e.g. a logged `MessageReceived` payload) and
  prints the structured JSON.

Both touch neither `bluetooth-meshd` nor the bus — they are pure codec front-ends.

Example — build a Composition Data Get, then dissect a captured Status:

```
$ bleep mesh config-build composition-data-get
800800
$ bleep mesh config-decode 0200f1050200030005000b00000001000010
{ "opcode": 2, "opcode_name": "DEV_COMP_STATUS", ...,
  "decoded": { "page": 0, "cid": 1521, ..., "elements": [ { "sig_models": [4096], ... } ] } }
```

## Provenance (verified 2026-10-28)

- **Access opcode format** — Bluetooth **Mesh Profile 1.0.1 §3.7.3.1** (Table 3.43); cross-checked
  against the Zephyr and Nordic mesh stacks.
- **Configuration opcodes** — pinned verbatim from BlueZ upstream `tools/mesh/config-model.h` (`OP_*`).
- **Composition Data Page 0** — Mesh Profile **§4.2.1** (CID/PID/VID/CRPL/Features, then per element
  Loc/NumS/NumV + SIG [2-octet] / vendor [4-octet] model IDs; all little-endian; Features bits 0..3 =
  relay/proxy/friend/low-power).
- **Key-index packing** — Mesh Profile **§4.3.1.1**, matching Zephyr `key_idx_pack_pair` /
  `key_idx_unpack_pair` (octet0 = idx0[7:0]; octet1 = idx0[11:8] | idx1[3:0]<<4; octet2 = idx1[11:4]).

## Live Config-Client recon verb (`mesh config`)

The offline codec is also wired to the live `DevKeySend` / `DevKeyMessageReceived` plumbing as a
**read-only recon** verb that enumerates a provisioned node's Configuration Server:

```
bleep mesh config <request> --token T --dest ADDR [--subnet N] [--local]
                            [--net-index K] [--page P] [--element A --model M] [--timeout S]
```

It attaches to a provisioned node (`--token` from a prior `mesh create-network` / `import` / `join` /
attach — see the network-lifecycle verbs), builds the chosen
Config-Client GET with the access codec, `DevKeySend`s it to `--dest` on subnet `--subnet` using the
**remote** node's device key (default; `--local` uses the local node's own key), and decodes the
Config-Server Status delivered on `Element1.DevKeyMessageReceived` (correlated by the expected status
opcode). The request set is the recon GETs in `access.CONFIG_GET_REQUESTS` — `composition-data-get`,
`default-ttl-get`, `beacon-get`, `gatt-proxy-get`, `relay-get`, `friend-get`, `network-transmit-get`,
`netkey-get`, `appkey-get`, `sig-model-app-get`, `node-identity-get`, `heartbeat-pub-get`,
`heartbeat-sub-get`. **`node-reset` is deliberately excluded** (it is destructive — it stays available
offline via `config-build` + `send` under explicit operator control).

```
$ bleep mesh config composition-data-get --token 0x4a1b --dest 0x0005
{ "request": "composition-data-get", "dest": 5, "source": 5,
  "response": { "opcode_name": "DEV_COMP_STATUS",
                "decoded": { "cid": 1521, ..., "elements": [ ... ] } } }
```

The verb shares the `_build_config_pdu` request→PDU map with `config-build` (one source of truth) and
reuses the access codec for the reply decode; statuses without a structured parser
(`node-identity-get` / `heartbeat-*-get`) return the opcode + name + raw params. The pure helpers
(`_build_config_pdu`, `_match_config_status`, `_expected_status_opcode`) and the CLI↔codec request
parity are unit-tested in `tests/test_mesh_cli.py`; the D-Bus/GLib **session** needs a running
`bluetooth-meshd` with a provisioned node and is operator-validated (**MESH-3**), like the `provision`
session.

## Scope & the hardware boundary

This layer — codec + the two offline verbs + the live `config` recon verb — is the **access-layer**
slice of the mesh Config-Client work. meshd's cooperative API still cannot observe or inject at the
advertising / network / beacon layers (that needs a sniffer radio); this module operates purely at the
access layer, where meshd hands the application the decrypted PDU. Remaining mesh attack/recon gaps
(provisioning MITM, relay/network-layer + beacon/PB-ADV sniffing) are out of scope for a cooperative
meshd client and tracked separately.
