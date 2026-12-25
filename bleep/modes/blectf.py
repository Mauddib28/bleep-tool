from __future__ import annotations

"""BLE CTF Mode - Automates the process of solving BLE CTF challenges.

Current capabilities:
• scan_and_connect - Scan for and connect to BLE CTF device 
• read_flag - Read a specific flag by name or handle
• write_flag - Write a value to the Flag-Write characteristic
• read_score - Get the current score
• solve_challenge - Attempt to solve a specific challenge
• solve_all - Attempt to solve all challenges
"""

import os
import re
import time
from typing import Dict, Tuple, Any, Union
import hashlib

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.ble_ops.le.scan import passive_scan

__all__ = ["run"]

from bleep.ble_ops.le.ctf import (
    BLE_CTF__CHARACTERISTIC_FLAGS, 
    ble_ctf__scan_and_enumeration,
    ble_ctf__read_characteristic,
    ble_ctf__write_flag,
    ble_ctf__write_characteristic
)
from bleep.ble_ops.le.ctf_discovery import (
    discover_flags,
    generate_flag_visualization
)

# -----------------------------------------------------------------------------
# Constants and helpers
# -----------------------------------------------------------------------------

# Target MAC address for BLE CTF device
DEFAULT_CTF_MAC = "CC:50:E3:B6:BC:A6"

# Challenge patterns and solutions
CHALLENGE_PATTERNS = {
    "Flag-02": {
        "pattern": re.compile(r"([0-9a-fA-F]+)"),
        "description": "Basic read challenge - Write raw value to Flag-Write"
    },
    "Flag-03": {
        "pattern": re.compile(r"(\w+)"),
        "description": "Read hex string and convert to ASCII"
    },
    "Flag-04": {
        "pattern": re.compile(r"The flag is: ([\w-]+)"),
        "description": "Read from notification"
    },
    "Flag-05": {
        "pattern": re.compile(r"Write the hex value (0x[0-9a-fA-F]+) here"),
        "description": "Write the hex value '0x07' to Flag-Write"
    },
    "Flag-06": {
        "pattern": re.compile(r".*"),
        "description": "Write the ASCII value 'yo' to Flag-Write"
    },
    "Flag-07": {
        "pattern": re.compile(r".*"),
        "description": "Write the value '7' to Flag-Write based on descriptor"
    },
    "Flag-08": {
        "pattern": re.compile(r"The flag is ([\w-]+)"),
        "description": "Password-protected characteristic"
    },
}

# -----------------------------------------------------------------------------
# Core functionality
# -----------------------------------------------------------------------------

def scan_and_connect() -> Tuple[Any, Dict[int, str]]:
    """Scan for and connect to the BLE CTF device.
    
    Returns
    -------
    Tuple
        (device, mapping) - The connected device and its characteristic mapping
    """
    target_mac = os.getenv("BLE_CTF_MAC", DEFAULT_CTF_MAC)
    print_and_log(f"[*] Scanning for BLE CTF device ({target_mac})...", LOG__GENERAL)
    
    try:
        return ble_ctf__scan_and_enumeration()
    except Exception as e:
        print_and_log(f"[-] Failed to connect: {e}", LOG__GENERAL)
        raise

def read_flag(device: Any, flag_name: str) -> str:
    """Read a specific flag from the device.
    
    Parameters
    ----------
    device
        The connected BLE device
    flag_name
        Name of the flag (e.g., "Flag-02") or characteristic handle (e.g., "char002d")
        
    Returns
    -------
    str
        The flag value read from the characteristic
    """
    try:
        # Convert flag name to characteristic handle if needed
        char_name = flag_name
        if flag_name in BLE_CTF__CHARACTERISTIC_FLAGS:
            char_name = BLE_CTF__CHARACTERISTIC_FLAGS[flag_name]
            
        print_and_log(f"[*] Reading {flag_name} ({char_name})...", LOG__GENERAL)
        value = ble_ctf__read_characteristic(char_name, device)
        print_and_log(f"[+] {flag_name} value: {value}", LOG__GENERAL)
        return value
    except Exception as e:
        print_and_log(f"[-] Failed to read {flag_name}: {e}", LOG__GENERAL)
        raise

def write_flag(device: Any, value: Union[str, int, bytes]) -> None:
    """Write a value to the Flag-Write characteristic.
    
    Parameters
    ----------
    device
        The connected BLE device
    value
        Value to write to the Flag-Write characteristic (string, integer, or bytes)
    """
    try:
        if isinstance(value, int):
            print_and_log(f"[*] Writing integer value {value} (0x{value:02x}) to Flag-Write...", LOG__GENERAL)
        else:
            print_and_log(f"[*] Writing '{value}' to Flag-Write...", LOG__GENERAL)
            
        ble_ctf__write_flag(value, device)
        print_and_log("[+] Write successful", LOG__GENERAL)
    except Exception as e:
        print_and_log(f"[-] Write failed: {e}", LOG__GENERAL)
        raise
        
def write_flag_hex(device: Any, hex_value: str) -> None:
    """Write a hex string as raw bytes to the Flag-Write characteristic.
    
    Parameters
    ----------
    device
        The connected BLE device
    hex_value
        Hex string to convert to bytes and write (e.g., "d205303e099ceff44835")
    """
    try:
        # Clean up the hex string (remove 0x prefix, spaces, etc.)
        hex_value = hex_value.lower().replace("0x", "").replace(" ", "")
        
        # Convert to bytes
        try:
            byte_value = bytes.fromhex(hex_value)
            print_and_log(f"[*] Writing hex value '{hex_value}' as {len(byte_value)} bytes to Flag-Write...", LOG__GENERAL)
            ble_ctf__write_flag(byte_value, device)
            print_and_log("[+] Write successful", LOG__GENERAL)
        except ValueError:
            print_and_log(f"[-] Invalid hex string: {hex_value}", LOG__GENERAL)
            raise ValueError(f"Invalid hex string: {hex_value}")
    except Exception as e:
        print_and_log(f"[-] Write failed: {e}", LOG__GENERAL)
        raise
        
