"""
Core constants for BLEEP.

This module provides centralized constants for Bluetooth operations, organized by category.
All constants are imported directly from the original monolith for compatibility.
"""

from __future__ import annotations
from typing import Optional

# D-Bus Core Constants
DBUS_PROPERTIES = "org.freedesktop.DBus.Properties"
DBUS_OM_IFACE = "org.freedesktop.DBus.ObjectManager"
INTROSPECT_INTERFACE = "org.freedesktop.DBus.Introspectable"

# BlueZ Core Constants
ADAPTER_NAME = "hci0"
BLUEZ_SERVICE_NAME = "org.bluez"
BLUEZ_NAMESPACE = "/org/bluez/"

# BlueZ Interface Constants
ADAPTER_INTERFACE = BLUEZ_SERVICE_NAME + ".Adapter1"
DEVICE_INTERFACE = BLUEZ_SERVICE_NAME + ".Device1"

# GATT Interface Constants
GATT_MANAGER_INTERFACE = BLUEZ_SERVICE_NAME + ".GattManager1"
GATT_SERVICE_INTERFACE = BLUEZ_SERVICE_NAME + ".GattService1"
GATT_CHARACTERISTIC_INTERFACE = BLUEZ_SERVICE_NAME + ".GattCharacteristic1"
GATT_DESCRIPTOR_INTERFACE = BLUEZ_SERVICE_NAME + ".GattDescriptor1"
GATT_PROFILE_INTERFACE = BLUEZ_SERVICE_NAME + ".GattProfile1"
GATT_APP_BASE_PATH = "/org/bluez/bleep/gatt"

# Advertisement Interface Constants
ADVERTISEMENT_INTERFACE = BLUEZ_SERVICE_NAME + ".LEAdvertisement1"
ADVERTISING_MANAGER_INTERFACE = BLUEZ_SERVICE_NAME + ".LEAdvertisingManager1"
LE_ADVERTISEMENT_BASE_PATH = "/org/bluez/bleep/advertisement"

# Advertisement Monitor Interface Constants (BZ-11/12)
ADV_MONITOR_INTERFACE = BLUEZ_SERVICE_NAME + ".AdvertisementMonitor1"
ADV_MONITOR_MANAGER_INTERFACE = BLUEZ_SERVICE_NAME + ".AdvertisementMonitorManager1"
ADV_MONITOR_APP_BASE_PATH = "/org/bluez/bleep/adv_monitor_app"

# Media Interface Constants
MEDIA_CONTROL_INTERFACE = BLUEZ_SERVICE_NAME + ".MediaControl1"
MEDIA_ENDPOINT_INTERFACE = BLUEZ_SERVICE_NAME + ".MediaEndpoint1"
MEDIA_TRANSPORT_INTERFACE = BLUEZ_SERVICE_NAME + ".MediaTransport1"
MEDIA_PLAYER_INTERFACE = BLUEZ_SERVICE_NAME + ".MediaPlayer1"
MEDIA_INTERFACE = BLUEZ_SERVICE_NAME + ".Media1"  # Adapter-level service
MEDIA_FOLDER_INTERFACE = BLUEZ_SERVICE_NAME + ".MediaFolder1"
MEDIA_ITEM_INTERFACE = BLUEZ_SERVICE_NAME + ".MediaItem1"

# Agent/Mesh Constants
AGENT_NAMESPACE = "/test/agent"
MESH_AGENT_NAMESPACE = "/mesh/test/agent"
AGENT_INTERFACE = BLUEZ_SERVICE_NAME + ".Agent1"
MESH_AGENT_INTERFACE = BLUEZ_SERVICE_NAME + ".mesh.ProvisionAgent1"
MANAGER_INTERFACE = BLUEZ_SERVICE_NAME + ".AgentManager1"

# Admin Policy Interface Constants (BZ-13/14)
ADMIN_POLICY_SET_INTERFACE = BLUEZ_SERVICE_NAME + ".AdminPolicySet1"
ADMIN_POLICY_STATUS_INTERFACE = BLUEZ_SERVICE_NAME + ".AdminPolicyStatus1"

# DeviceSet Interface Constants (BZ-15)
DEVICE_SET_INTERFACE = BLUEZ_SERVICE_NAME + ".DeviceSet1"

# Battery Provider Interface Constants (BZ-9/10)
BATTERY_INTERFACE = BLUEZ_SERVICE_NAME + ".Battery1"
BATTERY_PROVIDER_INTERFACE = BLUEZ_SERVICE_NAME + ".BatteryProvider1"
BATTERY_PROVIDER_MANAGER_INTERFACE = BLUEZ_SERVICE_NAME + ".BatteryProviderManager1"
BATTERY_PROVIDER_BASE_PATH = "/org/bluez/bleep/battery"

# Bearer Interface Constants (BZ-16) — experimental, per-transport connect/disconnect
BEARER_LE_INTERFACE = BLUEZ_SERVICE_NAME + ".Bearer.LE1"
BEARER_BREDR_INTERFACE = BLUEZ_SERVICE_NAME + ".Bearer.BREDR1"

# MediaAssistant Interface Constants (BZ-19) — LE Audio Broadcast Assistant
MEDIA_ASSISTANT_INTERFACE = BLUEZ_SERVICE_NAME + ".MediaAssistant1"

# BlueZ Profile Manager / Profile interfaces (system bus, per org.bluez.ProfileManager.rst)
PROFILE_MANAGER_INTERFACE = BLUEZ_SERVICE_NAME + ".ProfileManager1"
PROFILE_INTERFACE = BLUEZ_SERVICE_NAME + ".Profile1"

# ============================================================================
# OBEX Interface Constants (BlueZ obexd – session bus)
# ============================================================================
# obexd runs on the session D-Bus under "org.bluez.obex".
# Reference: BlueZ doc/org.bluez.obex.*.rst

OBEX_SERVICE = "org.bluez.obex"
OBEX_ROOT_PATH = "/org/bluez/obex"
OBEX_CLIENT_INTERFACE = OBEX_SERVICE + ".Client1"
OBEX_SESSION_INTERFACE = OBEX_SERVICE + ".Session1"
OBEX_TRANSFER_INTERFACE = OBEX_SERVICE + ".Transfer1"
OBEX_AGENT_INTERFACE = OBEX_SERVICE + ".Agent1"
OBEX_AGENT_MANAGER_INTERFACE = OBEX_SERVICE + ".AgentManager1"

# OBEX profile-specific interfaces
OBEX_PBAP_INTERFACE = OBEX_SERVICE + ".PhonebookAccess1"
OBEX_OPP_INTERFACE = OBEX_SERVICE + ".ObjectPush1"
OBEX_MAP_INTERFACE = OBEX_SERVICE + ".MessageAccess1"
OBEX_MAP_MESSAGE_INTERFACE = OBEX_SERVICE + ".Message1"
OBEX_FTP_INTERFACE = OBEX_SERVICE + ".FileTransfer1"
OBEX_SYNC_INTERFACE = OBEX_SERVICE + ".Synchronization1"
OBEX_IMAGE_INTERFACE = OBEX_SERVICE + ".Image1"  # [experimental]

# ============================================================================
# Classic Profile UUIDs (Bluetooth SIG Assigned Numbers)
# ============================================================================
# 16-bit short forms and 128-bit canonical forms for Classic service detection.
# Full list: bleep.bt_ref.uuids.SPEC_UUID_NAMES__SERV_CLASS

# SPP (Serial Port Profile)
SPP_UUID = "00001101-0000-1000-8000-00805F9B34FB"
SPP_UUID_SHORT = "0x1101"

# OPP (Object Push Profile)
OPP_UUID = "00001105-0000-1000-8000-00805F9B34FB"
OPP_UUID_SHORT = "0x1105"

# PBAP (Phonebook Access Profile – PSE)
PBAP_PSE_UUID = "0000112F-0000-1000-8000-00805F9B34FB"
PBAP_PSE_UUID_SHORT = "0x112f"

# FTP (OBEX File Transfer Profile)
FTP_UUID = "00001106-0000-1000-8000-00805F9B34FB"
FTP_UUID_SHORT = "0x1106"

# MAP (Message Access Profile)
MAP_MSE_UUID = "00001132-0000-1000-8000-00805F9B34FB"
MAP_MSE_UUID_SHORT = "0x1132"
MAP_MNS_UUID = "00001133-0000-1000-8000-00805F9B34FB"
MAP_MNS_UUID_SHORT = "0x1133"
MAP_UUID = "00001134-0000-1000-8000-00805F9B34FB"
MAP_UUID_SHORT = "0x1134"

# ---------------------------------------------------------------------------
# OBEX raw-client constants (for the obexd-independent RFCOMM OBEX client).
# These are the OBEX-layer *service* Target UUIDs placed in the CONNECT Target
# header (HI 0x46) to select a profile — distinct from the SDP service-class
# UUIDs above.  16 raw bytes each.
#   PBAP target per PBAP v1.2 §6.4 (OBEX Target UUID).
#   MAP  target per MAP  v1.4.3 §6.3.
#   FTP  target per GOEP/FTP (Folder Browsing).
# NOTE: these are the authoritative values; the garbled PBAP row in the
# historical obex_design.md §2.6 must not be used.
PBAP_TARGET_UUID = bytes.fromhex("796135f0f0c511d809660800200c9a66")
MAP_TARGET_UUID = bytes.fromhex("bb582b40420c11dbb0de0800200c9a66")
FTP_TARGET_UUID = bytes.fromhex("f9ec7bc4953c11d2984e525400dc9e09")
# MAP Message Notification Service (MNS) OBEX Target — a DISTINCT UUID from the
# MAS target: the MSE places this in the CONNECT Target header when it connects
# INTO the host-run MNS server to deliver event-reports.  Differs from the MAS
# target only in the fourth byte (…2b41 vs …2b40).  MAP v1.4.3 §6.3; matches
# BlueZ obexd (src/plugins/mns MNS_TARGET).
MNS_TARGET_UUID = bytes.fromhex("bb582b41420c11dbb0de0800200c9a66")

