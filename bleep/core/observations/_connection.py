"""Database connection, schema, and migration logic for the BLEEP observation DB.

This module is internal to the observations package. External code should
import from ``bleep.core.observations`` directly.
"""
from __future__ import annotations

import json as _json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from bleep.core.log import print_and_log, LOG__DEBUG, LOG__GENERAL, LOG__DATABASE
from bleep.core.time_utils import utc_now, utc_now_iso

# ---------------------------------------------------------------------------
# Module-level state --------------------------------------------------------
# ---------------------------------------------------------------------------

# Reentrant so a ``_db_cursor`` opened while already holding the lock (e.g. lazy
# ``_init_db`` on first use, or nested helper calls) does not self-deadlock.
_DB_LOCK = threading.RLock()
_DB_CONN: sqlite3.Connection | None = None

def _get_db_path() -> Path:
    return Path(os.getenv("BLEEP_DB_PATH", Path.home() / ".bleep" / "observations.db"))

_DB_PATH = _get_db_path()

_SCHEMA_VERSION = 35  # v35: device_field_history (C2 — structured per-column identity-change history {mac,field,old_value,new_value,ts,source}; replaces C1's signal_events ride-along; append-only, FK-less, backfilled from signal_events device_field_change rows); v34: security_maps.service_rollup (Phase D service-level encryption-gate rollup; computed from permission_map+mapping, persisted as a self-contained summary like the v32 UUID hashes); v21: hfp_observations; v22: media_transports.codec_name; v23: audio_captures; v24: addr_subtype/identity_key + identities; v25: discoverable_mode; v26: adv_reports PHY/periodic-interval (HCI LE Ext Adv Report; BT5 controllers only); v27: security_maps.write_results (brute write-acceptance map); v28: honeypot_events (G5b — inbound honeypot interactions, ingested from the event-log JSONL); v29: device_pin_codes (automatic PIN/passkey storage & retrieval — legacy PIN + ssp_passkey candidates per device, ranked by success); v30: le_audio_recon (LE-Audio Tier-A recon snapshots — PACS/ASCS/BASS, append-only); v31: signal_events (SIG-6 — signal/event envelope log incl. property-change signals that have no char_history home; mac nullable for adapter-level, append-only); v32: devices.adv_uuid_hash/gatt_uuid_hash/product_hint (W-ID3 device-role hint + W-ID6 durable rotation-invariant UUID-set fingerprint; additive columns, computed from the UUID set so the rotating opaque adv payload never feeds them); v33: devices.preferred_bearer (W-BR4 opt-in BLEEP-side per-device bearer preference le|bredr, additive column honoured only on auto gatt-enum/connect when set; default behaviour unchanged when NULL)

_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);

CREATE TABLE IF NOT EXISTS devices (
    mac TEXT PRIMARY KEY,
    addr_type TEXT,
    name TEXT,
    appearance INT,
    device_class INT,  -- Renamed from 'class' to avoid Python keyword
    manufacturer_id INT,
    manufacturer_data BLOB,
    rssi_last INT,
    rssi_min INT,
    rssi_max INT,
    first_seen DATETIME,
    last_seen  DATETIME,
    notes TEXT,
    device_type TEXT,  -- 'unknown', 'classic', 'le', or 'dual'
    tx_power INT,             -- Added in schema v10
    modalias TEXT,            -- Added in schema v10
    icon TEXT,                -- Added in schema v10
    service_data JSON,        -- Added in schema v10
    advertising_data JSON,    -- Added in schema v10
    uuids JSON,               -- Added in schema v12: advertised UUID list
    paired BOOLEAN,           -- Added in schema v12: connection state
    trusted BOOLEAN,          -- Added in schema v12: connection state
    bonded BOOLEAN,           -- Added in schema v12: connection state
    sighting_count INT,       -- Added in schema v12: survey metadata
    fingerprint_changed BOOLEAN,  -- Added in schema v12: survey metadata
    lmp_version INT,          -- Added in schema v14: remote LMP version byte
    lmp_subversion INT,       -- Added in schema v14: remote LMP subversion
    bt_manufacturer INT,      -- Added in schema v14: remote controller manufacturer ID
    bt_spec_version TEXT,     -- Added in schema v14: human-readable spec (e.g. "Bluetooth 5.0")
    lmp_features TEXT,        -- Added in schema v14: JSON feature page hex strings
    version_queried_at DATETIME,  -- Added in schema v14: last version query timestamp
    firmware_revision TEXT,    -- Added in schema v15: DIS Firmware Revision String (0x2A26)
    software_revision TEXT,   -- Added in schema v15: DIS Software Revision String (0x2A28)
    model_number TEXT,        -- Added in schema v15: DIS Model Number String (0x2A24)
    dis_manufacturer_name TEXT, -- Added in schema v15: DIS Manufacturer Name (0x2A29)
    pnp_vendor_source INT,    -- Added in schema v15: PnP ID vendor source (1=BT SIG, 2=USB-IF)
    pnp_vendor_id INT,        -- Added in schema v15: PnP ID vendor ID
    pnp_product_id INT,       -- Added in schema v15: PnP ID product ID
    pnp_product_version INT,  -- Added in schema v15: PnP ID product version
    seen_by JSON,             -- Added in schema v19: adapters that observed this device
    enumerated_by TEXT,       -- Added in schema v19: adapter that last GATT-enumerated
    enumerated_at DATETIME,   -- Added in schema v20: when GATT last succeeded
    addr_subtype TEXT,        -- Added in schema v24: public|static-random|rpa|nrpa|unknown
    identity_key TEXT,        -- Added in schema v24: stable identity (collapses RPA rotation)
    discoverable_mode TEXT,   -- Added in schema v25: BR/EDR inquiry response: general|limited|discoverable|unknown
    adv_uuid_hash TEXT,       -- Added in schema v32 (W-ID6): stable hash of the distinctive advertised-UUID set
    gatt_uuid_hash TEXT,      -- Added in schema v32 (W-ID6): stable hash of the distinctive GATT service-UUID set
    product_hint TEXT,        -- Added in schema v32 (W-ID3): device-role hint (e.g. fast_pair_handset); additive to device_type
    preferred_bearer TEXT     -- Added in schema v33 (W-BR4): opt-in BLEEP-side per-device bearer preference (le|bredr); honoured on auto gatt-enum/connect
);

-- Stable device identities that collapse RPA/rotating-address churn (schema v24).
-- One row per physical device; member `devices` rows carry the same identity_key.
CREATE TABLE IF NOT EXISTS identities (
    identity_key TEXT PRIMARY KEY,
    label TEXT,              -- best human label (name / payload sig)
    strategy TEXT,          -- grouping strategy used (name|name_mfr|payload)
    member_count INT,
    addr_subtypes JSON,     -- distinct addr_subtypes among members
    first_seen DATETIME,
    last_seen DATETIME,
    updated_at DATETIME
);

CREATE TABLE IF NOT EXISTS adv_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    ts DATETIME,
    rssi INT,
    data BLOB,
    decoded JSON,
    adapter TEXT,             -- Added in schema v19: collecting adapter (hciN)
    primary_phy TEXT,         -- Added in schema v26: LE Ext Adv Report Primary_PHY ("LE 1M"/"LE Coded"); HCI-only, BT5 controllers
    secondary_phy TEXT,       -- Added in schema v26: LE Ext Adv Report Secondary_PHY ("LE 1M"/"LE 2M"/"LE Coded"; NULL = none)
    periodic_adv_interval_ms REAL  -- Added in schema v26: Periodic_Advertising_Interval in ms; NULL = not periodic / legacy adv
);