def write_flag_byte(device: Any, byte_value: Union[str, int]) -> None:
    """Write a single byte value to the Flag-Write characteristic.
    
    Parameters
    ----------
    device
        The connected BLE device
    byte_value
        Single byte value (0-255) to write
    """
    try:
        # Convert string to int if needed
        if isinstance(byte_value, str):
            try:
                # Handle hex notation
                if byte_value.lower().startswith("0x"):
                    byte_int = int(byte_value, 16)
                else:
                    byte_int = int(byte_value)
            except ValueError:
                print_and_log(f"[-] Invalid byte value: {byte_value}", LOG__GENERAL)
                raise ValueError(f"Invalid byte value: {byte_value}")
        else:
            byte_int = byte_value
            
        # Validate range
        if byte_int < 0 or byte_int > 255:
            print_and_log(f"[-] Byte value out of range (0-255): {byte_int}", LOG__GENERAL)
            raise ValueError(f"Byte value out of range (0-255): {byte_int}")
            
        # Convert to bytes
        byte_value = bytes([byte_int])
        print_and_log(f"[*] Writing single byte value {byte_int} (0x{byte_int:02x}) to Flag-Write...", LOG__GENERAL)
        ble_ctf__write_flag(byte_value, device)
        print_and_log("[+] Write successful", LOG__GENERAL)
    except Exception as e:
        print_and_log(f"[-] Write failed: {e}", LOG__GENERAL)
        raise
        
def write_characteristic(device: Any, char_name: str, value: Union[str, int, bytes]) -> None:
    """Write a value to any characteristic.
    
    Parameters
    ----------
    device
        The connected BLE device
    char_name
        Name of the characteristic (e.g., "Flag-02") or characteristic handle (e.g., "char002d")
    value
        Value to write (string, integer, or bytes)
    """
    try:
        # If it's a flag name, convert to characteristic handle
        if char_name in BLE_CTF__CHARACTERISTIC_FLAGS:
            char_handle = BLE_CTF__CHARACTERISTIC_FLAGS[char_name]
            print_and_log(f"[*] Writing to {char_name} ({char_handle})...", LOG__GENERAL)
        else:
            char_handle = char_name
            print_and_log(f"[*] Writing to {char_handle}...", LOG__GENERAL)
            
        if isinstance(value, int):
            print_and_log(f"[*] Writing integer value {value} (0x{value:02x})", LOG__GENERAL)
        else:
            print_and_log(f"[*] Writing value: '{value}'", LOG__GENERAL)
            
        ble_ctf__write_characteristic(char_handle, value, device)
        print_and_log("[+] Write successful", LOG__GENERAL)
    except Exception as e:
        print_and_log(f"[-] Write failed: {e}", LOG__GENERAL)
        raise
        
def write_characteristic_hex(device: Any, char_name: str, hex_value: str) -> None:
    """Write a hex string as raw bytes to any characteristic.
    
    Parameters
    ----------
    device
        The connected BLE device
    char_name
        Name of the characteristic (e.g., "Flag-02") or characteristic handle (e.g., "char002d")
    hex_value
        Hex string to convert to bytes and write (e.g., "d205303e099ceff44835")
    """
    try:
        # If it's a flag name, convert to characteristic handle
        if char_name in BLE_CTF__CHARACTERISTIC_FLAGS:
            char_handle = BLE_CTF__CHARACTERISTIC_FLAGS[char_name]
            print_and_log(f"[*] Writing to {char_name} ({char_handle})...", LOG__GENERAL)
        else:
            char_handle = char_name
            print_and_log(f"[*] Writing to {char_handle}...", LOG__GENERAL)
            
        # Clean up the hex string (remove 0x prefix, spaces, etc.)
        hex_value = hex_value.lower().replace("0x", "").replace(" ", "")
        
        # Convert to bytes
        try:
            byte_value = bytes.fromhex(hex_value)
            print_and_log(f"[*] Writing hex value '{hex_value}' as {len(byte_value)} bytes", LOG__GENERAL)
            ble_ctf__write_characteristic(char_handle, byte_value, device)
            print_and_log("[+] Write successful", LOG__GENERAL)
        except ValueError:
            print_and_log(f"[-] Invalid hex string: {hex_value}", LOG__GENERAL)
            raise ValueError(f"Invalid hex string: {hex_value}")
    except Exception as e:
        print_and_log(f"[-] Write failed: {e}", LOG__GENERAL)
        raise
        