# OBEX media-type strings (TYPE header 0x42) used by PBAP/MAP GET/PUT.
OBEX_TYPE_PHONEBOOK = "x-bt/phonebook"
OBEX_TYPE_VCARD_LISTING = "x-bt/vcard-listing"
OBEX_TYPE_FOLDER_LISTING = "x-obex/folder-listing"
OBEX_TYPE_MAP_MSG_LISTING = "x-bt/MAP-msg-listing"
OBEX_TYPE_MAP_MESSAGE = "x-bt/message"
OBEX_TYPE_MAP_MSG_UPDATE = "x-bt/MAP-messageUpdate"
# MNS SetNotificationRegistration (PUT on the MAS link) + the event-report the
# MSE PUTs into the host MNS server.  MAP v1.4.3 §3.2 / §5.
OBEX_TYPE_MAP_NOTIFICATION_REGISTRATION = "x-bt/MAP-NotificationRegistration"
OBEX_TYPE_MAP_EVENT_REPORT = "x-bt/MAP-event-report"

# OBEX-over-L2CAP MTU tuning (GOEP 2.1 §5; Linux L2CAP_OPTIONS).  The raw OBEX
# L2CAP path defaults to the kernel's L2CAP MTU (unchanged behaviour); an operator
# may opt into a larger MTU via ``--l2cap-mtu`` to cut L2CAP segmentation overhead.
# OBEX-over-L2CAP ON-AIR BENCHMARK (OnePlus 15R, 2026-11-10, scripts/obex_l2cap_bench.py):
#   a 576 KB PBAP pull took 27.95 s at the kernel default (875 datagrams) vs 4.80 s
#   at imtu=omtu=32767 (31 datagrams) — a 5.8x standalone win, byte-identical.  8192
#   is the *conservative* opt-in value (still far above the ~672 kernel default,
#   gentler on controller buffers); 32767 is the on-air-proven maximum.  Best-effort:
#   a controller that rejects L2CAP_OPTIONS silently keeps the kernel default.
OBEX_L2CAP_TUNED_MTU = 8192      # conservative opt-in MTU for ``--l2cap-mtu`` (bare flag)

# PBAP application-parameter tags (PBAP v1.2 §6.2.1, Table 6.4).
PBAP_APP_ORDER = 0x01
PBAP_APP_SEARCH_VALUE = 0x02
PBAP_APP_SEARCH_PROPERTY = 0x03
PBAP_APP_MAX_LIST_COUNT = 0x04
PBAP_APP_LIST_START_OFFSET = 0x05
PBAP_APP_PROPERTY_SELECTOR = 0x06
PBAP_APP_FORMAT = 0x07           # 0x00 = vCard 2.1, 0x01 = vCard 3.0
PBAP_APP_PHONEBOOK_SIZE = 0x08
PBAP_FORMAT_VCARD21 = 0x00
PBAP_FORMAT_VCARD30 = 0x01

# MAP application-parameter tags (MAP v1.4.3 §6.3.1).
MAP_APP_MAX_LIST_COUNT = 0x01
MAP_APP_LIST_START_OFFSET = 0x02
MAP_APP_FILTER_MESSAGE_TYPE = 0x03
MAP_APP_ATTACHMENT = 0x0A
MAP_APP_NOTIFICATION_STATUS = 0x0E  # SetNotificationRegistration: 0x00 off / 0x01 on
MAP_APP_CHARSET = 0x14           # 0x00 = native, 0x01 = UTF-8
MAP_CHARSET_UTF8 = 0x01

# MAP SDP attribute IDs (Bluetooth Assigned Numbers + MAP v1.4.3 spec)
MAP_SDP_ATTR_MAS_INSTANCE_ID = 0x0315
MAP_SDP_ATTR_SUPPORTED_MESSAGE_TYPES = 0x0316
MAP_SDP_ATTR_SUPPORTED_FEATURES = 0x0317  # MapSupportedFeatures bitmask

# MapSupportedFeatures bitmask (MAP v1.4.3, Section 7.1.1 / 7.1.2)
# Bits defined for both MCE (client) and MSE (server) roles.
MAP_FEATURE_NOTIFICATION_REGISTRATION = 0x00000001  # Bit 0
MAP_FEATURE_NOTIFICATION = 0x00000002               # Bit 1
MAP_FEATURE_BROWSING = 0x00000004                    # Bit 2
MAP_FEATURE_UPLOADING = 0x00000008                   # Bit 3
MAP_FEATURE_DELETE = 0x00000010                      # Bit 4
MAP_FEATURE_INSTANCE_INFO = 0x00000020               # Bit 5
MAP_FEATURE_EXTENDED_EVENT_REPORT_1_1 = 0x00000040   # Bit 6
MAP_FEATURE_EVENT_REPORT_1_2 = 0x00000080            # Bit 7
MAP_FEATURE_MESSAGE_FORMAT_1_1 = 0x00000100          # Bit 8
MAP_FEATURE_MESSAGES_LISTING_FORMAT_1_1 = 0x00000200 # Bit 9
MAP_FEATURE_PERSISTENT_MSG_HANDLES = 0x00000400      # Bit 10
MAP_FEATURE_DATABASE_ID = 0x00000800                 # Bit 11
MAP_FEATURE_FOLDER_VERSION_COUNTER = 0x00001000      # Bit 12
MAP_FEATURE_CONVERSATION_VERSION_COUNTER = 0x00002000  # Bit 13
MAP_FEATURE_PARTICIPANT_PRESENCE_CHANGE = 0x00004000   # Bit 14
MAP_FEATURE_PARTICIPANT_CHAT_STATE_CHANGE = 0x00008000 # Bit 15
MAP_FEATURE_PBAP_CONTACT_CROSS_REF = 0x00010000       # Bit 16
MAP_FEATURE_NOTIFICATION_FILTERING = 0x00020000        # Bit 17
MAP_FEATURE_UTC_OFFSET_TIMESTAMP = 0x00040000          # Bit 18
MAP_FEATURE_MAPSUPPORTEDFEATURES_IN_CONNECT = 0x00080000  # Bit 19
MAP_FEATURE_CONVERSATION_LISTING = 0x00100000          # Bit 20
MAP_FEATURE_OWNER_STATUS = 0x00200000                  # Bit 21
MAP_FEATURE_MESSAGE_FORWARDING = 0x00400000            # Bit 22

MAP_FEATURE_NAMES = {
    MAP_FEATURE_NOTIFICATION_REGISTRATION: "NotificationRegistration",
    MAP_FEATURE_NOTIFICATION: "Notification",
    MAP_FEATURE_BROWSING: "Browsing",
    MAP_FEATURE_UPLOADING: "Uploading",
    MAP_FEATURE_DELETE: "Delete",
    MAP_FEATURE_INSTANCE_INFO: "InstanceInformation",
    MAP_FEATURE_EXTENDED_EVENT_REPORT_1_1: "ExtendedEventReport1.1",
    MAP_FEATURE_EVENT_REPORT_1_2: "EventReport1.2",
    MAP_FEATURE_MESSAGE_FORMAT_1_1: "MessageFormat1.1",
    MAP_FEATURE_MESSAGES_LISTING_FORMAT_1_1: "MessagesListingFormat1.1",
    MAP_FEATURE_PERSISTENT_MSG_HANDLES: "PersistentMessageHandles",
    MAP_FEATURE_DATABASE_ID: "DatabaseIdentifier",
    MAP_FEATURE_FOLDER_VERSION_COUNTER: "FolderVersionCounter",
    MAP_FEATURE_CONVERSATION_VERSION_COUNTER: "ConversationVersionCounter",
    MAP_FEATURE_PARTICIPANT_PRESENCE_CHANGE: "ParticipantPresenceChange",
    MAP_FEATURE_PARTICIPANT_CHAT_STATE_CHANGE: "ParticipantChatStateChange",
    MAP_FEATURE_PBAP_CONTACT_CROSS_REF: "PBAPContactCrossReference",
    MAP_FEATURE_NOTIFICATION_FILTERING: "NotificationFiltering",
    MAP_FEATURE_UTC_OFFSET_TIMESTAMP: "UTCOffsetTimestamp",
    MAP_FEATURE_MAPSUPPORTEDFEATURES_IN_CONNECT: "MapSupportedFeaturesInConnect",
    MAP_FEATURE_CONVERSATION_LISTING: "ConversationListing",
    MAP_FEATURE_OWNER_STATUS: "OwnerStatus",
    MAP_FEATURE_MESSAGE_FORWARDING: "MessageForwarding",
}

# MAP supported message type bits (SDP attribute 0x0316)
MAP_MSG_TYPE_EMAIL = 0x01
MAP_MSG_TYPE_SMS_GSM = 0x02
MAP_MSG_TYPE_SMS_CDMA = 0x04
MAP_MSG_TYPE_MMS = 0x08
MAP_MSG_TYPE_IM = 0x10

MAP_MSG_TYPE_NAMES = {
    MAP_MSG_TYPE_EMAIL: "EMAIL",
    MAP_MSG_TYPE_SMS_GSM: "SMS_GSM",
    MAP_MSG_TYPE_SMS_CDMA: "SMS_CDMA",
    MAP_MSG_TYPE_MMS: "MMS",
    MAP_MSG_TYPE_IM: "IM",
}


def decode_map_supported_features(bitmask: int) -> list:
    """Decode a MapSupportedFeatures bitmask into human-readable feature names."""
    return [name for bit, name in MAP_FEATURE_NAMES.items() if bitmask & bit]


def decode_map_message_types(bitmask: int) -> list:
    """Decode a MAP supported message types bitmask into names."""
    return [name for bit, name in MAP_MSG_TYPE_NAMES.items() if bitmask & bit]

