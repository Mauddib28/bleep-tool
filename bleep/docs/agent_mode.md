# Agent Mode

_Last updated: 2026-10-16 — corrected the `--adapter` description: it IS honored for device
resolution (`--pair`/`--trust`/`--untrust`); the earlier "no-op" note was stale (fixed by M-1)._

The `bleep agent` mode provides a command-line interface for Bluetooth pairing operations. This document covers the usage and options of this mode.

## Overview

The agent mode allows you to register a Bluetooth agent for handling pairing requests and managing trust relationships. It supports different types of agents with various capabilities and interaction models.

## Basic Usage

```
bleep agent [OPTIONS]
```

## Agent Types

The `--mode` option determines which type of agent to create:

- `simple`: Auto-accepts all pairing requests. Useful for unattended operation.
- `interactive`: Prompts user via terminal for all decisions. Good for CLI applications.
- `enhanced`: Configurable callback-based agent. Suitable for integration with other applications.
- `pairing`: Full-featured agent with state machine and secure storage. Best for complex applications.

## Agent Capabilities

The `--cap` option sets the agent's capabilities:

- `none`: No input or output capability (`NoInputNoOutput`).
- `display`: Can display but not accept input (`DisplayOnly`).
- `yesno`: Can display and accept yes/no input (`DisplayYesNo`).
- `keyboard`: Can accept input but not display (`KeyboardOnly`).
- `kbdisp`: Can both display and accept input (`KeyboardDisplay`).

## Options

### Registration Options

- `--mode=MODE`: Agent type (simple, interactive, enhanced, pairing).
- `--cap=CAP`: Agent capabilities (none, display, yesno, keyboard, kbdisp).
- `--default`: Register as the default agent.
- `--no-auto-accept`: Prompt for pairing confirmation instead of auto-accepting (for enhanced and pairing agents). Auto-accept is the default behaviour.
- `--use-database-pin`: Consult the observation DB for a stored PIN/passkey for the target before prompting (opt-in, schema v29). Wraps the agent's IO handler in a `DatabaseIOHandler` (`dbuslayer/agent_io.py`). See [Automatic PIN / passkey storage](pairing_agent.md#automatic-pin--passkey-storage--retrieval-schema-v29) in the pairing-agent docs; `bleep pair` additionally supports `--store-pin` to persist the credential that worked.
- `--timeout=SECONDS`: Timeout for pairing operations (default: 30 seconds).
- `--status`: Show current agent/pairing status and exit.
- `--adapter=NAME`: Selects the controller that `--pair`/`--trust`/`--untrust` resolve the target device against (M-1). `bleep/modes/agent.py` threads it into `_get_device_path(...)` → `system_dbus__bluez_adapter(NAME)`; `None` (the default) keeps BlueZ's default adapter. Note: the pairing-*agent* registration (the `org.bluez.AgentManager1` object) remains process-global — `--adapter` scopes the device lookup, not the agent object.

### Trust Management

- `--trust=MAC`: Set a device as trusted.
- `--untrust=MAC`: Set a device as untrusted.
- `--list-trusted`: List all trusted devices.

### Bond Management

- `--list-bonded`: List all bonded devices with stored keys.
- `--remove-bond=MAC`: Remove bonding information for a device.
- `--storage-path=PATH`: Path to store bonding information.

### Pairing

- `--pair=MAC`: Pair with a device (only for pairing agent).

## Examples

### Run a Simple Agent

```bash
# Register a simple agent as default with no input/output capability
bleep agent --mode=simple --cap=none --default
```

### Run an Interactive Agent

```bash
# Register an interactive agent with keyboard-display capability
bleep agent --mode=interactive --cap=kbdisp
```

### Pair with a Device

```bash
# Pair with a specific device
bleep agent --mode=pairing --pair=00:11:22:33:44:55 --cap=kbdisp
```

### Manage Trust Relationships

```bash
# Set a device as trusted
bleep agent --trust=00:11:22:33:44:55

# List all trusted devices
bleep agent --list-trusted

# Set a device as untrusted
bleep agent --untrust=00:11:22:33:44:55
```

### Manage Bond Information

```bash
# List all bonded devices
bleep agent --list-bonded

# Remove bond information for a device
bleep agent --remove-bond=00:11:22:33:44:55

# Use custom storage path
bleep agent --list-bonded --storage-path=/path/to/storage
```

## Programmatic Usage

The agent functionality is also available programmatically. See [Pairing Agent](./pairing_agent.md) documentation for details.

## Related Documentation

- [Pairing Agent](./pairing_agent.md): Comprehensive guide to the pairing agent system.
- [Agent Documentation Index](./agent_documentation_index.md): Index of all agent-related documentation.