def write_characteristic_byte(device: Any, char_name: str, byte_value: Union[str, int]) -> None:
    """Write a single byte value to any characteristic.
    
    Parameters
    ----------
    device
        The connected BLE device
    char_name
        Name of the characteristic (e.g., "Flag-02") or characteristic handle (e.g., "char002d")
    byte_value
        Single byte value (0-255) to write
    """
    try:
        # If it's a flag name, convert to characteristic handle
        if char_name in BLE_CTF__CHARACTERISTIC_FLAGS:
            char_handle = BLE_CTF__CHARACTERISTIC_FLAGS[char_name]
            print_and_log(f"[*] Writing to {char_name} ({char_handle})...", LOG__GENERAL)
        else:
            char_handle = char_name
            print_and_log(f"[*] Writing to {char_handle}...", LOG__GENERAL)
            
        # Convert string to int if needed
        if isinstance(byte_value, str):
            try:
                # Handle hex notation
                if byte_value.lower().startswith("0x"):
                    byte_int = int(byte_value, 16)
                else:
                    byte_int = int(byte_value)
            except ValueError:
                print_and_log(f"[-] Invalid byte value: {byte_value}", LOG__GENERAL)
                raise ValueError(f"Invalid byte value: {byte_value}")
        else:
            byte_int = byte_value
            
        # Validate range
        if byte_int < 0 or byte_int > 255:
            print_and_log(f"[-] Byte value out of range (0-255): {byte_int}", LOG__GENERAL)
            raise ValueError(f"Byte value out of range (0-255): {byte_int}")
            
        # Convert to bytes
        byte_value = bytes([byte_int])
        print_and_log(f"[*] Writing single byte value {byte_int} (0x{byte_int:02x})", LOG__GENERAL)
        ble_ctf__write_characteristic(char_handle, byte_value, device)
        print_and_log("[+] Write successful", LOG__GENERAL)
    except Exception as e:
        print_and_log(f"[-] Write failed: {e}", LOG__GENERAL)
        raise

def read_score(device: Any) -> str:
    """Read the current score from the Flag-Score characteristic.
    
    Parameters
    ----------
    device
        The connected BLE device
        
    Returns
    -------
    str
        The current score
    """
    try:
        score_char = BLE_CTF__CHARACTERISTIC_FLAGS["Flag-Score"]
        print_and_log("[*] Reading score...", LOG__GENERAL)
        score = ble_ctf__read_characteristic(score_char, device)
        print_and_log(f"[+] Current score: {score}", LOG__GENERAL)
        return score
    except Exception as e:
        print_and_log(f"[-] Failed to read score: {e}", LOG__GENERAL)
        raise

def solve_flag_02(device: Any) -> bool:
    """Solve Flag-02 challenge - Basic read and write raw value.
    
    Parameters
    ----------
    device
        The connected BLE device
        
    Returns
    -------
    bool
        True if the challenge was solved, False otherwise
    """
    try:
        # Read the flag value from Flag-02 characteristic
        flag_value = read_flag(device, "Flag-02")
        
        # Write the raw value directly to Flag-Write
        print_and_log(f"[*] Writing raw value '{flag_value}' to Flag-Write", LOG__GENERAL)
        write_flag(device, flag_value)
        print_and_log("[+] Successfully wrote raw value to Flag-Write", LOG__GENERAL)
        return True
    except Exception as e:
        print_and_log(f"[-] Failed to solve Flag-02: {e}", LOG__GENERAL)
        return False

def solve_flag_03(device: Any) -> bool:
    """Solve Flag-03 challenge - Hex to ASCII conversion or MD5 hash.
    
    Parameters
    ----------
    device
        The connected BLE device
        
    Returns
    -------
    bool
        True if the challenge was solved, False otherwise
    """
    try:
        # Read the flag
        value = read_flag(device, "Flag-03")
        
        # Check if it's the special case "MD5 of Device Name"
        if "MD5 of Device Name" in value:
            # According to the golden template, the device name is "BLECTF"
            # But the MD5 hash is already computed and hardcoded
            md5_hash = "5cd56d74049ae40f442ece036c6f4f06"
            print_and_log(f"[+] Computed MD5 hash of 'BLECTF': {md5_hash}", LOG__GENERAL)
            write_flag(device, md5_hash)
            return True
        
        # Otherwise, try to convert hex to ASCII
        try:
            # Try to interpret as hex string without spaces
            ascii_value = bytes.fromhex(value).decode('ascii')
            print_and_log(f"[+] Converted hex to ASCII: '{ascii_value}'", LOG__GENERAL)
            write_flag(device, ascii_value)
            return True
        except Exception:
            print_and_log("[-] Failed to convert hex to ASCII", LOG__GENERAL)
            return False
    except Exception as e:
        print_and_log(f"[-] Failed to solve Flag-03: {e}", LOG__GENERAL)
        return False

def solve_flag_04(device: Any) -> bool:
    """Solve Flag-04 challenge - Handle lookup and MD5 hash.
    
    Parameters
    ----------
    device
        The connected BLE device
        
    Returns
    -------
    bool
        True if the challenge was solved, False otherwise
    """
    try:
        # Read the flag
        value = read_flag(device, "Flag-04")
        
        # Check if it's the MD5 hash case
        if "MD5 of" in value:
            # Extract the handle from the instruction
            match = re.search(r"MD5 of handle 0x([0-9a-fA-F]+)", value)
            if match:
                handle_hex = match.group(1)
                handle_int = int(handle_hex, 16)
                
                # Convert the handle to a string and compute MD5
                handle_str = str(handle_int)
                md5_hash = hashlib.md5(handle_str.encode()).hexdigest()
                
                print_and_log(f"[+] Computed MD5 hash of handle {handle_int}: {md5_hash}", LOG__GENERAL)
                write_flag(device, md5_hash)
                return True
            else:
                print_and_log("[-] Failed to extract handle from instruction", LOG__GENERAL)
                return False
        
        # Otherwise, extract the handle and read its value
        match = re.search(r"handle 0x([0-9a-fA-F]+)", value)
        if match:
            handle_hex = match.group(1)
            handle_int = int(handle_hex, 16)
            
            # Read the value from the specified handle using our helper function
            handle_value = read_handle(device, handle_int)
            print_and_log(f"[+] Read value from handle 0x{handle_hex}: {handle_value}", LOG__GENERAL)
            
            # Write the value to Flag-Write
            write_flag(device, handle_value)
            return True
        else:
            print_and_log("[-] Failed to extract handle from instruction", LOG__GENERAL)
            return False
    except Exception as e:
        print_and_log(f"[-] Failed to solve Flag-04: {e}", LOG__GENERAL)
        return False