# SYNC (IrMC Synchronization)
SYNC_UUID = "00001104-0000-1000-8000-00805F9B34FB"
SYNC_UUID_SHORT = "0x1104"
SYNC_CMD_UUID = "00001107-0000-1000-8000-00805F9B34FB"
SYNC_CMD_UUID_SHORT = "0x1107"

# BIP (Basic Imaging Profile) — [experimental] in BlueZ
BIP_UUID = "0000111A-0000-1000-8000-00805F9B34FB"
BIP_UUID_SHORT = "0x111a"
BIP_RESPONDER_UUID = "0000111B-0000-1000-8000-00805F9B34FB"
BIP_RESPONDER_UUID_SHORT = "0x111b"

# PAN (Personal Area Networking)
PAN_PANU_UUID = "00001115-0000-1000-8000-00805F9B34FB"
PAN_PANU_UUID_SHORT = "0x1115"
PAN_NAP_UUID = "00001116-0000-1000-8000-00805F9B34FB"
PAN_NAP_UUID_SHORT = "0x1116"
PAN_GN_UUID = "00001117-0000-1000-8000-00805F9B34FB"
PAN_GN_UUID_SHORT = "0x1117"

# BlueZ PAN D-Bus interfaces (system bus, per org.bluez.Network.rst / NetworkServer.rst)
NETWORK_INTERFACE = BLUEZ_SERVICE_NAME + ".Network1"
NETWORK_SERVER_INTERFACE = BLUEZ_SERVICE_NAME + ".NetworkServer1"

# Aggregate set for classic OBEX profile detection
OBEX_PROFILE_UUIDS = frozenset({
    OPP_UUID, FTP_UUID, PBAP_PSE_UUID, MAP_MSE_UUID, MAP_UUID,
})

# Result/Error Codes
RESULT_OK = 0
RESULT_ERR = 1
RESULT_ERR_NOT_CONNECTED = 2
RESULT_ERR_NOT_SUPPORTED = 3
RESULT_ERR_SERVICES_NOT_RESOLVED = 4
RESULT_ERR_WRONG_STATE = 5
RESULT_ERR_ACCESS_DENIED = 6
RESULT_EXCEPTION = 7
RESULT_ERR_BAD_ARGS = 8
RESULT_ERR_NOT_FOUND = 9
RESULT_ERR_METHOD_SIGNATURE_NOT_EXIST = 10
RESULT_ERR_NO_DEVICES_FOUND = 11
RESULT_ERR_NO_BR_CONNECT = 12
RESULT_ERR_READ_NOT_PERMITTED = 13
RESULT_ERR_NO_REPLY = 14
RESULT_ERR_DEVICE_FORGOTTEN = 15
RESULT_ERR_ACTION_IN_PROGRESS = 16
RESULT_ERR_UNKNOWN_SERVCE = 17
RESULT_ERR_UNKNOWN_OBJECT = 18
RESULT_ERR_REMOTE_DISCONNECT = 19
RESULT_ERR_UNKNOWN_CONNECT_FAILURE = 20
RESULT_ERR_METHOD_CALL_FAIL = 21
RESULT_ERR_NOT_PERMITTED = 22  # Operation not permitted  ## Check validity of these two values
RESULT_ERR_NOT_AUTHORIZED = 23  # Authorization failure

# Granular GATT permission errors (Phase-5 classification)
# BlueZ collapses these at DBus level into NotPermitted but we expose them
# separately after parsing the underlying ATT opcode where possible.
RESULT_ERR_WRITE_NOT_PERMITTED = 24
RESULT_ERR_NOTIFY_NOT_PERMITTED = 25
RESULT_ERR_INDICATE_NOT_PERMITTED = 26
RESULT_ERR_TIMEOUT = 27  # Explicit timeout error (not from BlueZ, used by timeout_manager)

# BlueZ-specific connection error codes (from BlueZDocs/errors.txt)
RESULT_ERR_PROFILE_UNAVAILABLE = 28       # BR/EDR: no connectable services / target service
RESULT_ERR_PAGE_TIMEOUT = 29              # BR/EDR: page timeout (EHOSTDOWN)
RESULT_ERR_CONNECTION_REFUSED = 30        # Remote refused (security, resources, address type)
RESULT_ERR_CONNECTION_LIMIT = 31          # Concurrent connection limit (EMLINK)
RESULT_ERR_ALREADY_CONNECTED = 32         # Profile or ACL already connected (EALREADY/EISCONN)
RESULT_ERR_AUTH_CANCELED = 33             # Pair() canceled by user or agent
RESULT_ERR_AUTH_REJECTED = 34             # Pair() rejected by remote device
RESULT_ERR_AUTH_TIMEOUT = 35              # Pair() timed out
RESULT_ERR_CONNECTION_ABORTED_REMOTE = 36 # Remote terminated (low resources / power off)
RESULT_ERR_CONNECTION_ABORTED_LOCAL = 37  # Local host aborted
RESULT_ERR_PROTOCOL_ERROR = 38            # LMP or link-layer protocol error (EPROTO)
RESULT_ERR_SOCKET_ERROR = 39              # BT IO socket creation/connect failed (EIO)
RESULT_ERR_NOT_POWERED = 40              # Adapter not powered (EHOSTUNREACH)

# GATT read/write requiring an encrypted (bonded) link. BlueZ collapses ATT
# 0x05 (Authentication), 0x0c (Enc Key Size) and 0x0f (Insufficient Encryption)
# into `org.bluez.Error.NotPermitted` with message "Not paired"
# (bluez/src/gatt-client.c:create_gatt_dbus_error). Kept distinct from
# READ_NOT_PERMITTED so analysts can tell "bond required" from "truly denied".
RESULT_ERR_INSUFFICIENT_ENCRYPTION = 41  # ATT 0x0c/0x0f (+ BlueZ "Not paired", which collapses 0x05/0x0c/0x0f) — needs an encrypted/bonded link

# ATT 0x05 (Insufficient Authentication) — needs an *authenticated* (MITM) bond, a stronger gate than
# plain encryption. Only distinguishable from 0x0c/0x0f on the RAW-ATT path (``_ATT_ECODE_TO_RESULT``);
# BlueZ's managed D-Bus path collapses all three into "Not paired" → RESULT_ERR_INSUFFICIENT_ENCRYPTION.
RESULT_ERR_INSUFFICIENT_AUTHENTICATION = 42  # ATT 0x05 — needs an authenticated (MITM) bond

# ATT 0x08 (Insufficient Authorization) — per-attribute authorization gate, distinct from both
# encryption and authentication. Mapped from ``org.bluez.Error.NotAuthorized`` / raw ATT 0x08
# (see RESULT_ERR_NOT_AUTHORIZED above); classified as ``requires_authorization``.

# ---------------------------------------------------------------------------
# Legacy PIN codes (pre-BT 2.1, RequestPinCode agent method).
# Format: string, 1–16 characters, ALPHANUMERIC (BlueZ rejects len<1 or len>16).
# Grouped by length, ordered by empirical frequency within each group.
# ---------------------------------------------------------------------------
COMMON_PINS_4 = ["0000", "1234", "9999", "1111", "0001", "1010", "2468"]
COMMON_PINS_6 = ["000000", "123456", "888888", "098765"]
COMMON_PINS_ALPHA = ["BlueZ", "BRCM", "default"]
COMMON_PINS = COMMON_PINS_4 + COMMON_PINS_6 + COMMON_PINS_ALPHA

# ---------------------------------------------------------------------------
# SSP Passkeys (BT 2.1+, RequestPasskey agent method).
# Format: uint32, 0–999999.  Always displayed as 6-digit zero-padded.
# NOTE: SSP normally generates a RANDOM passkey per pairing attempt;
# brute-forcing random passkeys is infeasible (1-in-1,000,000 per try).
# This list is only useful for the rare case of devices with a FIXED passkey
# (some embedded / industrial hardware).
# ---------------------------------------------------------------------------
COMMON_PASSKEYS = [0, 1234, 123456, 9999, 1111]

# ---------------------------------------------------------------------------
# IO Capability strings for BlueZ AgentManager1.RegisterAgent().
# Empty string "" falls back to KeyboardDisplay in bluetoothd.
# IMPORTANT: For BR/EDR, the kernel converts KeyboardDisplay (0x04) to
# DisplayYesNo (0x01) — they are functionally identical on BR/EDR.
# KeyboardDisplay is SMP-specific (LE).
# ---------------------------------------------------------------------------
AGENT_CAPABILITIES = [
    "NoInputNoOutput",
    "DisplayOnly",
    "DisplayYesNo",
    "KeyboardOnly",
    "KeyboardDisplay",
]

# Base UUID Constants — the canonical BT SIG base UUID (Core Spec v5.4, Vol 3, Part B §2.5.1).
# All short-form (16-bit / 32-bit) UUIDs expand into this 128-bit template.
BT_SIG_BASE_UUID = "00000000-0000-1000-8000-00805F9B34FB"
BT_SIG_BASE_UUID_NODASH = BT_SIG_BASE_UUID.replace("-", "")
# The dashed suffix shared by every 16-bit UUID ("-0000-1000-8000-00805F9B34FB").
# Derived from the base above so short↔long UUID handling has one source of truth.
BT_SIG_BASE_UUID_SUFFIX = BT_SIG_BASE_UUID[8:]

# Company identifiers referenced by name in decode/classification logic. The
# full assigned-numbers table lives in bleep.bt_ref.uuids.SPEC_ID_NAMES__COMPANY_IDENTS
# (auto-generated); these named constants avoid bare magic numbers at call sites.
COMPANY_ID__APPLE = 0x004C
COMPANY_ID__MICROSOFT = 0x0006