CREATE TABLE IF NOT EXISTS services (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    uuid TEXT,
    handle_start INT,
    handle_end INT,
    name TEXT,
    first_seen DATETIME,
    last_seen DATETIME,
    is_primary BOOLEAN DEFAULT 1,  -- Added in schema v10
    includes TEXT,                  -- Added in schema v10 (JSON array of included service UUIDs)
    UNIQUE(mac,uuid)
 );

CREATE UNIQUE INDEX IF NOT EXISTS idx_services_mac_uuid ON services(mac,uuid);

-- Performance indexes for frequently queried fields
CREATE INDEX IF NOT EXISTS idx_devices_device_type ON devices(device_type);
CREATE INDEX IF NOT EXISTS idx_devices_last_seen ON devices(last_seen);
CREATE INDEX IF NOT EXISTS idx_adv_reports_mac ON adv_reports(mac);
CREATE INDEX IF NOT EXISTS idx_adv_reports_ts ON adv_reports(ts);

CREATE TABLE IF NOT EXISTS characteristics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service_id INT REFERENCES services(id) ON DELETE CASCADE,
    uuid TEXT,
    handle INT,
    properties TEXT,
    value BLOB,
    last_read DATETIME,
    permission_map TEXT,
    mtu INT,
    UNIQUE(service_id,uuid)
 );

CREATE TABLE IF NOT EXISTS descriptors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    characteristic_id INT REFERENCES characteristics(id) ON DELETE CASCADE,
    uuid TEXT,
    handle INT,
    flags TEXT,
    value BLOB,
    last_read DATETIME,
    UNIQUE(characteristic_id,uuid)
);

CREATE INDEX IF NOT EXISTS idx_descriptors_char_id ON descriptors(characteristic_id);

CREATE TABLE IF NOT EXISTS media_players (
    path TEXT PRIMARY KEY,
    mac TEXT,
    name TEXT,
    subtype TEXT,
    status TEXT,
    position INT,
    metadata JSON,
    ts DATETIME
);

CREATE TABLE IF NOT EXISTS classic_services (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    uuid TEXT,
    channel INT,
    name TEXT,
    ts DATETIME,
    UNIQUE(mac,uuid,channel)
);

CREATE TABLE IF NOT EXISTS pbap_metadata (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    repo TEXT,
    entries INT,
    hash TEXT,
    ts DATETIME,
    UNIQUE(mac,repo)
);

CREATE TABLE IF NOT EXISTS char_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    service_uuid TEXT,
    char_uuid TEXT,
    ts DATETIME,
    value BLOB,
    source TEXT DEFAULT 'unknown'
);

-- Performance indexes for char_history table (added in schema v5)
CREATE INDEX IF NOT EXISTS idx_char_history_mac_service_char ON char_history(mac, service_uuid, char_uuid);
CREATE INDEX IF NOT EXISTS idx_char_history_ts ON char_history(ts);
CREATE INDEX IF NOT EXISTS idx_char_history_source ON char_history(source);

-- sdp_records table (added in schema v7) - Full SDP record snapshots with all attributes
CREATE TABLE IF NOT EXISTS sdp_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    service_record_handle INT,
    uuid TEXT,
    channel INT,
    name TEXT,
    profile_descriptors JSON,
    service_version INT,
    service_description TEXT,
    protocol_descriptors JSON,
    raw_record TEXT,
    ts DATETIME,
    mas_instance_id INT,          -- Added in schema v12: MAP-specific
    supported_message_types TEXT,  -- Added in schema v12: MAP-specific
    supported_features TEXT,       -- Added in schema v12: MAP-specific
    source TEXT                    -- Added in schema v18: provenance of the record
                                   --   ("dbus"|"browse"|"xml"|"records" or "a+b" when merged)
    -- NOTE (schema v16): no UNIQUE(mac, service_record_handle). sdp_records is
    -- append-only/versioned: each genuine change is a new timestamped snapshot so
    -- change-over-time history is preserved (see upsert_sdp_record). The
    -- (mac, service_record_handle) index below is non-unique for query speed only.
);

CREATE INDEX IF NOT EXISTS idx_sdp_records_mac ON sdp_records(mac);
CREATE INDEX IF NOT EXISTS idx_sdp_records_uuid ON sdp_records(uuid);
CREATE INDEX IF NOT EXISTS idx_sdp_records_ts ON sdp_records(ts);
CREATE INDEX IF NOT EXISTS idx_sdp_records_mac_handle ON sdp_records(mac, service_record_handle);

CREATE TABLE IF NOT EXISTS media_transports (
    path TEXT PRIMARY KEY,
    mac TEXT,
    transport_state TEXT,  -- Renamed from 'state' to avoid Python module name conflict
    volume INT,
    codec INT,
    codec_name TEXT,       -- Added in schema v22: resolved codec (SBC / aptX / aptX HD / LDAC / LHDC)
    ts DATETIME
);

-- HFP/HSP AT-command surface observations (schema v21). Persists the HFP-AG probe
-- fingerprint (BRSF features, CIND layout, CHLD, codecs, identity, error behaviour)
-- so the AT surface is tracked over time and comparable across devices — the same
-- fingerprint menura personas are built from.
CREATE TABLE IF NOT EXISTS hfp_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    ts DATETIME,
    profile TEXT,              -- hfp-ag | hsp-ag
    channel INT,              -- RFCOMM channel of the AG
    reachable BOOLEAN,
    brsf INT,                 -- +BRSF AG feature bitmask
    slc JSON,                 -- full SLC result (brsf/cind/chld/codecs/indicators)
    identity JSON,            -- +CGMI/+CGMM/+CGMR/+CGSN (as disclosed)
    network JSON,             -- +COPS/+CNUM/service state
    findings JSON,            -- probe findings/notes
    raw JSON,                 -- AT transcript (send -> {lines, trailer})
    adapter TEXT
);

-- Audio capture quality records (schema v23). Persists the post-capture quality
-- verdict (codec, format, levels, clipping/dropout/DC) so capture fidelity is
-- tracked per device/codec over time.
CREATE TABLE IF NOT EXISTS audio_captures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    ts DATETIME,
    path TEXT,
    codec TEXT,               -- resolved codec name
    duration_s REAL,
    sample_rate INT,
    channels INT,
    bit_depth TEXT,
    peak_dbfs REAL,
    rms_dbfs REAL,
    verdict TEXT,
    issues JSON,
    adapter TEXT
);

CREATE TABLE IF NOT EXISTS aoi_analysis (
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    analysis_timestamp DATETIME,
    security_concerns JSON,
    unusual_characteristics JSON,
    notable_services JSON,
    recommendations JSON,
    pairing_profile JSON,
    sdp_summary JSON,
    post_pair_delta JSON,
    analysis_details JSON,
    PRIMARY KEY (mac)
);

-- Append-only history of every stored AoI analysis (schema v17). `aoi_analysis`
-- above remains the single latest row per device (so get_aoi_analysis /
-- has_aoi_analysis are unchanged); this table records each analysis over time so
-- re-scans can be compared. See store_aoi_analysis / get_aoi_analysis_history.
CREATE TABLE IF NOT EXISTS aoi_analysis_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    analysis_timestamp DATETIME,
    security_concerns JSON,
    unusual_characteristics JSON,
    notable_services JSON,
    recommendations JSON,
    pairing_profile JSON,
    sdp_summary JSON,
    post_pair_delta JSON,
    analysis_details JSON
);

CREATE INDEX IF NOT EXISTS idx_aoi_analysis_history_mac ON aoi_analysis_history(mac);
CREATE INDEX IF NOT EXISTS idx_aoi_analysis_history_ts ON aoi_analysis_history(analysis_timestamp);