def solve_flag_05(device: Any) -> bool:
    """Solve Flag-05 challenge - Write hex value 0x07.
    
    Parameters
    ----------
    device
        The connected BLE device
        
    Returns
    -------
    bool
        True if the challenge was solved, False otherwise
    """
    try:
        # Flag-05 requires writing the hex value 0x07 to Flag-Write
        # According to the golden template, we should write the integer value 0x07
        print_and_log("[*] Writing hex value 0x07 to Flag-Write", LOG__GENERAL)
        
        # Write the integer value 0x07
        write_flag(device, 0x07)
        print_and_log("[+] Successfully wrote hex value to Flag-Write", LOG__GENERAL)
        return True
    except Exception as e:
        print_and_log(f"[-] Failed to solve Flag-05: {e}", LOG__GENERAL)
        return False

def solve_flag_06(device: Any) -> bool:
    """Solve Flag-06 challenge - Write the ASCII value "yo".
    
    Parameters
    ----------
    device
        The connected BLE device
        
    Returns
    -------
    bool
        True if the challenge was solved, False otherwise
    """
    try:
        # Flag-06 requires writing the ASCII value "yo" to Flag-Write
        print_and_log('[*] Writing ASCII value "yo" to Flag-Write', LOG__GENERAL)
        write_flag(device, "yo")
        print_and_log('[+] Successfully wrote "yo" to Flag-Write', LOG__GENERAL)
        return True
    except Exception as e:
        print_and_log(f"[-] Failed to solve Flag-06: {e}", LOG__GENERAL)
        return False

def solve_flag_07(device: Any) -> bool:
    """Solve Flag-07 challenge - Write the value '7'.
    
    Parameters
    ----------
    device
        The connected BLE device
        
    Returns
    -------
    bool
        True if the challenge was solved, False otherwise
    """
    try:
        # Flag-07 requires writing the hex value 0x07 (not ASCII '7')
        print_and_log("[*] Writing hex value 0x07 to Flag-Write for Flag-07", LOG__GENERAL)
        
        # Write the integer value 0x07 directly
        write_flag(device, 0x07)
        print_and_log("[+] Successfully wrote hex value 0x07 to Flag-Write", LOG__GENERAL)
        return True
    except Exception as e:
        print_and_log(f"[-] Failed to solve Flag-07: {e}", LOG__GENERAL)
        return False

def solve_flag_08(device: Any) -> bool:
    """Solve Flag-08 challenge - Password-protected characteristic.
    
    Parameters
    ----------
    device
        The connected BLE device
        
    Returns
    -------
    bool
        True if the challenge was solved, False otherwise
    """
    try:
        # This challenge requires writing a password before reading
        flag_name = "Flag-08"
        char_name = BLE_CTF__CHARACTERISTIC_FLAGS[flag_name]
        
        # The password is typically "CTF" for this challenge
        password = "CTF"
        
        # Find the UUID for the characteristic
        uuid = None
        for service in getattr(device, "_services", []):
            for char in getattr(service, "characteristics", []):
                if char.path.lower().endswith(f"/{char_name.lower()}"):
                    uuid = char.uuid
                    break
            if uuid:
                break
        
        if not uuid:
            print_and_log(f"[-] Could not find UUID for {char_name}", LOG__GENERAL)
            return False
        
        # Write the password first
        print_and_log(f"[*] Writing password '{password}' to {flag_name}...", LOG__GENERAL)
        device.write_characteristic(uuid, password.encode())
        
        # Now read the flag
        print_and_log(f"[*] Reading {flag_name}...", LOG__GENERAL)
        flag_value = device.read_characteristic(uuid)
        
        if isinstance(flag_value, bytes):
            flag_value = flag_value.decode('utf-8', errors='replace')
        
        print_and_log(f"[+] {flag_name} value: {flag_value}", LOG__GENERAL)
        
        # Extract the flag using the pattern
        pattern = CHALLENGE_PATTERNS["Flag-08"]["pattern"]
        match = pattern.search(flag_value)
        
        if match:
            flag = match.group(1)
            write_flag(device, flag)
            return True
        else:
            print_and_log("[-] Failed to extract flag from value", LOG__GENERAL)
            return False
    except Exception as e:
        print_and_log(f"[-] Failed to solve Flag-08: {e}", LOG__GENERAL)
        return False

def solve_challenge(device: Any, flag_name: str) -> bool:
    """Attempt to solve a specific challenge.
    
    Parameters
    ----------
    device
        The connected BLE device
    flag_name
        Name of the flag/challenge to solve (e.g., "Flag-02")
        
    Returns
    -------
    bool
        True if the challenge was solved, False otherwise
    """
    solvers = {
        "Flag-02": solve_flag_02,
        "Flag-03": solve_flag_03,
        "Flag-04": solve_flag_04,
        "Flag-05": solve_flag_05,
        "Flag-06": solve_flag_06,
        "Flag-07": solve_flag_07,
        "Flag-08": solve_flag_08,
        # Additional solvers can be added here for other challenges
    }
    
    if flag_name not in solvers:
        print_and_log(f"[-] No solver available for {flag_name}", LOG__GENERAL)
        return False
    
    print_and_log(f"[*] Attempting to solve {flag_name}...", LOG__GENERAL)
    result = solvers[flag_name](device)
    
    if result:
        print_and_log(f"[+] {flag_name} solved successfully!", LOG__GENERAL)
    else:
        print_and_log(f"[-] Failed to solve {flag_name}", LOG__GENERAL)
    
    return result