# Curated service-data / beacon attribution labels, keyed by 16-bit UUID
# (lower-case, 4 hex). This is the SINGLE authoritative source for these labels;
# the advertisement dissector (analysis/adv_dissect.py) and the device-type
# classifier (analysis/device_type_classifier.py) both consume it so they cannot
# drift. Labels follow the SIG member owner in bleep.bt_ref.uuids; where a
# community source (device-library) groups a UUID differently, the SIG owner
# wins here and the community view is retained separately as a vendor hint.
# G-7.5 triple-pass review corrections are documented in docs/adv_dissection.md.
SERVICE_DATA_PROTOCOL_LABELS = {
    "feaa": "eddystone",              # Google LLC (Eddystone protocol)
    "fe2c": "google_fast_pair",       # Google LLC
    "fcf1": "google_nearby",          # Google LLC
    "fe9f": "google_nearby",          # Google LLC
    "fef3": "google_nearby",          # Google LLC
    "fcc0": "xiaomi",                 # Xiaomi Inc. (community: grouped as Google Nearby)
    "fd6f": "exposure_notification",  # Apple/Google Exposure Notification
    "fe0f": "signify_hue",            # Signify Netherlands B.V. (Philips Hue)
    "fe05": "core_transport_nz",      # CORE Transport Technologies NZ Limited
    "fd69": "samsung",                # Samsung Electronics Co., Ltd
}

# GATT Property Constants
GATT__SERVICE__PROPERTIES = [
    "UUID",
    "Primary",
    "Device",
    "Includes",
    "Handle",
    "Characteristics",
]
GATT__CHARACTERISTIC__PROPERTIES = [
    "UUID",
    "Service",
    "Value",
    "WriteAcquired",
    "NotifyAcquired",
    "Notifying",
    "Flags",
    "Handle",
    "MTU",
]
GATT__DESCRIPTOR__PROPERTIES = ["UUID", "Characteristic", "Value", "Flags", "Handle"]

# Device Interface Constants
BLE__DEVICE_INTERFACES__LIST = [
    "org.bluez.Device1",
    "org.bluez.MediaControl1",
    "org.bluez.Battery1",
    "org.bluez.MediaEndpoint1",
    "org.bluez.MediaTransport1",
]

# Formatting Constants
PRETTY_PRINT__GATT__FORMAT_LEN = 7  # Used for pretty printing GATT data

# Known Device Constants
BLE_CTF_ADDR = "CC:50:E3:B6:BC:A6"

# Introspection Constants
INTROSPECT_SERVICE_STRING = "service"
INTROSPECT_CHARACTERISTIC_STRING = "char"
INTROSPECT_DESCRIPTOR_STRING = "desc"

# UUID Mapping
UUID_NAMES = {
    "00001801-0000-1000-8000-00805F9B34FB": "Generic Attribute Service",
    "0000180A-0000-1000-8000-00805F9B34FB": "Device Information Service",
    "E95D93B0-251D-470A-A062-FA1922DFA9A8": "DFU Control Service",
    "E95D93AF-251D-470A-A062-FA1922DFA9A8": "Event Service",
    "E95D9882-251D-470A-A062-FA1922DFA9A8": "Button Service",
    "E95D6100-251D-470A-A062-FA1922DFA9A8": "Temperature Service",
    "E95DD91D-251D-470A-A062-FA1922DFA9A8": "LED Service",
    "00002A05-0000-1000-8000-00805F9B34FB": "Service Changed",
    "E95D93B1-251D-470A-A062-FA1922DFA9A8": "DFU Control",
    "00002A24-0000-1000-8000-00805F9B34FB": "Model Number String",
    "00002A25-0000-1000-8000-00805F9B34FB": "Serial Number String",
    "00002A26-0000-1000-8000-00805F9B34FB": "Firmware Revision String",
    "E95D9775-251D-470A-A062-FA1922DFA9A8": "micro:bit Event",
    "E95D5404-251D-470A-A062-FA1922DFA9A8": "Client Event",
    "E95D23C4-251D-470A-A062-FA1922DFA9A8": "Client Requirements",
    "E95DB84C-251D-470A-A062-FA1922DFA9A8": "micro:bit Requirements",
    "E95DDA90-251D-470A-A062-FA1922DFA9A8": "Button A State",
    "E95DDA91-251D-470A-A062-FA1922DFA9A8": "Button B State",
    "E95D9250-251D-470A-A062-FA1922DFA9A8": "Temperature",
    "E95D93EE-251D-470A-A062-FA1922DFA9A8": "LED Text",
    "00002902-0000-1000-8000-00805F9B34FB": "Client Characteristic Configuration",
    # BLE CTF UUIDs
    "000000FF-0000-1000-8000-00805F9B34FB": "BLE CTF Flags Service",
    "0000FF01-0000-1000-8000-00805F9B34FB": "BLE CTF Score",
    "0000FF02-0000-1000-8000-00805F9B34FB": "BLE CTF Flag Submission",
    "0000FF03-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #002",
    "0000FF04-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #003",
    "0000FF05-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #005",
    "0000FF06-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #006",
    "0000FF07-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #007",
    "0000FF08-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #008",
    "0000FF0A-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #009",
    "0000FF0B-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #010",
    "0000FF0C-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #011",
    "0000FF0D-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #012 + #014",
    "0000FF0F-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #013",
    "0000FF12-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #015",
    "0000FF10-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #016",
    "0000FF14-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #017",
    "0000FF15-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #018",
    "0000FF16-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #019",
    "0000FF17-0000-1000-8000-00805F9B34FB": "BLE CTF Flag #020",
    # BW-16 UUIDs
    "0000A7E6-0000-1000-8000-00805F9B34FB": "RealTek BW-16 System Status",
    "0000A7E7-0000-1000-8000-00805F9B34FB": "RealTek BW-16 Alert Status",
    # Advanced Audio Distribution Profile (A2DP)
    "0000110A-0000-1000-8000-00805F9B34FB": "Advanced Audio Distribution Profile (A2DP) - A2DP Source",
    "0000110B-0000-1000-8000-00805F9B34FB": "Advanced Audio Distribution Profile (A2DP) - A2DP Sink",
    # ESP SSP (Custom UUID - not in Bluetooth SIG specifications)
    "0000ABF0-0000-1000-8000-00805F9B34FB": "ESP SSP",
    # Espressif custom 128-bit UUIDs observed on ESP32-S3 beacon / gateway
    "6E5F0001-B5A3-F393-E0A9-E50E24DCCA9E": "Espressif custom (iBeacon UUID)",
    "6E5F0005-B5A3-F393-E0A9-E50E24DCCA9E": "Espressif custom (gateway service)",
    # Microsoft Nearby Sharing (proprietary CDPX protocol over BLE)
    "A82EFA21-AE5C-3DDE-9BBC-F16DA7B16C5A": "Microsoft Nearby Sharing",
    # Samsung IcService_New (proprietary cross-device interconnect over RFCOMM)
    "A23D00BC-217C-123B-9C00-FC44577136EE": "Samsung IcService_New",
    # Flock Safety accessory GATT (Penguin external battery pack). Source:
    # colonelpanichacks/flock-you firmware-derived signatures (Flock ALPR camera
    # firmware dump, codename hpnotiq, 2026-09-16). Provenance + the Raven-camera
    # 16-bit service range (0x3100-0x3500, not a UUID_NAMES key) are documented in
    # bleep/analysis/flock_id_ORIGIN.md. These are identification labels for an
    # advertised service; BLEEP never writes the key/control characteristics.
    "E8CCBB38-9532-46A8-9FE5-1814DF172E6F": "Flock Safety accessory service",
    "628913A6-8701-40FF-A3CE-8F453FF0818D": "Flock Safety accessory key characteristic",
    "BB18D1D2-FE71-439F-9529-D4B472D139B5": "Flock Safety accessory control characteristic",
}

# Seed curated community non-SIG UUIDs (Item E). Merged with setdefault so inline
# hand-curated entries above always win; the seed only fills gaps. Public vendor
# reference identifiers (Nordic, Apple) — never captured/fabricated data; see
# bleep.bt_ref.community_uuids for per-entry provenance.
try:
    from .community_uuids import load_community_uuids as _load_community_uuids
    for _cu_key, _cu_name in _load_community_uuids().items():
        UUID_NAMES.setdefault(_cu_key, _cu_name)
except Exception:  # noqa: BLE001
    pass

# Merge user-promoted custom UUID names (observed-catalogue promotions, Item D).
# Best-effort and defensive: a missing/malformed overlay must never break import.
# Promoted entries join the authoritative custom tier consulted first by
# get_name_from_uuid(); operator promotions win over the community seed above.
try:
    from .custom_uuids import load_overlay as _load_uuid_overlay
    UUID_NAMES.update(_load_uuid_overlay())
except Exception:  # noqa: BLE001
    pass

# Common Service/Characteristic UUIDs
DEVICE_INF_SVC_UUID = "0000180A-0000-1000-8000-00805F9B34FB"
MODEL_NUMBER_UUID = "00002A24-0000-1000-8000-00805F9B34FB"
TEMPERATURE_SVC_UUID = "E95D6100-251D-470A-A062-FA1922DFA9A8"
TEMPERATURE_CHR_UUID = "E95D9250-251D-470A-A062-FA1922DFA9A8"
LED_SVC_UUID = "E95DD91D-251D-470A-A062-FA1922DFA9A8"
LED_TEXT_CHR_UUID = "E95D93EE-251D-470A-A062-FA1922DFA9A8"

# Service Discovery Server UUID (16-bit form for Classic device type classification)
SERVICE_DISCOVERY_SERVER_UUID_16 = "1000"

# Arduino BLE Constants
ARDUINO_BLE__BLE_UUID__MASK = "XXXXXXXX-0000-1000-8000-00805F9B34FB"

# ============================================================================
# Audio Profile UUIDs (Bluetooth SIG Assigned Numbers)
# ============================================================================
# These are commonly used audio profile UUIDs for A2DP, HFP, HSP
# Full comprehensive list available in bleep.bt_ref.uuids.SPEC_UUID_NAMES__SERV_CLASS
# Reference: Bluetooth SIG Assigned Numbers - Service Class UUIDs