CREATE TABLE IF NOT EXISTS device_type_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    evidence_type TEXT NOT NULL,
    evidence_weight TEXT NOT NULL,
    source TEXT NOT NULL,
    value TEXT,
    metadata TEXT,
    ts DATETIME NOT NULL,
    UNIQUE(mac, evidence_type, source)
);

CREATE INDEX IF NOT EXISTS idx_device_type_evidence_mac ON device_type_evidence(mac);
CREATE INDEX IF NOT EXISTS idx_device_type_evidence_type ON device_type_evidence(evidence_type);
CREATE INDEX IF NOT EXISTS idx_device_type_evidence_ts ON device_type_evidence(ts);

-- pairing_events table (added in schema v12) - Full pairing workflow per attempt
CREATE TABLE IF NOT EXISTS pairing_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    ts DATETIME NOT NULL,
    method TEXT,
    pin TEXT,
    result TEXT,
    capabilities TEXT,
    auth_matrix JSON,
    brute_attempts INT,
    brute_duration REAL,
    pre_pair_state JSON,
    post_pair_state JSON
);

CREATE INDEX IF NOT EXISTS idx_pairing_events_mac ON pairing_events(mac);
CREATE INDEX IF NOT EXISTS idx_pairing_events_ts ON pairing_events(ts);

-- honeypot_events table (schema v28) - inbound honeypot interactions (G5b), ingested
-- from the event-log JSONL. peer_mac is the connecting attacker (not necessarily a
-- BLEEP-enumerated device), so this table is standalone (no devices FK). event_hash
-- makes ingest idempotent across JSONL rotations.
CREATE TABLE IF NOT EXISTS honeypot_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts DATETIME NOT NULL,
    protocol TEXT,
    kind TEXT,
    peer_mac TEXT,
    adapter TEXT,
    detail JSON,
    event_hash TEXT UNIQUE
);

CREATE INDEX IF NOT EXISTS idx_honeypot_events_peer ON honeypot_events(peer_mac);
CREATE INDEX IF NOT EXISTS idx_honeypot_events_ts ON honeypot_events(ts);

-- device_pin_codes table (schema v29) - automatic PIN/passkey storage & retrieval. One row per
-- (device, pin_type, candidate): a legacy device has ONE active PIN but BLEEP may hold several
-- CANDIDATES (brute attempts; a PIN changed between engagements), ranked by net success. pin_enc
-- is the forward-compat hook for optional at-rest encryption ("none" in v1 = cleartext). PINs are
-- secrets: masked in logs/CLI by default; the DB file permission is the trust boundary.
CREATE TABLE IF NOT EXISTS device_pin_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT NOT NULL,
    pin_code TEXT NOT NULL,
    pin_enc TEXT DEFAULT 'none',
    pin_type TEXT DEFAULT 'legacy',
    source TEXT,
    success_count INTEGER DEFAULT 0,
    failure_count INTEGER DEFAULT 0,
    last_used DATETIME,
    ts DATETIME DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(mac, pin_type, pin_code),
    FOREIGN KEY (mac) REFERENCES devices(mac) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_device_pin_codes_mac ON device_pin_codes(mac);
CREATE INDEX IF NOT EXISTS idx_device_pin_codes_last_used ON device_pin_codes(last_used);

-- security_maps table (added in schema v12) - Per-enumeration security analysis
CREATE TABLE IF NOT EXISTS security_maps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    ts DATETIME NOT NULL,
    landmine_map JSON,
    permission_map JSON,
    enumeration_annotations JSON,
    source TEXT,
    write_results JSON,
    service_rollup JSON   -- v34: {service_uuid: {gate_category: [char_uuid]}} (Phase D rollup)
);

CREATE INDEX IF NOT EXISTS idx_security_maps_mac ON security_maps(mac);
CREATE INDEX IF NOT EXISTS idx_security_maps_ts ON security_maps(ts);

-- media_enumerations table (added in schema v12) - Full media-enum snapshots
CREATE TABLE IF NOT EXISTS media_enumerations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    ts DATETIME NOT NULL,
    players JSON,
    transports JSON,
    endpoints JSON,
    browse_tree JSON,
    capabilities JSON
);

CREATE INDEX IF NOT EXISTS idx_media_enumerations_mac ON media_enumerations(mac);
CREATE INDEX IF NOT EXISTS idx_media_enumerations_ts ON media_enumerations(ts);

-- audio_recon table (added in schema v12) - Host-level audio recon (mac is NULL)
CREATE TABLE IF NOT EXISTS audio_recon (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts DATETIME NOT NULL,
    backend TEXT,
    cards JSON,
    pcms JSON,
    recordings JSON,
    sox_analysis JSON,
    contention JSON
);

CREATE INDEX IF NOT EXISTS idx_audio_recon_ts ON audio_recon(ts);

-- le_audio_recon table (schema v30) - LE-Audio Tier-A recon snapshots (PACS codec capabilities +
-- ASCS ASE state + optional BASS Broadcast Receive State). Append-only / versioned like
-- sdp_records: each recon is a new timestamped snapshot so change-over-time is preserved. Promoted
-- scalar columns for querying; `report` (JSON) holds the full structured recon for fidelity.
CREATE TABLE IF NOT EXISTS le_audio_recon (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
    ts DATETIME DEFAULT CURRENT_TIMESTAMP,
    is_le_audio INTEGER,
    has_sink_pac INTEGER,
    has_source_pac INTEGER,
    codecs TEXT,
    ase_states TEXT,
    has_bass INTEGER,
    big_encryption TEXT,
    report JSON,
    source TEXT
);

CREATE INDEX IF NOT EXISTS idx_le_audio_recon_mac ON le_audio_recon(mac);
CREATE INDEX IF NOT EXISTS idx_le_audio_recon_ts ON le_audio_recon(ts);

CREATE TABLE IF NOT EXISTS signal_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT,
    ts DATETIME DEFAULT CURRENT_TIMESTAMP,
    signal_type TEXT,
    path TEXT,
    interface TEXT,
    property_name TEXT,
    service_uuid TEXT,
    char_uuid TEXT,
    value TEXT
);

CREATE INDEX IF NOT EXISTS idx_signal_events_mac ON signal_events(mac);
CREATE INDEX IF NOT EXISTS idx_signal_events_ts ON signal_events(ts);