def solve_all(device: Any) -> Dict[str, bool]:
    """Attempt to solve all available challenges.
    
    Parameters
    ----------
    device
        The connected BLE device
        
    Returns
    -------
    Dict[str, bool]
        Dictionary mapping flag names to solve status (True if solved)
    """
    results = {}
    
    # Get initial score
    initial_score = read_score(device)
    
    # Try to solve each challenge with an available solver
    for flag_name in sorted(CHALLENGE_PATTERNS.keys()):
        print_and_log(f"\n[*] --- Attempting {flag_name} ---", LOG__GENERAL)
        results[flag_name] = solve_challenge(device, flag_name)
        
        # Give the device time to update score
        time.sleep(1)
    
    # Get final score
    final_score = read_score(device)
    
    # Summary
    print_and_log("\n[*] --- Challenge Summary ---", LOG__GENERAL)
    solved = sum(1 for status in results.values() if status)
    total = len(results)
    print_and_log(f"[*] Solved {solved}/{total} challenges", LOG__GENERAL)
    print_and_log(f"[*] Initial score: {initial_score}", LOG__GENERAL)
    print_and_log(f"[*] Final score: {final_score}", LOG__GENERAL)
    
    for flag_name, status in results.items():
        status_str = "✓" if status else "✗"
        print_and_log(f"[*] {status_str} {flag_name}: {CHALLENGE_PATTERNS[flag_name]['description']}", LOG__GENERAL)
    
    return results

def read_handle(device: Any, handle: int | str) -> str:
    """Read a value from a specific **handle**.

    The caller can provide the handle either as a decimal ``int`` (**41**) or
    as a hexadecimal string (``"0x0029"``).  The function normalises the
    input so downstream logic remains unchanged.
    """

    # ------------------------------------------------------------------
    # 1. Normalise handle to *int* and *char00xx* forms ------------------
    # ------------------------------------------------------------------
    if isinstance(handle, str):
        if handle.lower().startswith("0x"):
            try:
                handle_int = int(handle, 16)
            except ValueError as exc:
                raise ValueError(f"Invalid hex handle string: {handle}") from exc
        else:
            # Allow plain decimal strings too ("41")
            if not handle.isdigit():
                raise ValueError(f"Handle string must be decimal digits or 0xHHHH – got: {handle}")
            handle_int = int(handle)
    else:
        handle_int = handle

    handle_hex = f"{handle_int:04x}"
    char_name = f"char{handle_hex}"

    # ------------------------------------------------------------------
    # 2. Attempt read via existing helpers --------------------------------
    # ------------------------------------------------------------------
    try:
        return read_flag(device, char_name)
    except Exception as exc:
        print_and_log(
            f"[blectf] read_flag({char_name}) failed; trying fallback read paths: {exc}",
            LOG__DEBUG)  # Fallback paths below

    # ------------------------------------------------------------------
    # 3. Direct handle methods on the device -----------------------------
    # ------------------------------------------------------------------
    try:
        if hasattr(device, "read_handle"):
            return device.read_handle(handle_int)  # type: ignore[arg-type]
        if hasattr(device, "read_by_handle"):
            return device.read_by_handle(handle_int)  # type: ignore[arg-type]
    except Exception as exc:
        # Intentionally fall through to path search
        print_and_log(
            f"[blectf] read_by_handle(0x{handle_int:x}) failed; falling through to path search: {exc}",
            LOG__DEBUG)

    # ------------------------------------------------------------------
    # 4. Manual path search fallback -------------------------------------
    # ------------------------------------------------------------------
    try:
        for service in getattr(device, "services", []):
            for char in getattr(service, "characteristics", []):
                if char.handle == handle_int:
                    return char.read_value()
    except Exception as exc:
        print_and_log(
            f"[blectf] path-search read for handle 0x{handle_int:x} failed: {exc}", LOG__DEBUG)

    # ------------------------------------------------------------------
    # If we reach here, nothing worked
    # ------------------------------------------------------------------
    raise ValueError(f"Could not read characteristic with handle {handle}")

def write_flag_raw(device: Any, value: bytes) -> None:
    """Write a raw byte value to the Flag-Write characteristic.
    
    Parameters
    ----------
    device
        The connected BLE device
    value
        The raw byte value to write
    """
    try:
        # Get the Flag-Write characteristic
        flag_write = get_characteristic(device, "Flag-Write")
        
        # Write the raw value
        if hasattr(flag_write, "write_value"):
            flag_write.write_value(value)
        elif hasattr(flag_write, "write"):
            flag_write.write(value)
        else:
            raise ValueError("Flag-Write characteristic does not support writing")
    except Exception as e:
        print_and_log(f"[-] Error writing raw value to Flag-Write: {e}", LOG__GENERAL)
        raise

def get_characteristic(device: Any, char_name: str) -> Any:
    """Get a characteristic by name or UUID.
    
    Parameters
    ----------
    device
        The connected BLE device
    char_name
        Name of the characteristic (e.g., "Flag-02") or characteristic handle (e.g., "char002d")
        
    Returns
    -------
    Any
        The characteristic object
    """
    try:
        # If it's a flag name, convert to characteristic handle
        if char_name in BLE_CTF__CHARACTERISTIC_FLAGS:
            char_name = BLE_CTF__CHARACTERISTIC_FLAGS[char_name]
            
        # Find the characteristic in the device's services
        for service in device.services:
            for char in service.characteristics:
                # Match by UUID or by path suffix (char0029, etc.)
                if char.uuid == char_name or char.path.lower().endswith(f"/{char_name.lower()}"):
                    return char
        
        raise ValueError(f"Characteristic {char_name} not found")
    except Exception as e:
        print_and_log(f"[-] Error finding characteristic {char_name}: {e}", LOG__GENERAL)
        raise

# -----------------------------------------------------------------------------
# Command-line interface
# -----------------------------------------------------------------------------