# A2DP (Advanced Audio Distribution Profile)
A2DP_SOURCE_UUID = "0000110A-0000-1000-8000-00805F9B34FB"
A2DP_SINK_UUID = "0000110B-0000-1000-8000-00805F9B34FB"

# HFP (Hands-Free Profile)
HFP_HANDS_FREE_UUID = "0000111E-0000-1000-8000-00805F9B34FB"
HFP_AUDIO_GATEWAY_UUID = "0000111F-0000-1000-8000-00805F9B34FB"

# HSP (Headset Profile)
HSP_AUDIO_GATEWAY_UUID = "00001112-0000-1000-8000-00805F9B34FB"
HSP_HEADSET_UUID = "00001113-0000-1000-8000-00805F9B34FB"

# AVRCP (Audio/Video Remote Control Profile)
AVRCP_TARGET_UUID = "0000110C-0000-1000-8000-00805F9B34FB"
AVRCP_CONTROLLER_UUID = "0000110E-0000-1000-8000-00805F9B34FB"

# Aggregate set of UUIDs that indicate audio-capable devices.
# Used by Amusica scan filter to identify targets with audio services.
AUDIO_SERVICE_UUIDS = frozenset({
    A2DP_SOURCE_UUID,
    A2DP_SINK_UUID,
    HFP_HANDS_FREE_UUID,
    HFP_AUDIO_GATEWAY_UUID,
    HSP_AUDIO_GATEWAY_UUID,
    HSP_HEADSET_UUID,
    AVRCP_TARGET_UUID,
    AVRCP_CONTROLLER_UUID,
})

# Profile UUID to human-readable name mapping
# (Derived from SPEC_UUID_NAMES__SERV_CLASS for consistency)
AUDIO_PROFILE_NAMES = {
    A2DP_SOURCE_UUID: "A2DP Source",
    A2DP_SINK_UUID: "A2DP Sink",
    HFP_HANDS_FREE_UUID: "HFP Hands-Free",
    HFP_AUDIO_GATEWAY_UUID: "HFP Audio Gateway",
    HSP_AUDIO_GATEWAY_UUID: "HSP Audio Gateway",
    HSP_HEADSET_UUID: "HSP Headset",
    AVRCP_TARGET_UUID: "AVRCP Target",
    AVRCP_CONTROLLER_UUID: "AVRCP Controller",
}

# ============================================================================
# MediaEndpoint ↔ MediaTransport UUID Relationship
# ============================================================================
# In BlueZ, a MediaEndpoint1 interface represents the **remote** device's role
# (e.g. A2DP Sink = "this device can receive audio"), while the associated
# MediaTransport1 interface represents the **local** host's complementary role
# (e.g. A2DP Source = "the host sends audio via this file descriptor").
#
# The transport UUID is always derived from the local endpoint registered by
# the audio server (PulseAudio/PipeWire). Per the Bluetooth SIG AVDTP
# specification, local and remote endpoints must have complementary roles
# (Source ↔ Sink). BlueZ enforces this in avdtp.c:avdtp_find_remote_sep().
#
# This mapping is advisory — used for diagnostic logging and fallback
# transport discovery. BLEEP does not reject transports with unexpected UUIDs.
#
# Reference: BlueZ profiles/audio/transport.c get_uuid(),
#            BlueZ profiles/audio/avdtp.c avdtp_find_remote_sep()
PROFILE_UUID_COMPLEMENTS = {
    A2DP_SINK_UUID: A2DP_SOURCE_UUID,
    A2DP_SOURCE_UUID: A2DP_SINK_UUID,
    HFP_AUDIO_GATEWAY_UUID: HFP_HANDS_FREE_UUID,
    HFP_HANDS_FREE_UUID: HFP_AUDIO_GATEWAY_UUID,
    HSP_AUDIO_GATEWAY_UUID: HSP_HEADSET_UUID,
    HSP_HEADSET_UUID: HSP_AUDIO_GATEWAY_UUID,
    AVRCP_TARGET_UUID: AVRCP_CONTROLLER_UUID,
    AVRCP_CONTROLLER_UUID: AVRCP_TARGET_UUID,
}

# ============================================================================
# Audio Codec Constants (A2DP Codec IDs)
# ============================================================================
# Reference: A2DP Specification, BlueZ MediaEndpoint1 documentation
# Codec IDs are defined in A2DP specification section 4.3.2
# These constants represent the codec identifier byte used in A2DP configuration

SBC_CODEC_ID = 0x00
MP3_CODEC_ID = 0x01
AAC_CODEC_ID = 0x02
ATRAC_CODEC_ID = 0x03
APTX_CODEC_ID = 0x04
APTX_HD_CODEC_ID = 0x05
LC3_CODEC_ID = 0x06
VENDOR_SPECIFIC_CODEC_ID = 0xFF

# Codec ID to human-readable name mapping
CODEC_NAMES = {
    SBC_CODEC_ID: "SBC",
    MP3_CODEC_ID: "MP3",
    AAC_CODEC_ID: "AAC",
    ATRAC_CODEC_ID: "ATRAC",
    APTX_CODEC_ID: "AptX",
    APTX_HD_CODEC_ID: "AptX HD",
    LC3_CODEC_ID: "LC3",
    VENDOR_SPECIFIC_CODEC_ID: "Vendor Specific",
}


# ---------------------------------------------------------------------------
# LE Audio / Isochronous — GATT service & characteristic UUIDs (BT SIG: BAP / PACS /
# ASCS / BASS). Reconnaissance of these is GATT-level and needs **no** ISO socket;
# only the isochronous data path does. Full 128-bit forms so they match
# BlueZ-reported UUIDs directly. (Tier-A recon — PACS/ASCS capability + ASE-state reconnaissance.)
# ---------------------------------------------------------------------------
PACS_SERVICE_UUID = "00001850-0000-1000-8000-00805F9B34FB"   # Published Audio Capabilities
ASCS_SERVICE_UUID = "0000184E-0000-1000-8000-00805F9B34FB"   # Audio Stream Control
BASS_SERVICE_UUID = "0000184F-0000-1000-8000-00805F9B34FB"   # Broadcast Audio Scan

# PACS characteristics
PACS_SINK_PAC_UUID = "00002BC9-0000-1000-8000-00805F9B34FB"
PACS_SOURCE_PAC_UUID = "00002BCB-0000-1000-8000-00805F9B34FB"
PACS_SINK_AUDIO_LOCATIONS_UUID = "00002BCA-0000-1000-8000-00805F9B34FB"
PACS_SOURCE_AUDIO_LOCATIONS_UUID = "00002BCC-0000-1000-8000-00805F9B34FB"
PACS_AVAILABLE_AUDIO_CONTEXTS_UUID = "00002BCD-0000-1000-8000-00805F9B34FB"
PACS_SUPPORTED_AUDIO_CONTEXTS_UUID = "00002BCE-0000-1000-8000-00805F9B34FB"

# ASCS characteristics
ASCS_SINK_ASE_UUID = "00002BC4-0000-1000-8000-00805F9B34FB"
ASCS_SOURCE_ASE_UUID = "00002BC5-0000-1000-8000-00805F9B34FB"
ASCS_CONTROL_POINT_UUID = "00002BC6-0000-1000-8000-00805F9B34FB"

# BASS characteristics (Broadcast Audio Scan — Scan Delegator role)
BASS_CONTROL_POINT_UUID = "00002BC7-0000-1000-8000-00805F9B34FB"
BASS_BROADCAST_RECEIVE_STATE_UUID = "00002BC8-0000-1000-8000-00805F9B34FB"

# Broadcast announcements (seen in extended / periodic advertising)
BROADCAST_AUDIO_ANNOUNCEMENT_UUID = "00001852-0000-1000-8000-00805F9B34FB"  # carries Broadcast_ID
BASIC_AUDIO_ANNOUNCEMENT_UUID = "00001851-0000-1000-8000-00805F9B34FB"      # carries the BASE (future)
# PBP — Public Broadcast Profile: the Public Broadcast Announcement (0x1856) adv service data adds
# a features byte (Encryption/SQ/HQ) + metadata to a public Auracast broadcast (PBP v1.0 §4.2).
PUBLIC_BROADCAST_ANNOUNCEMENT_UUID = "00001856-0000-1000-8000-00805F9B34FB"

# CSIS — Coordinated Set Identification (LE-Audio / CAP set topology; GATT-level, no ISO kernel)
CSIS_SERVICE_UUID = "00001846-0000-1000-8000-00805F9B34FB"
CSIS_SIRK_UUID = "00002B84-0000-1000-8000-00805F9B34FB"       # Set Identity Resolving Key
CSIS_SET_SIZE_UUID = "00002B85-0000-1000-8000-00805F9B34FB"   # Coordinated Set Size
CSIS_SET_LOCK_UUID = "00002B86-0000-1000-8000-00805F9B34FB"   # Set Member Lock
CSIS_RANK_UUID = "00002B87-0000-1000-8000-00805F9B34FB"       # Set Member Rank