-- v35 (C2): structured, per-column history of changes to a device's identity/metadata columns.
-- Replaces C1's signal_events ride-along with first-class old/new values + source provenance.
-- Append-only; deliberately FK-less (the change history outlives a device-row prune, like adv_reports/
-- signal_events — forensic signal survives retention). Written atomically from upsert_device on a genuine
-- change to a _TRACKED_IDENTITY_COLS column, and by reset_device_uuids.
CREATE TABLE IF NOT EXISTS device_field_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mac TEXT NOT NULL,
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    ts DATETIME DEFAULT CURRENT_TIMESTAMP,
    source TEXT
);
CREATE INDEX IF NOT EXISTS idx_dfh_mac ON device_field_history(mac);
CREATE INDEX IF NOT EXISTS idx_dfh_mac_field ON device_field_history(mac, field);
CREATE INDEX IF NOT EXISTS idx_dfh_ts ON device_field_history(ts);
"""


# ---------------------------------------------------------------------------
# Initialization and migration ----------------------------------------------
# ---------------------------------------------------------------------------
# Migration pattern: sequential `if current_version == N:` blocks.
# For ALTER TABLE additions, wrap each in individual try/except pass to handle
# the case where a column already exists (SQLite cannot do IF NOT EXISTS on
# ALTER TABLE). This pattern is established and proven across v2→v11.
# Next migration (v12) for Phase 2 should follow the same structure.
# ---------------------------------------------------------------------------

#: Substrings that mark a genuinely corrupt / non-SQLite file (as opposed to a
#: transient lock or permission error). Used by the P3 corruption guard.
_DB_CORRUPTION_MARKERS = (
    "malformed",
    "not a database",
    "disk image",
    "file is encrypted",
    "unsupported file format",
)


def _is_db_corruption_error(exc: Exception) -> bool:
    """True iff *exc* reads like SQLite file corruption (not a lock/permission).

    ``sqlite3.OperationalError`` (e.g. "database is locked") is a **subclass** of
    ``sqlite3.DatabaseError``, so we cannot distinguish corruption from a lock by
    type alone — we match the message against known corruption markers instead.
    """
    return any(m in str(exc).lower() for m in _DB_CORRUPTION_MARKERS)


def _quarantine_corrupt_db(exc: Exception) -> None:
    """Rename a corrupt observation DB aside (P3) so a fresh one can be created.

    The corrupt file is **preserved** (renamed to ``<db>.corrupt-<UTC>``, never
    deleted) so the operator can attempt an offline ``.recover``.

    SQLite sidecars (``-journal``/``-wal``/``-shm``): opening the probe connection
    in :func:`_quarantine_if_corrupt` normally already discards sidecars orphaned
    by a non-DB main file, so by here they are usually gone. As a defensive
    residual-handler (and in case that open behaviour changes or a sidecar
    outlives a malformed-but-headered main), any that still exist are moved
    alongside with the same prefix — so a stale hot-journal/WAL can never attach
    to the fresh DB created at the original path, and anything moved is preserved
    rather than deleted. (BLEEP uses rollback-journal mode, so in practice only
    ``-journal`` could appear; the WAL pair is handled defensively.)
    """
    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    quarantine = Path(f"{_DB_PATH}.corrupt-{stamp}")
    try:
        os.replace(_DB_PATH, quarantine)
    except OSError as move_err:
        print_and_log(
            f"[-] Observation DB appears corrupt ({exc}) and could not be "
            f"quarantined ({move_err}); starting a fresh DB.", LOG__GENERAL)
        return
    moved = []
    for suffix in ("-journal", "-wal", "-shm"):
        side = Path(f"{_DB_PATH}{suffix}")
        try:
            if side.exists():
                os.replace(side, Path(f"{quarantine}{suffix}"))
                moved.append(suffix)
        except OSError:  # best-effort; a leftover sidecar is not fatal
            pass
    extra = f" (+ sidecars {', '.join(moved)})" if moved else ""
    print_and_log(
        f"[-] Observation DB appears corrupt ({exc}); quarantined to "
        f"{quarantine}{extra}; starting a fresh DB.", LOG__GENERAL)


def _quarantine_if_corrupt() -> None:
    """P3 corruption guard: probe the DB file and move it aside if unreadable.

    Opens a throwaway probe connection and forces a header page read. Only a
    genuine corruption error quarantines the file; a transient lock/permission
    error is left for the normal init path (never mistaken for corruption). A
    missing/empty file is a no-op (a fresh DB is created downstream).
    """
    global _DB_PATH
    _DB_PATH = _get_db_path()
    try:
        if not _DB_PATH.exists() or _DB_PATH.stat().st_size == 0:
            return
    except OSError:
        return
    probe = None
    try:
        probe = sqlite3.connect(_DB_PATH)
        probe.execute("PRAGMA schema_version").fetchone()
    except sqlite3.DatabaseError as exc:
        if _is_db_corruption_error(exc):
            if probe is not None:
                try:
                    probe.close()
                except Exception:  # noqa: BLE001
                    pass
                probe = None
            _quarantine_corrupt_db(exc)
    finally:
        if probe is not None:
            try:
                probe.close()
            except Exception:  # noqa: BLE001
                pass


def _init_db():
    """Initialize the database using latest schema, with a corruption guard (P3).

    If the on-disk file is corrupt/unreadable (e.g. "database disk image is
    malformed" / "file is not a database" after a power loss mid-write), it is
    quarantined to a timestamped sidecar and a fresh DB is created so a recon
    session proceeds instead of hard-crashing at startup.
    """
    global _DB_CONN
    if _DB_CONN is not None:
        return
    _quarantine_if_corrupt()
    _init_db_once()


def _init_db_once():
    """Open the connection, apply the schema + migrations, and stamp the version."""
    global _DB_CONN, _DB_PATH
    _DB_PATH = _get_db_path()
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    
    with conn:
        conn.executescript(_SCHEMA_SQL)

        ver_row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        stored_version = ver_row["version"] if ver_row else 0
        current_version = stored_version
        
        # Migration from v2 to v3 - Add device_type column
        if current_version == 2:
            try:
                try:
                    conn.execute("ALTER TABLE devices ADD COLUMN device_type TEXT DEFAULT 'unknown'")
                except Exception:
                    pass  # P2b: idempotent on resume — column may already exist
                conn.execute("""
                    UPDATE devices SET device_type = 
                    CASE
                        WHEN device_class IS NOT NULL AND addr_type IS NULL THEN 'classic'
                        WHEN addr_type IS NOT NULL AND device_class IS NULL THEN 'le'
                        WHEN device_class IS NOT NULL AND addr_type IS NOT NULL THEN 'dual'
                        ELSE 'unknown'
                    END
                """)
                current_version = 3
            except Exception as e:
                print_and_log(f"Migration v2 to v3 failed: {e}", LOG__GENERAL)
                
        # Migration from v3 to v4 - Add aoi_analysis table
        if current_version == 3:
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS aoi_analysis (
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        analysis_timestamp DATETIME,
                        security_concerns JSON,
                        unusual_characteristics JSON,
                        notable_services JSON,
                        recommendations JSON,
                        PRIMARY KEY (mac)
                    )
                """)
                current_version = 4
            except Exception as e:
                print_and_log(f"Migration v3 to v4 failed: {e}", LOG__GENERAL)
                
        # Migration from v4 to v5 - Add performance indexes
        if current_version == 4:
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_device_type ON devices(device_type)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_devices_last_seen ON devices(last_seen)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_adv_reports_mac ON adv_reports(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_adv_reports_ts ON adv_reports(ts)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_char_history_mac_service_char ON char_history(mac, service_uuid, char_uuid)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_char_history_ts ON char_history(ts)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_char_history_source ON char_history(source)")
                
                print_and_log("[+] Database indexes created for improved performance", LOG__DATABASE)
                current_version = 5
            except Exception as e:
                print_and_log(f"Migration v4 to v5 failed: {e}", LOG__GENERAL)
        
        # Migration from v5 to v6 - Add device_type_evidence table
        if current_version == 5:
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS device_type_evidence (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        evidence_type TEXT NOT NULL,
                        evidence_weight TEXT NOT NULL,
                        source TEXT NOT NULL,
                        value TEXT,
                        metadata TEXT,
                        ts DATETIME NOT NULL,
                        UNIQUE(mac, evidence_type, source)
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_device_type_evidence_mac ON device_type_evidence(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_device_type_evidence_type ON device_type_evidence(evidence_type)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_device_type_evidence_ts ON device_type_evidence(ts)")
                
                print_and_log("[+] Database schema v6: device_type_evidence table created for classification audit trail", LOG__DATABASE)
                current_version = 6
            except Exception as e:
                print_and_log(f"Migration v5 to v6 failed: {e}", LOG__GENERAL)

        # Migration from v6 to v7 - Add sdp_records table
        if current_version == 6:
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS sdp_records (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        service_record_handle INT,
                        uuid TEXT,
                        channel INT,
                        name TEXT,
                        profile_descriptors JSON,
                        service_version INT,
                        service_description TEXT,
                        protocol_descriptors JSON,
                        raw_record TEXT,
                        ts DATETIME,
                        UNIQUE(mac, service_record_handle)
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sdp_records_mac ON sdp_records(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sdp_records_uuid ON sdp_records(uuid)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sdp_records_ts ON sdp_records(ts)")
                
                print_and_log("[+] Database schema v7: sdp_records table created for full SDP record snapshots", LOG__DATABASE)
                current_version = 7
            except Exception as e:
                print_and_log(f"Migration v6 to v7 failed: {e}", LOG__GENERAL)

        # Migration from v7 to v8 — Normalize all MAC addresses to uppercase
        if current_version == 7:
            try:
                _mac_tables = [
                    ("devices", "mac"),
                    ("adv_reports", "mac"),
                    ("services", "mac"),
                    ("classic_services", "mac"),
                    ("pbap_metadata", "mac"),
                    ("char_history", "mac"),
                    ("sdp_records", "mac"),
                    ("media_players", "mac"),
                    ("media_transports", "mac"),
                    ("aoi_analysis", "mac"),
                    ("device_type_evidence", "mac"),
                ]
                for tbl, col in _mac_tables:
                    conn.execute(f"UPDATE {tbl} SET {col} = UPPER({col}) WHERE {col} IS NOT NULL AND {col} != UPPER({col})")
                print_and_log("[+] Database schema v8: MAC addresses normalised to uppercase", LOG__DATABASE)
                current_version = 8
            except Exception as e:
                print_and_log(f"Migration v7 to v8 failed: {e}", LOG__GENERAL)

        # Migration from v8 to v9 — Normalize all UUIDs to uppercase
        if current_version == 8:
            try:
                _uuid_tables = [
                    ("services", "uuid"),
                    ("characteristics", "uuid"),
                    ("classic_services", "uuid"),
                    ("sdp_records", "uuid"),
                    ("char_history", "service_uuid"),
                    ("char_history", "char_uuid"),
                ]
                for tbl, col in _uuid_tables:
                    conn.execute(
                        f"UPDATE {tbl} SET {col} = UPPER({col}) "
                        f"WHERE {col} IS NOT NULL AND {col} != UPPER({col})"
                    )
                print_and_log("[+] Database schema v9: UUIDs normalised to uppercase", LOG__DATABASE)
                current_version = 9
            except Exception as e:
                print_and_log(f"Migration v8 to v9 failed: {e}", LOG__GENERAL)

        # Migration from v9 to v10 — descriptors, device enrichment, service metadata
        if current_version == 9:
            try:
                for col_def in [
                    "tx_power INT",
                    "modalias TEXT",
                    "icon TEXT",
                    "service_data JSON",
                    "advertising_data JSON",
                ]:
                    try:
                        conn.execute(f"ALTER TABLE devices ADD COLUMN {col_def}")
                    except Exception:
                        pass

                for col_def in [
                    "is_primary BOOLEAN DEFAULT 1",
                    "includes TEXT",
                ]:
                    try:
                        conn.execute(f"ALTER TABLE services ADD COLUMN {col_def}")
                    except Exception:
                        pass

                try:
                    conn.execute("ALTER TABLE characteristics ADD COLUMN mtu INT")
                except Exception:
                    pass

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS descriptors (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        characteristic_id INT REFERENCES characteristics(id) ON DELETE CASCADE,
                        uuid TEXT,
                        handle INT,
                        flags TEXT,
                        value BLOB,
                        last_read DATETIME,
                        UNIQUE(characteristic_id,uuid)
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_descriptors_char_id ON descriptors(characteristic_id)")

                print_and_log("[+] Database schema v10: descriptors table, device/service/char enrichment columns", LOG__DATABASE)
                current_version = 10
            except Exception as e:
                print_and_log(f"Migration v9 to v10 failed: {e}", LOG__GENERAL)

        # Migration from v10 to v11 — AoI augmentation columns
        if current_version == 10:
            try:
                for col_def in [
                    "pairing_profile JSON",
                    "sdp_summary JSON",
                    "post_pair_delta JSON",
                ]:
                    try:
                        conn.execute(f"ALTER TABLE aoi_analysis ADD COLUMN {col_def}")
                    except Exception:
                        pass
                print_and_log("[+] Database schema v11: AoI pairing_profile, sdp_summary, post_pair_delta columns", LOG__DATABASE)
                current_version = 11
            except Exception as e:
                print_and_log(f"Migration v10 to v11 failed: {e}", LOG__GENERAL)

        # Migration from v11 to v12 — Phase 2 persistence gap closure
        if current_version == 11:
            try:
                # New columns on devices table
                for col_def in [
                    "uuids JSON",
                    "paired BOOLEAN",
                    "trusted BOOLEAN",
                    "bonded BOOLEAN",
                    "sighting_count INT",
                    "fingerprint_changed BOOLEAN",
                ]:
                    try:
                        conn.execute(f"ALTER TABLE devices ADD COLUMN {col_def}")
                    except Exception:
                        pass

                # New columns on sdp_records table
                for col_def in [
                    "mas_instance_id INT",
                    "supported_message_types TEXT",
                    "supported_features TEXT",
                ]:
                    try:
                        conn.execute(f"ALTER TABLE sdp_records ADD COLUMN {col_def}")
                    except Exception:
                        pass

                # New tables
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS pairing_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        ts DATETIME NOT NULL,
                        method TEXT,
                        pin TEXT,
                        result TEXT,
                        capabilities TEXT,
                        auth_matrix JSON,
                        brute_attempts INT,
                        brute_duration REAL,
                        pre_pair_state JSON,
                        post_pair_state JSON
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_pairing_events_mac ON pairing_events(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_pairing_events_ts ON pairing_events(ts)")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS security_maps (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        ts DATETIME NOT NULL,
                        landmine_map JSON,
                        permission_map JSON,
                        enumeration_annotations JSON,
                        source TEXT,
                        write_results JSON,
                        service_rollup JSON
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_security_maps_mac ON security_maps(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_security_maps_ts ON security_maps(ts)")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS media_enumerations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        ts DATETIME NOT NULL,
                        players JSON,
                        transports JSON,
                        endpoints JSON,
                        browse_tree JSON,
                        capabilities JSON
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_media_enumerations_mac ON media_enumerations(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_media_enumerations_ts ON media_enumerations(ts)")

                conn.execute("""
                    CREATE TABLE IF NOT EXISTS audio_recon (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts DATETIME NOT NULL,
                        backend TEXT,
                        cards JSON,
                        pcms JSON,
                        recordings JSON,
                        sox_analysis JSON,
                        contention JSON
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_audio_recon_ts ON audio_recon(ts)")

                print_and_log("[+] Database schema v12: pairing_events, security_maps, media_enumerations, audio_recon tables; device/sdp columns", LOG__DATABASE)
                current_version = 12
            except Exception as e:
                print_and_log(f"Migration v11 to v12 failed: {e}", LOG__GENERAL)

        # Migration from v12 to v13 — analysis_details column on aoi_analysis
        if current_version == 12:
            try:
                try:
                    conn.execute("ALTER TABLE aoi_analysis ADD COLUMN analysis_details JSON")
                except Exception:
                    pass
                print_and_log("[+] Database schema v13: aoi_analysis.analysis_details column", LOG__DATABASE)
                current_version = 13
            except Exception as e:
                print_and_log(f"Migration v12 to v13 failed: {e}", LOG__GENERAL)

        # Migration from v13 to v14 — remote BT version columns on devices
        if current_version == 13:
            try:
                for col_def in [
                    "lmp_version INT",
                    "lmp_subversion INT",
                    "bt_manufacturer INT",
                    "bt_spec_version TEXT",
                    "lmp_features TEXT",
                    "version_queried_at DATETIME",
                ]:
                    try:
                        conn.execute(f"ALTER TABLE devices ADD COLUMN {col_def}")
                    except Exception:
                        pass
                print_and_log("[+] Database schema v14: remote BT version columns on devices", LOG__DATABASE)
                current_version = 14
            except Exception as e:
                print_and_log(f"Migration v13 to v14 failed: {e}", LOG__GENERAL)

        # Migration from v14 to v15 — DIS version columns on devices
        if current_version == 14:
            try:
                for col_def in [
                    "firmware_revision TEXT",
                    "software_revision TEXT",
                    "model_number TEXT",
                    "dis_manufacturer_name TEXT",
                    "pnp_vendor_source INT",
                    "pnp_vendor_id INT",
                    "pnp_product_id INT",
                    "pnp_product_version INT",
                ]:
                    try:
                        conn.execute(f"ALTER TABLE devices ADD COLUMN {col_def}")
                    except Exception:
                        pass
                print_and_log("[+] Database schema v15: DIS version columns on devices", LOG__DATABASE)
                current_version = 15
            except Exception as e:
                print_and_log(f"Migration v14 to v15 failed: {e}", LOG__GENERAL)

        # Migration from v15 to v16 — sdp_records becomes append-only/versioned.
        # SQLite cannot drop a table constraint in place, so rebuild the table
        # without UNIQUE(mac, service_record_handle), preserving every existing row.
        # A non-unique (mac, service_record_handle) index replaces the old constraint
        # for query performance. See upsert_sdp_record for the append-only write path.
        if current_version == 15:
            try:
                _sdp_cols = (
                    "id, mac, service_record_handle, uuid, channel, name, "
                    "profile_descriptors, service_version, service_description, "
                    "protocol_descriptors, raw_record, ts, mas_instance_id, "
                    "supported_message_types, supported_features"
                )
                conn.execute("ALTER TABLE sdp_records RENAME TO sdp_records_v15")
                conn.execute("""
                    CREATE TABLE sdp_records (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        service_record_handle INT,
                        uuid TEXT,
                        channel INT,
                        name TEXT,
                        profile_descriptors JSON,
                        service_version INT,
                        service_description TEXT,
                        protocol_descriptors JSON,
                        raw_record TEXT,
                        ts DATETIME,
                        mas_instance_id INT,
                        supported_message_types TEXT,
                        supported_features TEXT
                    )
                """)
                conn.execute(
                    f"INSERT INTO sdp_records ({_sdp_cols}) "
                    f"SELECT {_sdp_cols} FROM sdp_records_v15"
                )
                conn.execute("DROP TABLE sdp_records_v15")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sdp_records_mac ON sdp_records(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sdp_records_uuid ON sdp_records(uuid)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sdp_records_ts ON sdp_records(ts)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sdp_records_mac_handle ON sdp_records(mac, service_record_handle)")
                print_and_log("[+] Database schema v16: sdp_records rebuilt append-only (UNIQUE(mac,handle) dropped)", LOG__DATABASE)
                current_version = 16
            except Exception as e:
                print_and_log(f"Migration v15 to v16 failed: {e}", LOG__GENERAL)

        # Migration from v16 to v17 — add append-only AoI analysis history.
        # aoi_analysis stays latest-only; a new aoi_analysis_history table records
        # every analysis over time. The table itself is created by _SCHEMA_SQL
        # above (IF NOT EXISTS); here we backfill the existing latest row so it
        # becomes the first history entry (no data lost). Runs once (version-gated).
        if current_version == 16:
            try:
                conn.execute(
                    """
                    INSERT INTO aoi_analysis_history(
                        mac, analysis_timestamp, security_concerns,
                        unusual_characteristics, notable_services, recommendations,
                        pairing_profile, sdp_summary, post_pair_delta, analysis_details)
                    SELECT mac, analysis_timestamp, security_concerns,
                           unusual_characteristics, notable_services, recommendations,
                           pairing_profile, sdp_summary, post_pair_delta, analysis_details
                    FROM aoi_analysis
                    """
                )
                print_and_log("[+] Database schema v17: aoi_analysis_history added (existing analyses backfilled)", LOG__DATABASE)
                current_version = 17
            except Exception as e:
                print_and_log(f"Migration v16 to v17 failed: {e}", LOG__GENERAL)

        # Migration from v17 to v18 — add sdp_records.source provenance column.
        # Additive/backward-compatible: existing rows get NULL source (unknown
        # provenance, exactly as before). New writes record which discovery source
        # (D-Bus / browse / xml / records, or a merged "a+b") produced the record.
        if current_version == 17:
            try:
                try:
                    conn.execute("ALTER TABLE sdp_records ADD COLUMN source TEXT")
                except Exception:
                    pass  # column may already exist on freshly-created v18 schema
                print_and_log("[+] Database schema v18: sdp_records.source provenance column", LOG__DATABASE)
                current_version = 18
            except Exception as e:
                print_and_log(f"Migration v17 to v18 failed: {e}", LOG__GENERAL)

        # Migration from v18 to v19 — multi-antenna provenance.
        # Additive: devices.seen_by (JSON list of hciN, union-merged on upsert),
        # devices.enumerated_by (last radio that GATT-enumerated), adv_reports.adapter
        # (collecting antenna; included in consecutive-identical dedup key).
        if current_version == 18:
            try:
                for stmt in (
                    "ALTER TABLE devices ADD COLUMN seen_by JSON",
                    "ALTER TABLE devices ADD COLUMN enumerated_by TEXT",
                    "ALTER TABLE adv_reports ADD COLUMN adapter TEXT",
                ):
                    try:
                        conn.execute(stmt)
                    except Exception:
                        pass  # column may already exist on freshly-created v19 schema
                print_and_log("[+] Database schema v19: devices.seen_by/enumerated_by, adv_reports.adapter", LOG__DATABASE)
                current_version = 19
            except Exception as e:
                print_and_log(f"Migration v18 to v19 failed: {e}", LOG__GENERAL)

        # Migration from v19 to v20 — last-successful GATT timestamp so survey
        # will not immediately re-enumerate a device the collectors keep seeing.
        if current_version == 19:
            try:
                try:
                    conn.execute(
                        "ALTER TABLE devices ADD COLUMN enumerated_at DATETIME"
                    )
                except Exception:
                    pass
                print_and_log("[+] Database schema v20: devices.enumerated_at", LOG__DATABASE)
                current_version = 20
            except Exception as e:
                print_and_log(f"Migration v19 to v20 failed: {e}", LOG__GENERAL)

        if current_version == 20:
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS hfp_observations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        ts DATETIME,
                        profile TEXT,
                        channel INT,
                        reachable BOOLEAN,
                        brsf INT,
                        slc JSON,
                        identity JSON,
                        network JSON,
                        findings JSON,
                        raw JSON,
                        adapter TEXT
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_hfp_observations_mac "
                    "ON hfp_observations(mac)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_hfp_observations_ts "
                    "ON hfp_observations(ts)"
                )
                print_and_log("[+] Database schema v21: hfp_observations", LOG__DATABASE)
                current_version = 21
            except Exception as e:
                print_and_log(f"Migration v20 to v21 failed: {e}", LOG__GENERAL)

        if current_version == 21:
            try:
                try:
                    conn.execute(
                        "ALTER TABLE media_transports ADD COLUMN codec_name TEXT"
                    )
                except Exception:
                    pass
                print_and_log("[+] Database schema v22: media_transports.codec_name", LOG__DATABASE)
                current_version = 22
            except Exception as e:
                print_and_log(f"Migration v21 to v22 failed: {e}", LOG__GENERAL)

        if current_version == 22:
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS audio_captures (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        ts DATETIME,
                        path TEXT,
                        codec TEXT,
                        duration_s REAL,
                        sample_rate INT,
                        channels INT,
                        bit_depth TEXT,
                        peak_dbfs REAL,
                        rms_dbfs REAL,
                        verdict TEXT,
                        issues JSON,
                        adapter TEXT
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_audio_captures_mac "
                    "ON audio_captures(mac)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_audio_captures_ts "
                    "ON audio_captures(ts)"
                )
                print_and_log("[+] Database schema v23: audio_captures", LOG__DATABASE)
                current_version = 23
            except Exception as e:
                print_and_log(f"Migration v22 to v23 failed: {e}", LOG__GENERAL)

        if current_version == 23:
            try:
                for col_def in ("addr_subtype TEXT", "identity_key TEXT"):
                    try:
                        conn.execute(f"ALTER TABLE devices ADD COLUMN {col_def}")
                    except Exception:
                        pass
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS identities (
                        identity_key TEXT PRIMARY KEY,
                        label TEXT,
                        strategy TEXT,
                        member_count INT,
                        addr_subtypes JSON,
                        first_seen DATETIME,
                        last_seen DATETIME,
                        updated_at DATETIME
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_devices_addr_subtype "
                    "ON devices(addr_subtype)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_devices_identity_key "
                    "ON devices(identity_key)"
                )
                print_and_log("[+] Database schema v24: addr_subtype/identity_key + identities", LOG__DATABASE)
                current_version = 24
            except Exception as e:
                print_and_log(f"Migration v23 to v24 failed: {e}", LOG__GENERAL)

        if current_version == 24:
            try:
                try:
                    conn.execute(
                        "ALTER TABLE devices ADD COLUMN discoverable_mode TEXT")
                except Exception:
                    pass
                print_and_log("[+] Database schema v25: devices.discoverable_mode", LOG__DATABASE)
                current_version = 25
            except Exception as e:
                print_and_log(f"Migration v24 to v25 failed: {e}", LOG__GENERAL)

        if current_version == 25:
            try:
                for _col, _type in (
                    ("primary_phy", "TEXT"),
                    ("secondary_phy", "TEXT"),
                    ("periodic_adv_interval_ms", "REAL"),
                ):
                    try:
                        conn.execute(
                            f"ALTER TABLE adv_reports ADD COLUMN {_col} {_type}")
                    except Exception:
                        pass
                print_and_log("[+] Database schema v26: adv_reports PHY/periodic-interval", LOG__DATABASE)
                current_version = 26
            except Exception as e:
                print_and_log(f"Migration v25 to v26 failed: {e}", LOG__GENERAL)

        if current_version == 26:
            try:
                try:
                    conn.execute(
                        "ALTER TABLE security_maps ADD COLUMN write_results JSON")
                except Exception:
                    pass
                print_and_log("[+] Database schema v27: security_maps.write_results", LOG__DATABASE)
                current_version = 27
            except Exception as e:
                print_and_log(f"Migration v26 to v27 failed: {e}", LOG__GENERAL)

        if current_version == 27:
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS honeypot_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts DATETIME NOT NULL,
                        protocol TEXT,
                        kind TEXT,
                        peer_mac TEXT,
                        adapter TEXT,
                        detail JSON,
                        event_hash TEXT UNIQUE
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_honeypot_events_peer "
                             "ON honeypot_events(peer_mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_honeypot_events_ts "
                             "ON honeypot_events(ts)")
                print_and_log("[+] Database schema v28: honeypot_events", LOG__DATABASE)
                current_version = 28
            except Exception as e:
                print_and_log(f"Migration v27 to v28 failed: {e}", LOG__GENERAL)

        if current_version == 28:
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS device_pin_codes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT NOT NULL,
                        pin_code TEXT NOT NULL,
                        pin_enc TEXT DEFAULT 'none',
                        pin_type TEXT DEFAULT 'legacy',
                        source TEXT,
                        success_count INTEGER DEFAULT 0,
                        failure_count INTEGER DEFAULT 0,
                        last_used DATETIME,
                        ts DATETIME DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(mac, pin_type, pin_code),
                        FOREIGN KEY (mac) REFERENCES devices(mac) ON DELETE CASCADE
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_device_pin_codes_mac "
                             "ON device_pin_codes(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_device_pin_codes_last_used "
                             "ON device_pin_codes(last_used)")
                print_and_log("[+] Database schema v29: device_pin_codes", LOG__DATABASE)
                current_version = 29
            except Exception as e:
                print_and_log(f"Migration v28 to v29 failed: {e}", LOG__GENERAL)

        if current_version == 29:
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS le_audio_recon (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT REFERENCES devices(mac) ON DELETE CASCADE,
                        ts DATETIME DEFAULT CURRENT_TIMESTAMP,
                        is_le_audio INTEGER,
                        has_sink_pac INTEGER,
                        has_source_pac INTEGER,
                        codecs TEXT,
                        ase_states TEXT,
                        has_bass INTEGER,
                        big_encryption TEXT,
                        report JSON,
                        source TEXT
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_le_audio_recon_mac "
                             "ON le_audio_recon(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_le_audio_recon_ts "
                             "ON le_audio_recon(ts)")
                print_and_log("[+] Database schema v30: le_audio_recon", LOG__DATABASE)
                current_version = 30
            except Exception as e:
                print_and_log(f"Migration v29 to v30 failed: {e}", LOG__GENERAL)

        if current_version == 30:
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS signal_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT,
                        ts DATETIME DEFAULT CURRENT_TIMESTAMP,
                        signal_type TEXT,
                        path TEXT,
                        interface TEXT,
                        property_name TEXT,
                        service_uuid TEXT,
                        char_uuid TEXT,
                        value TEXT
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_signal_events_mac "
                             "ON signal_events(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_signal_events_ts "
                             "ON signal_events(ts)")
                print_and_log("[+] Database schema v31: signal_events", LOG__DATABASE)
                current_version = 31
            except Exception as e:
                print_and_log(f"Migration v30 to v31 failed: {e}", LOG__GENERAL)

        if current_version == 31:
            try:
                for _col in ("adv_uuid_hash", "gatt_uuid_hash", "product_hint"):
                    try:
                        conn.execute(
                            f"ALTER TABLE devices ADD COLUMN {_col} TEXT")
                    except Exception:
                        pass
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_devices_gatt_uuid_hash "
                    "ON devices(gatt_uuid_hash)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_devices_adv_uuid_hash "
                    "ON devices(adv_uuid_hash)")
                print_and_log("[+] Database schema v32: devices.{adv_uuid_hash,gatt_uuid_hash,product_hint} (W-ID3/W-ID6)", LOG__DATABASE)
                current_version = 32
            except Exception as e:
                print_and_log(f"Migration v31 to v32 failed: {e}", LOG__GENERAL)

        if current_version == 32:
            try:
                try:
                    conn.execute("ALTER TABLE devices ADD COLUMN preferred_bearer TEXT")
                except Exception:
                    pass  # idempotent on resume — column may already exist
                print_and_log("[+] Database schema v33: devices.preferred_bearer (W-BR4)", LOG__DATABASE)
                current_version = 33
            except Exception as e:
                print_and_log(f"Migration v32 to v33 failed: {e}", LOG__GENERAL)

        if current_version == 33:
            try:
                try:
                    conn.execute("ALTER TABLE security_maps ADD COLUMN service_rollup JSON")
                except Exception:
                    pass  # idempotent on resume — column may already exist
                print_and_log("[+] Database schema v34: security_maps.service_rollup "
                              "(Phase D service-level gate rollup)", LOG__DATABASE)
                current_version = 34
            except Exception as e:
                print_and_log(f"Migration v33 to v34 failed: {e}", LOG__GENERAL)

        if current_version == 34:
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS device_field_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        mac TEXT NOT NULL,
                        field TEXT NOT NULL,
                        old_value TEXT,
                        new_value TEXT,
                        ts DATETIME DEFAULT CURRENT_TIMESTAMP,
                        source TEXT
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_dfh_mac ON device_field_history(mac)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_dfh_mac_field ON device_field_history(mac, field)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_dfh_ts ON device_field_history(ts)")
                # C2 backfill: fold the existing C1 device_field_change rows (which rode signal_events)
                # into the new table so no history is lost. Idempotent — only when the new table is empty,
                # so a halted/resumed migration never duplicates. The C1 value was "old → new"; split
                # on the arrow (reliable for the simple identity values C1 wrote); source unknown → NULL.
                have = conn.execute("SELECT COUNT(*) FROM device_field_history").fetchone()[0]
                if not have:
                    for _r in conn.execute(
                        "SELECT mac, property_name, value, ts FROM signal_events "
                        "WHERE signal_type='device_field_change'"
                    ).fetchall():
                        _old, _sep, _new = (str(_r["value"] or "")).partition(" → ")
                        conn.execute(
                            "INSERT INTO device_field_history(mac, field, old_value, new_value, ts, source) "
                            "VALUES (?,?,?,?,?,?)",
                            (_r["mac"], _r["property_name"],
                             _old if _sep else None, _new if _sep else (_r["value"]),
                             _r["ts"], "backfill"),
                        )
                print_and_log("[+] Database schema v35: device_field_history "
                              "(C2 — structured per-column identity-change history + source)", LOG__DATABASE)
                current_version = 35
            except Exception as e:
                print_and_log(f"Migration v34 to v35 failed: {e}", LOG__GENERAL)

        # Idempotent fixup: normalize devices.uuids JSON column to uppercase
        # (7B-5c) — safe to run on every init; only touches rows with lowercase
        try:
            conn.execute(
                "UPDATE devices SET uuids = UPPER(uuids) "
                "WHERE uuids IS NOT NULL AND uuids != UPPER(uuids)"
            )
        except Exception:
            pass

        # P2a: idempotent orphan sweep — a table-rebuild migration that fails
        # after RENAME but before DROP (the only such rebuild is v15->v16, which
        # renames sdp_records -> sdp_records_v15) would leave the temp table
        # behind. Dropping it IF EXISTS self-heals a prior half-done rebuild and
        # is a no-op on every healthy DB. (The live sdp_records is never touched.)
        for _orphan in ("sdp_records_v15",):
            try:
                conn.execute(f"DROP TABLE IF EXISTS {_orphan}")
            except Exception:  # noqa: BLE001 — best-effort cleanup, never fatal
                pass

        # Persist schema version — P2b: stamp what the chain ACTUALLY reached, not
        # the target. A chain that halts early (a block raised at the outer level)
        # leaves current_version at the last good version; stamping that lets the
        # next init resume the remaining (idempotent) steps instead of freezing the
        # DB at the target and never retrying — the silent schema-drift the old
        # `_SCHEMA_VERSION` stamp caused. A fresh DB has no schema_version row and
        # received the full current schema from _SCHEMA_SQL above, so it is stamped
        # at _SCHEMA_VERSION; an existing DB is stamped at current_version, which
        # equals _SCHEMA_VERSION only once every block has succeeded.
        if not ver_row:
            conn.execute("INSERT INTO schema_version(version) VALUES (?)", (_SCHEMA_VERSION,))
        elif stored_version != current_version:
            conn.execute("UPDATE schema_version SET version = ?", (current_version,))
    
    _DB_CONN = conn


@contextmanager
def _db_cursor():
    """Context manager yielding a DB cursor with automatic commit.

    Serialized by ``_DB_LOCK``: the observation DB uses a single shared
    ``sqlite3`` connection opened with ``check_same_thread=False``, which is not
    safe for concurrent use across threads.  Holding the lock for the whole
    cursor→commit window lets multiple collector threads (one per adapter, D2)
    persist sightings without interleaving cursors/commits on that connection.
    """
    with _DB_LOCK:
        try:
            if _DB_CONN is None:
                _init_db()
            cursor = _DB_CONN.cursor()  # type: ignore[union-attr]
            yield cursor
            _DB_CONN.commit()  # type: ignore[union-attr]
        except Exception as e:
            if _DB_CONN is not None:
                _DB_CONN.rollback()
            print_and_log(f"DB Error: {e}", LOG__DEBUG)
            raise


# ---------------------------------------------------------------------------
# Shared helper functions ---------------------------------------------------
# ---------------------------------------------------------------------------

_MAC_FMT_RE = re.compile(r'^[0-9A-Fa-f]{2}([:\-])[0-9A-Fa-f]{2}(?:\1[0-9A-Fa-f]{2}){4}$')
_DBUS_PATH_MAC_RE = re.compile(
    r'dev_([0-9A-Fa-f]{2}_[0-9A-Fa-f]{2}_[0-9A-Fa-f]{2}'
    r'_[0-9A-Fa-f]{2}_[0-9A-Fa-f]{2}_[0-9A-Fa-f]{2})$',
    re.IGNORECASE,
)


def _normalize_mac(mac: str) -> Optional[str]:
    """Normalize MAC address to uppercase colon-separated format.

    Returns ``None`` for empty, incomplete, or unparseable input.
    """
    if not mac or not isinstance(mac, str):
        return None
    mac = mac.strip()
    if not mac:
        return None
    if _MAC_FMT_RE.match(mac):
        return mac.replace('-', ':').upper()
    m = _DBUS_PATH_MAC_RE.search(mac)
    if m:
        return m.group(1).replace('_', ':').upper()
    return None


def _normalize_uuid(uuid_str: str) -> str:
    """Normalize a UUID string to uppercase for consistent DB storage."""
    return uuid_str.strip().upper() if uuid_str else uuid_str


def _ensure_device_exists(cur, mac: str) -> Optional[str]:
    """Defensively create a stub device row if none exists.

    Returns the normalized MAC, or ``None`` if the MAC is invalid.
    """
    mac = _normalize_mac(mac)
    if mac is None:
        return None
    # A-11: never auto-create a stub row for an ignored MAC (keeps child inserts
    # for ignored devices from re-materialising a device row via the FK path).
    from bleep.core import filters as _filters
    if _filters.is_ignored(mac):
        return None
    now = utc_now_iso()
    cur.execute(
        "INSERT OR IGNORE INTO devices(mac, first_seen, last_seen) VALUES (?, ?, ?)",
        (mac, now, now),
    )
    return mac


def _ensure_service_exists(cur, mac: str, service_uuid: str) -> Optional[int]:
    """Defensively create a stub service row if none exists.

    Returns the service_id, or ``None`` when the MAC is invalid.
    """
    mac = _normalize_mac(mac)
    if mac is None:
        return None
    service_uuid = _normalize_uuid(service_uuid)
    now = utc_now_iso()
    cur.execute(
        "INSERT OR IGNORE INTO services(mac, uuid, first_seen, last_seen) VALUES (?, ?, ?, ?)",
        (mac, service_uuid, now, now),
    )
    row = cur.execute(
        "SELECT id FROM services WHERE mac=? AND uuid=?",
        (mac, service_uuid),
    ).fetchone()
    return row["id"]


def json_dumps(obj: Any) -> str:
    """Compact JSON serialization with fallback to empty object."""
    try:
        return _json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    except Exception:
        return "{}"