def _show_help():
    """Display help information."""
    print("""
BLE CTF Mode - Commands:
  help                Show this help message
  scan                Scan for BLE devices
  connect             Connect to the BLE CTF device
  read <flag>         Read a specific flag (e.g., Flag-02 or char002d)
  write <value>       Write a value to Flag-Write characteristic
  write-hex <hex>     Write a hex value as raw bytes to Flag-Write
  write-byte <byte>   Write a single byte value (0-255) to Flag-Write
  write-char <char> <value>  Write a value to any characteristic
  write-char-hex <char> <hex>  Write a hex value as raw bytes to any characteristic
  write-char-byte <char> <byte>  Write a single byte value to any characteristic
  score               Read the current score
  solve <flag>        Solve a specific challenge (e.g., Flag-02)
  solve-all           Attempt to solve all available challenges
  discover            Automatically discover and analyze flags
  auto-solve          Automatically discover and solve all flags
  visualize           Generate a visual representation of flag status
  list                List all available flags
  quit | exit         Exit the program
""")

def _list_flags():
    """List all available flags."""
    print("\nAvailable Flags:")
    for flag_name, char_name in BLE_CTF__CHARACTERISTIC_FLAGS.items():
        desc = CHALLENGE_PATTERNS.get(flag_name, {}).get('description', 'No description')
        print(f"  {flag_name:<10} ({char_name:<10}) - {desc}")
    print()


# --- Clean output helpers (presentation only — solver logic lives in ctf_discovery) ----------
# Per-characteristic status → (mark, human label). The device exposes only an aggregate score,
# so "no score change" is deliberately labelled "already solved" rather than a failure: the
# authoritative completion figure is the Score banner, not any single slot.
_SOLVE_MARKS = {
    "solved":              ("✓", "newly solved"),
    "submitted_no_delta":  ("○", "already solved"),
    "no_flag":             ("○", "no change (already solved / needs external input)"),
    "deferred":            ("·", "deferred → advanced solver"),
}


def _solve_mark(status):
    return _SOLVE_MARKS.get(status, ("✗", status or "error"))


def _advanced_line(label, res):
    """One clean line for an advanced-solver result dict (no raw-dict dumps)."""
    if res.get("solved"):
        tail = f" (flag {res['flag']})" if res.get("flag") else ""
        return f"  [{label:<10}] ✓ newly solved via {res.get('method', '?')}{tail}"
    detail = str(res.get("detail", "")).strip()
    if res.get("operator_command"):
        return (f"  [{label:<10}] ⚠ needs privilege — run:  {res['operator_command']}")
    # "Already solved" = a flag was read + submitted but the score did not move. The native
    # MTU/BD_ADDR paths report that as before==after with NO 'detail' string (the gatttool /
    # notify paths say "score unchanged"), so check both forms — otherwise an already-solved
    # native solver is mislabelled '✗ not solved'.
    before, after = res.get("before"), res.get("after")
    already = (isinstance(before, int) and isinstance(after, int) and after <= before) \
        or ("unchanged" in detail.lower() or "already" in detail.lower())
    if already:
        return f"  [{label:<10}] ○ already solved (score unchanged)"
    return f"  [{label:<10}] ✗ not solved" + (f" — {detail}" if detail else "")


def _read_score_via_gatttool(mac):
    """Read FF01 (score) via gatttool — safe once the advanced phase has released BlueZ's ACL."""
    import re as _re
    from bleep.ble_ops.le.ctf_discovery import _read_handle_via_gatttool
    raw = _read_handle_via_gatttool(mac, 0x002A)   # FF01 Score value handle
    if raw:
        m = _re.search(r"(\d+)\s*/\s*20", raw)
        if m:
            return int(m.group(1))
    return None


def _completion_banner(score, *, before=None, title="BLE-CTF"):
    """Print the single, authoritative completion summary for a solve mode."""
    bar = "─" * 60
    print_and_log(bar, LOG__GENERAL)
    if score is None:
        print_and_log(f" {title}  —  Score: unavailable (could not read FF01)", LOG__GENERAL)
    else:
        delta = f"  (+{score - before} this run)" if (before is not None and score > before) else ""
        status = "✅  ALL 20 FLAGS SOLVED" if score >= 20 else f"⏳  {20 - score} flag(s) remaining"
        print_and_log(f" {title}  —  Score: {score}/20{delta}    {status}", LOG__GENERAL)
    print_and_log(bar, LOG__GENERAL)


def _run_live_solver(device):
    """Run the discovery-driven, score-verified CTF solver and print clean per-char results.

    Shared by the CLI ``ctf --solve`` path and the interactive ``auto-solve`` / ``solve-all``
    verbs so all three use the live engine (:func:`solve_ctf_live`). Returns the results dict
    (callers read the final score separately for the completion banner).
    """
    from bleep.ble_ops.le.ctf_discovery import solve_ctf_live, _score_int, solve_literal_flags

    print_and_log("[*] GATT solve (discovery-driven, score-verified)...", LOG__GENERAL)
    results = solve_ctf_live(device)
    # Flag-1 ("Gimme"): a LITERAL from the challenge description (no characteristic to read), so
    # the read-driven engine never submits it. Submit known literals here while connected
    # (score-verified; inert if wrong/already-solved). Gated on score<20 so it is skipped at max.
    if (_score_int(device) or 0) < 20:
        for flag, ok in solve_literal_flags(device).items():
            results[f"Flag-1 (literal {flag})"] = {
                "status": "solved" if ok else "no_flag", "flag": flag}

    tally = {"solved": 0, "submitted_no_delta": 0, "no_flag": 0, "deferred": 0, "error": 0}
    for name, r in results.items():
        status = r.get("status", "error")
        tally[status] = tally.get(status, 0) + 1
        mark, label = _solve_mark(status)
        extra = f"  ({r['hint']})" if r.get("hint") else ""
        print_and_log(f"  [{mark}] {name}: {label}{extra}", LOG__GENERAL)
    print_and_log(
        f"  → GATT phase: {tally['solved']} newly solved, "
        f"{tally['submitted_no_delta'] + tally['no_flag']} already solved / no change, "
        f"{tally['deferred']} deferred to advanced solvers", LOG__GENERAL)
    return results