# LE-Audio content-control profiles (render/input/telephony/media control over GATT — no ISO kernel).
# All UUIDs are Bluetooth Assigned Numbers (GATT services 3.4 / characteristics 3.8); opcode/field
# layouts are cited in bleep/ble_ops/le_audio/content_control.py to VCP/MICP/HAP/CCP/MCP/TMAP v1.0.
# VCP — Volume Control Profile → VCS
VCS_SERVICE_UUID = "00001844-0000-1000-8000-00805F9B34FB"
VCS_VOLUME_STATE_UUID = "00002B7D-0000-1000-8000-00805F9B34FB"      # Volume_Setting(1)+Mute(1)+Change_Counter(1)
VCS_VOLUME_CONTROL_POINT_UUID = "00002B7E-0000-1000-8000-00805F9B34FB"
VCS_VOLUME_FLAGS_UUID = "00002B7F-0000-1000-8000-00805F9B34FB"
# VOCS — Volume Offset Control Service (included in VCS)
VOCS_SERVICE_UUID = "00001845-0000-1000-8000-00805F9B34FB"
VOCS_OFFSET_STATE_UUID = "00002B80-0000-1000-8000-00805F9B34FB"     # Volume_Offset(sint16 LE)+Change_Counter(1)
VOCS_AUDIO_LOCATION_UUID = "00002B81-0000-1000-8000-00805F9B34FB"
VOCS_CONTROL_POINT_UUID = "00002B82-0000-1000-8000-00805F9B34FB"
VOCS_OUTPUT_DESCRIPTION_UUID = "00002B83-0000-1000-8000-00805F9B34FB"
# AICS — Audio Input Control Service (included in VCS/MICS)
AICS_SERVICE_UUID = "00001843-0000-1000-8000-00805F9B34FB"
AICS_INPUT_STATE_UUID = "00002B77-0000-1000-8000-00805F9B34FB"      # Gain(sint8)+Mute(1)+Gain_Mode(1)+Change_Counter(1)
AICS_CONTROL_POINT_UUID = "00002B7B-0000-1000-8000-00805F9B34FB"
AICS_INPUT_DESCRIPTION_UUID = "00002B7C-0000-1000-8000-00805F9B34FB"
# MICP — Microphone Control Profile → MICS
MICS_SERVICE_UUID = "0000184D-0000-1000-8000-00805F9B34FB"
MICS_MUTE_UUID = "00002BC3-0000-1000-8000-00805F9B34FB"             # 0=not muted,1=muted,2=disabled (direct write)
# HAP — Hearing Access Profile → HAS
HAS_SERVICE_UUID = "00001854-0000-1000-8000-00805F9B34FB"
HAS_FEATURES_UUID = "00002BDA-0000-1000-8000-00805F9B34FB"         # Hearing Aid Features (1-byte bitmap)
HAS_PRESET_CONTROL_POINT_UUID = "00002BDB-0000-1000-8000-00805F9B34FB"
HAS_ACTIVE_PRESET_INDEX_UUID = "00002BDC-0000-1000-8000-00805F9B34FB"
# TMAP — Telephony and Media Audio Profile → TMAS
TMAS_SERVICE_UUID = "00001855-0000-1000-8000-00805F9B34FB"
TMAS_ROLE_UUID = "00002B51-0000-1000-8000-00805F9B34FB"            # TMAP Role (uint16 LE bitmap)
# MCP — Media Control Profile → MCS / GMCS
MCS_SERVICE_UUID = "00001848-0000-1000-8000-00805F9B34FB"
GMCS_SERVICE_UUID = "00001849-0000-1000-8000-00805F9B34FB"
MCS_MEDIA_PLAYER_NAME_UUID = "00002B93-0000-1000-8000-00805F9B34FB"
MCS_MEDIA_STATE_UUID = "00002BA3-0000-1000-8000-00805F9B34FB"      # 0=Inactive,1=Playing,2=Paused,3=Seeking
MCS_MEDIA_CONTROL_POINT_UUID = "00002BA4-0000-1000-8000-00805F9B34FB"
MCS_MEDIA_CP_OPCODES_SUPPORTED_UUID = "00002BA5-0000-1000-8000-00805F9B34FB"  # uint32 LE bitmap
# CCP — Call Control Profile → TBS / GTBS
TBS_SERVICE_UUID = "0000184B-0000-1000-8000-00805F9B34FB"
GTBS_SERVICE_UUID = "0000184C-0000-1000-8000-00805F9B34FB"
TBS_CALL_STATE_UUID = "00002BBD-0000-1000-8000-00805F9B34FB"       # per call: Index(1)+State(1)+Flags(1)
TBS_CALL_CONTROL_POINT_UUID = "00002BBE-0000-1000-8000-00805F9B34FB"
TBS_STATUS_FLAGS_UUID = "00002BBB-0000-1000-8000-00805F9B34FB"


# ---------------------------------------------------------------------------
# SBC codec capabilities and default configuration for endpoint registration
# Values from A2DP specification section 4.3.2 and BlueZ simple-endpoint.
# ---------------------------------------------------------------------------

# Channel Modes: Mono DualChannel Stereo JointStereo
# Frequencies: 16kHz 32kHz 44.1kHz 48kHz
# Subbands: 4 8
# Blocks: 4 8 12 16
# Bitpool: 2-64
SBC_CAPABILITIES = bytes([0xFF, 0xFF, 0x02, 0x40])

# JointStereo 44.1kHz Subbands:8 Blocks:16 Bitpool:2-53
SBC_DEFAULT_CONFIGURATION = bytes([0x21, 0x15, 0x02, 0x35])


# ---------------------------------------------------------------------------
# A2DP vendor codecs (aptX / aptX-HD). On the wire the A2DP "Codec" byte is
# VENDOR_SPECIFIC_CODEC_ID (0xFF); the specific codec is identified by the
# 32-bit Vendor ID + 16-bit Codec ID that begin the capabilities/configuration
# blob (both little-endian). Values confirmed against the OnePlus 15R capture.
# ---------------------------------------------------------------------------
APTX_VENDOR_ID = 0x0000004F        # APT Licensing Ltd / Qualcomm
APTX_A2DP_CODEC_ID = 0x0001
APTX_HD_VENDOR_ID = 0x000000D7     # Qualcomm Technologies International
APTX_HD_A2DP_CODEC_ID = 0x0024
LDAC_VENDOR_ID = 0x0000012D        # Sony
LDAC_A2DP_CODEC_ID = 0x00AA
LHDC_VENDOR_ID = 0x0000053A        # Savitech

# A2/A3 codec-breadth (recognition). IDs from bluez-alsa src/shared/bluetooth-a2dp.h +
# bluetooth.h (BT_COMPID_*), cross-confirmed against PipeWire spa/plugins/bluez5/
# a2dp-codec-caps.h (the source already cited for LDAC).
# aptX Low Latency — the SAME classic-aptX audio bitstream (LL = reduced jitter-buffer
# levels, not a different codec), so it decodes via openaptxdec. Qualcomm ships it under
# two company IDs in the wild (0x0A and 0xD7); match either with codec 0x0002.
APTX_LL_VENDOR_ID = 0x0000000A        # bluez-alsa BT_COMPID_QUALCOMM_TECH_INTL
APTX_LL_VENDOR_ID_ALT = 0x000000D7    # also seen (QTIL); PipeWire APTX_LL_VENDOR_ID2
APTX_LL_A2DP_CODEC_ID = 0x0002
# aptX Adaptive — scalable codec; NO open decoder (not in PipeWire/bluez-alsa/openaptx).
APTX_ADAPTIVE_VENDOR_ID = 0x000000D7  # bluez-alsa BT_COMPID_QUALCOMM_TECH
APTX_ADAPTIVE_A2DP_CODEC_ID = 0x00AD
# LHDC variants (Savitech vendor 0x053A) — NO open decoder; recognised for granularity.
LHDC_V1_A2DP_CODEC_ID = 0x484C        # "HL"
LHDC_V2_A2DP_CODEC_ID = 0x4C32        # "L2"
LHDC_V3_A2DP_CODEC_ID = 0x4C33        # "L3"
LHDC_V5_A2DP_CODEC_ID = 0x4C35        # "L5"
_LHDC_CODEC_ID_TO_VARIANT = {
    LHDC_V1_A2DP_CODEC_ID: "V1", LHDC_V2_A2DP_CODEC_ID: "V2",
    LHDC_V3_A2DP_CODEC_ID: "V3", LHDC_V5_A2DP_CODEC_ID: "V5",
}

# aptX-HD A2DP info element (11 bytes): vendor(4 LE) + codec(2 LE) +
# (sampling_freq << 4 | channel_mode) + 4 reserved bytes.
# sampling-freq bits: 48000=0x1, 44100=0x2, 32000=0x4, 16000=0x8.
# channel-mode bits: stereo=0x2, mono=0x1.
# Sink capabilities: advertise 44.1k+48k (0x3), stereo (0x2) -> 0x32.
APTX_HD_CAPABILITIES = bytes(
    [0xD7, 0x00, 0x00, 0x00, 0x24, 0x00, 0x32, 0x00, 0x00, 0x00, 0x00])
# Default/selected config: 48 kHz (0x1) stereo (0x2) -> (0x1 << 4) | 0x2 = 0x12.
APTX_HD_DEFAULT_CONFIGURATION = bytes(
    [0xD7, 0x00, 0x00, 0x00, 0x24, 0x00, 0x12, 0x00, 0x00, 0x00, 0x00])

# Classic aptX A2DP info element (7 bytes): vendor(4 LE) + codec(2 LE) +
# (sampling_freq << 4 | channel_mode). Same freq/channel bit values as aptX-HD but
# NO 4 reserved bytes. Confirmed against DS220's advertised aptX SEP (4f000000010032).
# Sink capabilities: advertise 44.1k+48k (0x3), stereo (0x2) -> 0x32.
APTX_CAPABILITIES = bytes([0x4F, 0x00, 0x00, 0x00, 0x01, 0x00, 0x32])
# Default/selected config: 48 kHz (0x1) stereo (0x2) -> 0x12.
APTX_DEFAULT_CONFIGURATION = bytes([0x4F, 0x00, 0x00, 0x00, 0x01, 0x00, 0x12])

# Map the (sampling_freq nibble) bit to a PCM rate, for decoder RTP caps.
_APTX_FREQ_BIT_TO_RATE = {0x1: 48000, 0x2: 44100, 0x4: 32000, 0x8: 16000}

# LDAC A2DP info element (8 bytes): vendor(4 LE = 2D 01 00 00) + codec(2 LE = AA 00) +
# frequency(1) + channel_mode(1). Layout + bit values from the PipeWire SPA source
# (spa/plugins/bluez5/a2dp-codec-caps.h) and
# cross-confirmed against DS220's advertised LDAC SEP (caps 2d010000aa003c07) and its
# negotiated config (2d010000aa001001). Frequency bits differ from aptX:
_LDAC_FREQ_BIT_TO_RATE = {0x20: 44100, 0x10: 48000, 0x08: 88200,
                          0x04: 96000, 0x02: 176400, 0x01: 192000}
# channel-mode bits: MONO=0x04, DUAL=0x02, STEREO=0x01.
# Capabilities: advertise 44.1k+48k+88.2k+96k (0x3C) + all channel modes (0x07).
LDAC_CAPABILITIES = bytes([0x2D, 0x01, 0x00, 0x00, 0xAA, 0x00, 0x3C, 0x07])
# Default/selected config: 48 kHz (0x10) stereo (0x01) — matches DS220's negotiation.
LDAC_DEFAULT_CONFIGURATION = bytes([0x2D, 0x01, 0x00, 0x00, 0xAA, 0x00, 0x10, 0x01])


def ldac_config_rate(config, default: int = 48000) -> int:
    """Return the PCM sample rate (Hz) selected in an LDAC config blob (byte 6 is the
    frequency bitmap; see ``_LDAC_FREQ_BIT_TO_RATE``). Falls back to *default*."""
    try:
        b = bytes(config)
        freq = b[6]
        for bit, rate in _LDAC_FREQ_BIT_TO_RATE.items():
            if freq & bit:
                return rate
    except (IndexError, TypeError, ValueError):
        pass
    return default


def identify_vendor_codec(blob) -> Optional[str]:
    """Identify an A2DP vendor codec from its capabilities/configuration blob.

    Returns a coarse family token: ``'aptx_hd'``, ``'aptx'``, ``'aptx_ll'``,
    ``'aptx_adaptive'``, ``'ldac'``, ``'lhdc'`` — or ``None`` when the vendor/codec IDs are
    not recognised (or the blob is too short). The token stays coarse for backward
    compatibility (e.g. all LHDC variants → ``'lhdc'``); use :func:`lhdc_variant` for the
    specific LHDC version.
    """
    if not blob:
        return None
    b = bytes(blob)
    if len(b) < 6:
        return None
    vendor = b[0] | (b[1] << 8) | (b[2] << 16) | (b[3] << 24)
    codec = b[4] | (b[5] << 8)
    if vendor == APTX_HD_VENDOR_ID and codec == APTX_HD_A2DP_CODEC_ID:
        return "aptx_hd"
    if vendor == APTX_VENDOR_ID and codec == APTX_A2DP_CODEC_ID:
        return "aptx"
    # aptX Low Latency — same classic-aptX bitstream; Qualcomm 0x0A or 0xD7, codec 0x0002.
    if vendor in (APTX_LL_VENDOR_ID, APTX_LL_VENDOR_ID_ALT) and codec == APTX_LL_A2DP_CODEC_ID:
        return "aptx_ll"
    # aptX Adaptive — distinct scalable codec (0xD7/0x00AD); identify-only, no open decoder.
    if vendor == APTX_ADAPTIVE_VENDOR_ID and codec == APTX_ADAPTIVE_A2DP_CODEC_ID:
        return "aptx_adaptive"
    if vendor == LDAC_VENDOR_ID and codec == LDAC_A2DP_CODEC_ID:
        return "ldac"
    if vendor == LHDC_VENDOR_ID:
        return "lhdc"
    return None


# --------------------------------------------------------------------------------------
# R-1: canonical BT audio codec registry — single source of truth for codec NAMING.
#
# The identity DATA already lives above (numeric `*_CODEC_ID`, `*_VENDOR_ID`/`*_A2DP_CODEC_ID`,
# `CODEC_NAMES`, `identify_vendor_codec()`). This registry does NOT duplicate it — it adds only the
# one thing that was scattered across layers: a map from a canonical token to its BlueALSA `-c`
# spelling + accepted aliases, so the CLI verbs, `bluealsa_backend`, and the preflight (R-2) speak
# ONE vocabulary instead of three. Canonical tokens match `identify_vendor_codec`'s family tokens
# (aptx_hd/aptx/aptx_ll/aptx_adaptive/ldac/lhdc) extended with the mandatory/other codecs.
# ``bluealsa=None`` ⇒ BlueALSA has no such codec. Order mirrors the BlueALSA ``--help`` listing so
# ``BLUEALSA_CODEC_NAMES`` reads naturally. Provenance: bluez-alsa ``src/shared/bluetooth-a2dp.h`` +
# ``bluealsad --help``.
_AUDIO_CODEC_REGISTRY = {
    # token            bluealsa spelling    extra aliases (token + bluealsa + '-'/' ' forms auto-added)
    "sbc":           {"bluealsa": "SBC",        "aliases": ()},
    "mp3":           {"bluealsa": "MP3",        "aliases": ("mpeg",)},
    "aac":           {"bluealsa": "AAC",        "aliases": ()},
    "aptx":          {"bluealsa": "aptX",       "aliases": ()},
    "aptx_hd":       {"bluealsa": "aptX-HD",    "aliases": ("aptxhd",)},
    "aptx_ll":       {"bluealsa": "aptX-LL",    "aliases": ("aptxll",)},
    "aptx_adaptive": {"bluealsa": None,         "aliases": ("aptxadaptive",)},
    "faststream":    {"bluealsa": "FastStream", "aliases": ()},
    "ldac":          {"bluealsa": "LDAC",       "aliases": ()},
    "lhdc":          {"bluealsa": None,         "aliases": ()},
    "lc3_swb":       {"bluealsa": "LC3-SWB",    "aliases": ("lc3swb",)},
    "msbc":          {"bluealsa": "mSBC",       "aliases": ()},
    "cvsd":          {"bluealsa": "CVSD",       "aliases": ()},
    "opus":          {"bluealsa": "Opus",       "aliases": ()},
}

# alias (lower-cased) -> canonical token. Built from each token, its '-'/' ' forms, its BlueALSA
# spelling, explicit aliases, and the `CODEC_NAMES` display spellings that map cleanly.
_CODEC_ALIAS_TO_TOKEN: "Dict[str, str]" = {}
for _tok, _meta in _AUDIO_CODEC_REGISTRY.items():
    _names = {_tok, _tok.replace("_", "-"), _tok.replace("_", " ")}
    if _meta["bluealsa"]:
        _names.add(_meta["bluealsa"])
    _names.update(_meta["aliases"])
    for _n in _names:
        _CODEC_ALIAS_TO_TOKEN[_n.lower()] = _tok
for _id, _disp in CODEC_NAMES.items():
    _t = _disp.lower().replace(" ", "_")
    if _t in _AUDIO_CODEC_REGISTRY:
        _CODEC_ALIAS_TO_TOKEN[_disp.lower()] = _t


def resolve_codec_token(name) -> Optional[str]:
    """Map any codec spelling (CLI token, BlueALSA name, ``CODEC_NAMES`` display, common alias) to
    its canonical token — e.g. ``'aptX-HD'`` / ``'aptx-hd'`` / ``'AptX HD'`` → ``'aptx_hd'``.
    Case-insensitive. Returns ``None`` for an unrecognised name, a falsy input, or ``'auto'`` (not a
    concrete codec — callers handle 'auto' specially)."""
    if not name:
        return None
    return _CODEC_ALIAS_TO_TOKEN.get(str(name).strip().lower())


def codec_bluealsa_name(token) -> Optional[str]:
    """Canonical token → the spelling ``bluealsa -c`` expects, or ``None`` if BlueALSA has no such
    codec (e.g. ``'lhdc'``/``'aptx_adaptive'``)."""
    meta = _AUDIO_CODEC_REGISTRY.get(token)
    return meta["bluealsa"] if meta else None


# BlueALSA-negotiable codec spellings in ``--help`` order — consumed by bluealsa_backend.KNOWN_CODECS.
BLUEALSA_CODEC_NAMES = tuple(m["bluealsa"] for m in _AUDIO_CODEC_REGISTRY.values() if m["bluealsa"])

# Role-shaped CLI ``--codec`` choice sets (F-2: play = encode-capable; record = sink-preference /
# decode). Byte-identical to the pre-R-1 hardcoded argparse choices — single-sourced here so the two
# verbs cannot drift. ``'auto'`` = let the chosen path negotiate the best mutually-supported codec.
A2DP_PLAY_CODEC_CHOICES = ("SBC", "MP3", "AAC", "aptx_hd", "ldac", "auto")
A2DP_RECORD_CODEC_CHOICES = ("SBC", "AAC", "aptx_hd", "ldac", "auto")


def lhdc_variant(blob) -> Optional[str]:
    """Return the specific LHDC version (``'V1'``/``'V2'``/``'V3'``/``'V5'``) from an LHDC
    capabilities/configuration blob, or ``None`` for a non-LHDC / unknown-variant blob.

    LHDC is Savitech vendor ``0x053A`` with a per-version codec id (bluez-alsa
    ``src/shared/bluetooth-a2dp.h``: V1 0x484C, V2 0x4C32, V3 0x4C33, V5 0x4C35). Best-effort,
    never raises.
    """
    if not blob:
        return None
    b = bytes(blob)
    if len(b) < 6:
        return None
    vendor = b[0] | (b[1] << 8) | (b[2] << 16) | (b[3] << 24)
    if vendor != LHDC_VENDOR_ID:
        return None
    return _LHDC_CODEC_ID_TO_VARIANT.get(b[4] | (b[5] << 8))


# LHDC V5 A2DP framing-offset selector (see bleep/ble_ops/audio/audio_codec.py). The LHDC
# media-payload header between the RTP header and the [u16 LE length] frame stream is of
# uncertain size (PipeWire's struct lhdc_media_payload = 2 bytes; WillyBilly06's on-device
# glue empirically used 1), so BLEEP lets the operator pick: a fixed length (int, typically
# 1 or 2), 'auto' (probe it from the captured stream), or 'passthrough' (strip only RTP and
# let a self-framing decoder CLI find it). This pure validator is the single source of truth
# for both the CLI (`audio-record --lhdc-framing`, as an argparse ``type=``) and the decode
# path's env/precedence resolver. The 0..8 cap is a sanity bound (the header is 1-2 bytes).
_LHDC_FRAMING_UPPER = 8