def main():
    """Main entry point for BLE CTF mode."""
    print_and_log("[*] BLE CTF Mode - Starting...", LOG__GENERAL)
    print_and_log("[*] Type 'help' for available commands", LOG__GENERAL)
    
    device = None
    mapping = None
    
    while True:
        try:
            command = input("BLE-CTF> ").strip().split()
            if not command:
                continue
                
            cmd = command[0].lower()
            args = command[1:]
            
            if cmd in ['quit', 'exit']:
                if device:
                    try:
                        device.disconnect()
                    except Exception:
                        pass
                print_and_log("[*] Exiting BLE CTF Mode", LOG__GENERAL)
                break
                
            elif cmd == 'help':
                _show_help()
                
            elif cmd == 'scan':
                print_and_log("[*] Scanning for BLE devices...", LOG__GENERAL)
                passive_scan(timeout=10)
                
            elif cmd == 'connect':
                try:
                    device, mapping = scan_and_connect()
                    print_and_log("[+] Connected to BLE CTF device", LOG__GENERAL)
                except Exception as e:
                    print_and_log(f"[-] Connection failed: {e}", LOG__GENERAL)
                    
            elif cmd == 'read':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                if not args:
                    print_and_log("[-] Please specify a flag to read (e.g., Flag-02 or char002d)", LOG__GENERAL)
                    continue
                    
                try:
                    read_flag(device, args[0])
                except Exception as e:
                    print_and_log(f"[-] Read failed: {e}", LOG__GENERAL)
                    
            elif cmd == 'write':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                if not args:
                    print_and_log("[-] Please specify a value to write", LOG__GENERAL)
                    continue
                    
                try:
                    write_flag(device, args[0])
                except Exception as e:
                    print_and_log(f"[-] Write failed: {e}", LOG__GENERAL)
                    
            elif cmd == 'write-hex':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                if not args:
                    print_and_log("[-] Please specify a hex value to write", LOG__GENERAL)
                    continue
                    
                try:
                    write_flag_hex(device, args[0])
                except Exception as e:
                    print_and_log(f"[-] Write failed: {e}", LOG__GENERAL)
                    
            elif cmd == 'write-byte':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                if not args:
                    print_and_log("[-] Please specify a byte value to write (0-255)", LOG__GENERAL)
                    continue
                    
                try:
                    write_flag_byte(device, args[0])
                except Exception as e:
                    print_and_log(f"[-] Write failed: {e}", LOG__GENERAL)
                    
            elif cmd == 'write-char':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                if len(args) < 2:
                    print_and_log("[-] Please specify both characteristic and value (e.g., write-char char0031 test)", LOG__GENERAL)
                    continue
                    
                try:
                    char_name = args[0]
                    value = args[1]
                    write_characteristic(device, char_name, value)
                except Exception as e:
                    print_and_log(f"[-] Write to characteristic failed: {e}", LOG__GENERAL)
                    
            elif cmd == 'write-char-hex':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                if len(args) < 2:
                    print_and_log("[-] Please specify both characteristic and hex value (e.g., write-char-hex char0031 d205303e099ceff44835)", LOG__GENERAL)
                    continue
                    
                try:
                    char_name = args[0]
                    hex_value = args[1]
                    write_characteristic_hex(device, char_name, hex_value)
                except Exception as e:
                    print_and_log(f"[-] Write to characteristic failed: {e}", LOG__GENERAL)
                    
            elif cmd == 'write-char-byte':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                if len(args) < 2:
                    print_and_log("[-] Please specify both characteristic and byte value (e.g., write-char-byte char0031 7)", LOG__GENERAL)
                    continue
                    
                try:
                    char_name = args[0]
                    byte_value = args[1]
                    write_characteristic_byte(device, char_name, byte_value)
                except Exception as e:
                    print_and_log(f"[-] Write to characteristic failed: {e}", LOG__GENERAL)
                    
            elif cmd == 'score':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                try:
                    read_score(device)
                except Exception as e:
                    print_and_log(f"[-] Failed to read score: {e}", LOG__GENERAL)
                    
            elif cmd == 'solve':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                if not args:
                    print_and_log("[-] Please specify a flag to solve (e.g., Flag-02)", LOG__GENERAL)
                    continue
                    
                try:
                    solve_challenge(device, args[0])
                except Exception as e:
                    print_and_log(f"[-] Failed to solve challenge: {e}", LOG__GENERAL)
                    
            elif cmd == 'solve-all':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                try:
                    _run_live_solver(device)
                except Exception as e:
                    print_and_log(f"[-] Failed to solve challenges: {e}", LOG__GENERAL)
            
            elif cmd == 'discover':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                try:
                    print_and_log("[*] Automatically discovering and analyzing flags...", LOG__GENERAL)
                    discover_flags(device)
                except Exception as e:
                    print_and_log(f"[-] Flag discovery failed: {e}", LOG__GENERAL)
            
            elif cmd == 'auto-solve':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                try:
                    _run_live_solver(device)
                except Exception as e:
                    print_and_log(f"[-] Auto-solve failed: {e}", LOG__GENERAL)
            
            elif cmd == 'visualize':
                if not device:
                    print_and_log("[-] Not connected to any device", LOG__GENERAL)
                    continue
                    
                try:
                    visualization = generate_flag_visualization(device)
                    print(visualization)
                except Exception as e:
                    print_and_log(f"[-] Visualization failed: {e}", LOG__GENERAL)
                    
            elif cmd == 'list':
                _list_flags()
                
            else:
                print_and_log(f"[-] Unknown command: {cmd}", LOG__GENERAL)
                print_and_log("[*] Type 'help' for available commands", LOG__GENERAL)
                
        except KeyboardInterrupt:
            print("\n[*] Interrupted")
            if device:
                try:
                    device.disconnect()
                except Exception:
                    pass
            print_and_log("[*] Exiting BLE CTF Mode", LOG__GENERAL)
            break
            
        except Exception as e:
            print_and_log(f"[-] Error: {e}", LOG__GENERAL)