def parse_lhdc_framing_value(value):
    """Validate/normalise an LHDC framing selector, returning its canonical string form
    (``'auto'`` / ``'passthrough'`` / ``'<int>'``) or ``None`` for an unset value.

    Usable directly as an ``argparse`` ``type=`` callable: raises ``ValueError`` (which
    argparse reports) on anything that is not ``auto``, ``passthrough``, or an integer in
    ``0..8``. Never returns silently-wrong values.
    """
    if value is None:
        return None
    s = str(value).strip().lower()
    if s == "":
        return None
    if s in ("auto", "passthrough"):
        return s
    try:
        n = int(s)
    except (TypeError, ValueError):
        raise ValueError(
            f"invalid LHDC framing value {value!r}: expected 'auto', 'passthrough', or an "
            "integer media-payload header length (typically 1 or 2)")
    if n < 0 or n > _LHDC_FRAMING_UPPER:
        raise ValueError(
            f"invalid LHDC framing header length {n}: must be 0..{_LHDC_FRAMING_UPPER} "
            "(the LHDC media-payload header is 1 or 2 bytes)")
    return str(n)


def aptx_hd_config_rate(config, default: int = 48000) -> int:
    """Return the PCM sample rate (Hz) selected in an aptX/aptX-HD config blob.

    The sampling-frequency nibble is the high nibble of byte 6 (after the 6-byte
    vendor/codec header). Falls back to *default* if the blob is malformed.
    """
    try:
        b = bytes(config)
        freq_bit = (b[6] >> 4) & 0x0F
        for bit, rate in _APTX_FREQ_BIT_TO_RATE.items():
            if freq_bit & bit:
                return rate
    except (IndexError, TypeError, ValueError):
        pass
    return default


CODEC_NAME_TO_ID = {v.upper(): k for k, v in CODEC_NAMES.items()}


def codec_name_to_id(name: str) -> Optional[int]:
    """Map a codec name (e.g. 'SBC', 'AAC', 'MP3') to its numeric ID.

    Returns None if the name is not recognised.
    """
    return CODEC_NAME_TO_ID.get(name.upper())


def get_codec_name(codec_id: int) -> str:
    """
    Get human-readable codec name from codec ID.
    
    Parameters
    ----------
    codec_id : int
        Codec ID (e.g., SBC_CODEC_ID = 0x00)
    
    Returns
    -------
    str
        Codec name or "Unknown" if not recognized
    """
    return CODEC_NAMES.get(codec_id, "Unknown")


# Display names for the vendor codecs identify_vendor_codec() recognises. Single
# source of truth shared by the observation-DB path (core/observations/_media.py)
# and the live enumerate path (modes/media.py) so the two cannot drift.
VENDOR_CODEC_DISPLAY_NAMES = {
    "aptx": "aptX",
    "aptx_hd": "aptX HD",
    "aptx_ll": "aptX LL",
    "aptx_adaptive": "aptX Adaptive",
    "ldac": "LDAC",
    "lhdc": "LHDC",
}


def resolve_codec_name(codec_id, blob=None) -> Optional[str]:
    """Human-readable codec name, resolving a vendor codec to its specific name.

    Standard codecs map directly via :func:`get_codec_name`. A vendor codec
    (``VENDOR_SPECIFIC_CODEC_ID`` / 0xFF) is resolved from the negotiated
    capabilities/configuration *blob*'s vendor + codec IDs to aptX / aptX HD /
    LDAC / LHDC; when the blob is absent or unrecognised it falls back to the
    generic ``get_codec_name`` value ("Vendor Specific"). Returns ``None`` only
    for a ``None`` *codec_id*. Best-effort — never raises on a malformed blob.
    """
    if codec_id is None:
        return None
    if codec_id == VENDOR_SPECIFIC_CODEC_ID:
        vc = identify_vendor_codec(blob) if blob else None
        display = VENDOR_CODEC_DISPLAY_NAMES.get(vc, get_codec_name(codec_id))
        # LHDC: append the specific version (V1/V2/V3/V5) when the blob identifies it.
        if vc == "lhdc":
            variant = lhdc_variant(blob)
            if variant:
                display = f"{display} {variant}"
        return display
    return get_codec_name(codec_id)


# ============================================================================
# Deprecated GATT Profile UUIDs (BZ-20 through BZ-23)
# ============================================================================
# BlueZ removed the D-Bus plugin interfaces for these profiles in BlueZ 5.48+.
# The underlying GATT services still exist on devices and are already readable
# via standard GATT enumeration.  These constants enable profile-aware
# recognition and structured value interpretation at the GATT level.

# --- Health Thermometer Service (0x1809) ---
HEALTH_THERMOMETER_SVC_UUID = "00001809-0000-1000-8000-00805F9B34FB"
TEMP_MEASUREMENT_CHR_UUID = "00002A1C-0000-1000-8000-00805F9B34FB"
TEMP_TYPE_CHR_UUID = "00002A1D-0000-1000-8000-00805F9B34FB"
INTERMEDIATE_TEMP_CHR_UUID = "00002A1E-0000-1000-8000-00805F9B34FB"
MEASUREMENT_INTERVAL_CHR_UUID = "00002A21-0000-1000-8000-00805F9B34FB"

# --- Heart Rate Service (0x180D) ---
HEART_RATE_SVC_UUID = "0000180D-0000-1000-8000-00805F9B34FB"
HR_MEASUREMENT_CHR_UUID = "00002A37-0000-1000-8000-00805F9B34FB"
BODY_SENSOR_LOCATION_CHR_UUID = "00002A38-0000-1000-8000-00805F9B34FB"
HR_CONTROL_POINT_CHR_UUID = "00002A39-0000-1000-8000-00805F9B34FB"

# --- Cycling Speed and Cadence Service (0x1816) ---
CSC_SVC_UUID = "00001816-0000-1000-8000-00805F9B34FB"
CSC_MEASUREMENT_CHR_UUID = "00002A5B-0000-1000-8000-00805F9B34FB"
CSC_FEATURE_CHR_UUID = "00002A5C-0000-1000-8000-00805F9B34FB"
SC_CONTROL_POINT_CHR_UUID = "00002A55-0000-1000-8000-00805F9B34FB"
SENSOR_LOCATION_CHR_UUID = "00002A5D-0000-1000-8000-00805F9B34FB"

# --- Proximity Profile Services (0x1802 / 0x1803 / 0x1804) ---
IMMEDIATE_ALERT_SVC_UUID = "00001802-0000-1000-8000-00805F9B34FB"
LINK_LOSS_SVC_UUID = "00001803-0000-1000-8000-00805F9B34FB"
TX_POWER_SVC_UUID = "00001804-0000-1000-8000-00805F9B34FB"
ALERT_LEVEL_CHR_UUID = "00002A06-0000-1000-8000-00805F9B34FB"
TX_POWER_LEVEL_CHR_UUID = "00002A07-0000-1000-8000-00805F9B34FB"

DEPRECATED_GATT_PROFILE_SVCS = frozenset({
    HEALTH_THERMOMETER_SVC_UUID,
    HEART_RATE_SVC_UUID,
    CSC_SVC_UUID,
    IMMEDIATE_ALERT_SVC_UUID,
    LINK_LOSS_SVC_UUID,
    TX_POWER_SVC_UUID,
})

DEPRECATED_GATT_PROFILE_NAMES = {
    HEALTH_THERMOMETER_SVC_UUID: "Health Thermometer",
    HEART_RATE_SVC_UUID: "Heart Rate",
    CSC_SVC_UUID: "Cycling Speed and Cadence",
    IMMEDIATE_ALERT_SVC_UUID: "Immediate Alert (Proximity)",
    LINK_LOSS_SVC_UUID: "Link Loss (Proximity)",
    TX_POWER_SVC_UUID: "Tx Power (Proximity)",
}

# Characteristic-to-parent-service mapping for profile recognition
DEPRECATED_GATT_CHR_TO_SVC = {
    TEMP_MEASUREMENT_CHR_UUID: HEALTH_THERMOMETER_SVC_UUID,
    TEMP_TYPE_CHR_UUID: HEALTH_THERMOMETER_SVC_UUID,
    INTERMEDIATE_TEMP_CHR_UUID: HEALTH_THERMOMETER_SVC_UUID,
    MEASUREMENT_INTERVAL_CHR_UUID: HEALTH_THERMOMETER_SVC_UUID,
    HR_MEASUREMENT_CHR_UUID: HEART_RATE_SVC_UUID,
    BODY_SENSOR_LOCATION_CHR_UUID: HEART_RATE_SVC_UUID,
    HR_CONTROL_POINT_CHR_UUID: HEART_RATE_SVC_UUID,
    CSC_MEASUREMENT_CHR_UUID: CSC_SVC_UUID,
    CSC_FEATURE_CHR_UUID: CSC_SVC_UUID,
    SC_CONTROL_POINT_CHR_UUID: CSC_SVC_UUID,
    SENSOR_LOCATION_CHR_UUID: CSC_SVC_UUID,
    ALERT_LEVEL_CHR_UUID: IMMEDIATE_ALERT_SVC_UUID,
    TX_POWER_LEVEL_CHR_UUID: TX_POWER_SVC_UUID,
}


def get_profile_name(profile_uuid: str) -> str:
    """
    Get human-readable profile name from UUID.
    
    Parameters
    ----------
    profile_uuid : str
        Profile UUID (e.g., A2DP_SINK_UUID)
    
    Returns
    -------
    str
        Profile name or "Unknown Profile" if not recognized
    """
    return AUDIO_PROFILE_NAMES.get(profile_uuid.strip().upper(), "Unknown Profile")