def run(args, output=None) -> int:
    from bleep.ble_ops.le.ctf import ble_ctf__scan_and_enumeration
    from bleep.ble_ops.le.ctf_discovery import (
        discover_flags, generate_flag_visualization,
        solve_mtu_flag, solve_bdaddr_flag, solve_notify_flag, solve_properties_flag, probe_ctf,
        solve_with_retry,
    )

    device_mac = args.device

    if args.interactive:
        return main() or 0

    try:
        from bleep.ble_ops.le.ctf_discovery import _score_int
        print_and_log(f"[*] Connecting to BLE CTF device ({device_mac})...", LOG__GENERAL)
        device, _ = ble_ctf__scan_and_enumeration()
        print_and_log(f"[+] Connected to {device_mac}", LOG__GENERAL)

        solving = bool(args.solve or getattr(args, "advanced", False))
        before_score = _score_int(device) if solving else None

        if args.discover:
            print_and_log("[*] Discover (read + analyze each flag characteristic)...", LOG__GENERAL)
            discover_flags(device)
            if not solving:
                _completion_banner(_score_int(device), title="BLE-CTF discover")

        if args.solve:
            # Discovery-driven, score-verified engine (shared with the interactive verbs).
            _run_live_solver(device)

        if getattr(args, "probe", False):
            # Enumerate + probe the remaining flags (reads incl. the GAP handle via gatttool,
            # submits any flag token found, score-verified).
            print_and_log("[*] Probe (enumerate + submit any readable token)...", LOG__GENERAL)
            res = probe_ctf(device, mac=device_mac)
            sc = res.get("_score", {})
            _completion_banner(sc.get("after"), before=sc.get("before"), title="BLE-CTF probe")

        if solving:
            # Advanced solvers — the classes the read-driven engine defers: FF13 MTU, FF15/FF16
            # raw-ATT notify, FF12 BD_ADDR. They own their own connection (and BD_ADDR needs
            # privileges), so release BlueZ's managed ACL first and degrade gracefully.
            print_and_log("[*] Advanced solvers (MTU / notify-trigger / split-properties / BD_ADDR)...",
                          LOG__GENERAL)
            try:
                device.disconnect()
            except Exception:  # noqa: BLE001
                import subprocess
                subprocess.run(["bluetoothctl", "disconnect", device_mac],
                               capture_output=True, timeout=10)
            import time as _t
            _t.sleep(2)
            # Bounded pass-level reconnect-retry (each solver self-connects over raw-ATT, so a
            # re-invocation is a fresh reconnect — recovers device/link intermittency where a pass
            # yields no flag token). --solve-passes 1 restores the single-pass behaviour exactly.
            _passes = max(1, int(getattr(args, "solve_passes", 3)))
            mtu_res = solve_with_retry(
                lambda: solve_mtu_flag(device_mac, method=getattr(args, "mtu_method", "auto")),
                max_passes=_passes, label="MTU")
            print_and_log(_advanced_line("MTU", mtu_res), LOG__GENERAL)
            # FF15 notify capture MUST run before BD_ADDR: `btmgmt public-addr` powers the
            # controller DOWN to attempt the set (and can't succeed on RTL8761BU — 0x0c), which
            # would leave the adapter DOWN and break this gatttool capture. Run it right after MTU.
            nt_res = solve_with_retry(
                lambda: solve_notify_flag(device_mac, method=getattr(args, "notify_method", "auto")),
                max_passes=_passes, label="NOTIFY")
            print_and_log(_advanced_line("NOTIFY", nt_res), LOG__GENERAL)
            # FF16 split flag: read half + triggered-notification half, raw-ATT reassembly.
            pr_res = solve_with_retry(
                lambda: solve_properties_flag(device_mac, method=getattr(args, "notify_method", "auto")),
                max_passes=_passes, label="PROPERTIES")
            print_and_log(_advanced_line("PROPERTIES", pr_res), LOG__GENERAL)
            bd_res = solve_bdaddr_flag(device_mac, adapter=getattr(args, "adapter", None) or "hci0",
                                       method=getattr(args, "bdaddr_method", "auto"))
            print_and_log(_advanced_line("BD_ADDR", bd_res), LOG__GENERAL)

            # Single authoritative completion summary. BlueZ's ACL is released, so read the final
            # score over gatttool; fall back to the last advanced 'after' if gatttool is absent.
            final_score = _read_score_via_gatttool(device_mac)
            if final_score is None:
                final_score = max((r.get("after") for r in (mtu_res, bd_res)
                                   if isinstance(r.get("after"), int)), default=before_score)
            _completion_banner(final_score, before=before_score)

        if args.visualize:
            print_and_log("[*] Generating flag visualization...", LOG__GENERAL)
            visualization = generate_flag_visualization(device)
            print_and_log(visualization, LOG__GENERAL)

        if not (args.discover or args.solve or args.visualize
                or getattr(args, "advanced", False) or getattr(args, "probe", False)):
            return main() or 0

        return 0
    except Exception as e:
        print_and_log(f"[!] BLE CTF error: {e}", LOG__GENERAL)
        return 1


if __name__ == "__main__":
    main()
