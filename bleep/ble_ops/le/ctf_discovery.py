#!/usr/bin/env python3
"""BLE CTF Flag Discovery Patterns

This module provides automated discovery patterns for BLE CTF flags and challenges.
It includes pattern matching, decoding, and automated solving strategies for common
flag formats and challenge types.
"""

import re
import base64
import hashlib
import binascii
import time
from typing import Dict, List, Tuple, Optional, Any, Union, Pattern, Callable

from bleep.core.log import print_and_log, LOG__GENERAL, LOG__DEBUG
from bleep.ble_ops.le.att_notify import triggered_notify_capture
from bleep.ble_ops.le.ctf import (
    BLE_CTF__CHARACTERISTIC_FLAGS,
    ble_ctf__read_characteristic,
    ble_ctf__write_flag
)

# -----------------------------------------------------------------------------
# Flag Discovery Patterns
# -----------------------------------------------------------------------------

# Common flag formats
FLAG_PATTERNS = [
    # Standard CTF flag formats
    re.compile(r"flag\{([^}]+)\}", re.IGNORECASE),
    re.compile(r"ctf\{([^}]+)\}", re.IGNORECASE),
    re.compile(r"key\{([^}]+)\}", re.IGNORECASE),
    re.compile(r"flag:[ ]?([A-Za-z0-9_\-]+)", re.IGNORECASE),
    re.compile(r"the flag is:? ([A-Za-z0-9_\-]+)", re.IGNORECASE),
    re.compile(r"the flag is ([A-Za-z0-9_\-]+)", re.IGNORECASE),
    
    # Hex patterns
    re.compile(r"([0-9a-fA-F]{8,})"),
    
    # Base64 patterns (look for standard base64 strings)
    re.compile(r"([A-Za-z0-9+/]{4,}={0,2})"),
    
    # Instructions with embedded flags
    re.compile(r"write the hex value (0x[0-9a-fA-F]+)", re.IGNORECASE),
    re.compile(r"write the value ['\"](.*?)['\"]", re.IGNORECASE),
    re.compile(r"write ([0-9]+)", re.IGNORECASE),
    
    # MD5 hash instructions
    re.compile(r"md5 of ([^)]+)", re.IGNORECASE),
]

# -----------------------------------------------------------------------------
# Challenge Type Detection
# -----------------------------------------------------------------------------

class ChallengeType:
    """Types of BLE CTF challenges"""
    DIRECT_READ = "direct_read"
    HEX_TO_ASCII = "hex_to_ascii"
    ASCII_TO_HEX = "ascii_to_hex"
    NOTIFICATION = "notification"
    SPECIFIC_VALUE = "specific_value"
    HANDLE_LOOKUP = "handle_lookup"
    PASSWORD_PROTECTED = "password_protected"
    MD5_HASH = "md5_hash"
    UNKNOWN = "unknown"

def detect_challenge_type(value: str) -> Tuple[str, Optional[str]]:
    """
    Detect the type of challenge based on the characteristic value.
    
    Parameters
    ----------
    value : str
        The value read from the characteristic
        
    Returns
    -------
    Tuple[str, Optional[str]]
        A tuple containing (challenge_type, extracted_value)
    """
    # Check for MD5 hash instructions
    if "MD5 of" in value:
        if "Device Name" in value:
            return ChallengeType.MD5_HASH, "BLECTF"
        
        # Extract handle from MD5 instruction
        match = re.search(r"MD5 of handle 0x([0-9a-fA-F]+)", value)
        if match:
            handle_hex = match.group(1)
            handle_int = int(handle_hex, 16)
            return ChallengeType.MD5_HASH, str(handle_int)
            
        # Generic MD5 instruction
        match = re.search(r"MD5 of ([^)]+)", value)
        if match:
            return ChallengeType.MD5_HASH, match.group(1)
    
    # Check for handle lookup instructions
    if "handle" in value.lower():
        match = re.search(r"handle 0x([0-9a-fA-F]+)", value)
        if match:
            return ChallengeType.HANDLE_LOOKUP, match.group(1)
    
    # Check for specific value instructions
    if "write the hex value" in value.lower():
        match = re.search(r"write the hex value (0x[0-9a-fA-F]+)", value, re.IGNORECASE)
        if match:
            return ChallengeType.SPECIFIC_VALUE, match.group(1)
            
    if "write the value" in value.lower() or "write the ascii value" in value.lower():
        match = re.search(r"write the (?:ascii )?value ['\"](.*?)['\"]", value, re.IGNORECASE)
        if match:
            return ChallengeType.SPECIFIC_VALUE, match.group(1)
            
    # Special case for "Write anything here"
    if "write anything here" in value.lower():
        return ChallengeType.SPECIFIC_VALUE, "anything"
    
    # Check if value is likely hex encoded
    if re.match(r"^[0-9a-fA-F]+$", value) and len(value) % 2 == 0:
        try:
            ascii_value = bytes.fromhex(value).decode('ascii')
            if all(32 <= ord(c) < 127 for c in ascii_value):  # Printable ASCII
                return ChallengeType.HEX_TO_ASCII, ascii_value
        except (ValueError, UnicodeDecodeError):
            pass
    
    # Check for standard flag patterns
    for pattern in FLAG_PATTERNS:
        match = pattern.search(value)
        if match:
            return ChallengeType.DIRECT_READ, match.group(1)
    
    # If no specific pattern is detected
    return ChallengeType.UNKNOWN, None

# -----------------------------------------------------------------------------
# Flag Processing Functions
# -----------------------------------------------------------------------------

def process_flag(value: str) -> List[Dict[str, Any]]:
    """
    Process a flag value and return potential solutions.
    
    Parameters
    ----------
    value : str
        The value read from the characteristic
        
    Returns
    -------
    List[Dict[str, Any]]
        A list of potential solutions, each with:
        - type: The type of solution
        - value: The processed value
        - confidence: A confidence score (0-100)
        - description: A description of the solution
    """
    solutions = []
    
    # Detect challenge type
    challenge_type, extracted = detect_challenge_type(value)
    
    # Process based on challenge type
    if challenge_type == ChallengeType.DIRECT_READ and extracted:
        solutions.append({
            "type": "direct",
            "value": extracted,
            "confidence": 90,
            "description": "Direct flag extraction"
        })
    
    elif challenge_type == ChallengeType.HEX_TO_ASCII and extracted:
        solutions.append({
            "type": "hex_to_ascii",
            "value": extracted,
            "confidence": 85,
            "description": "Hex string converted to ASCII"
        })
    
    elif challenge_type == ChallengeType.MD5_HASH and extracted:
        md5_hash = hashlib.md5(extracted.encode()).hexdigest()
        solutions.append({
            "type": "md5_hash",
            "value": md5_hash,
            "confidence": 95,
            "description": f"MD5 hash of '{extracted}'"
        })
    
    elif challenge_type == ChallengeType.HANDLE_LOOKUP and extracted:
        solutions.append({
            "type": "handle_lookup",
            "value": extracted,
            "confidence": 80,
            "description": f"Handle lookup required: 0x{extracted}"
        })
    
    elif challenge_type == ChallengeType.SPECIFIC_VALUE and extracted:
        if extracted.startswith("0x"):
            try:
                # Convert hex string to integer
                int_value = int(extracted, 16)
                solutions.append({
                    "type": "specific_value",
                    "value": int_value,
                    "confidence": 90,
                    "description": f"Write specific hex value: {extracted}"
                })
            except ValueError:
                pass
        else:
            solutions.append({
                "type": "specific_value",
                "value": extracted,
                "confidence": 90,
                "description": f"Write specific value: '{extracted}'"
            })
    
    # Try additional processing methods for unknown types
    if challenge_type == ChallengeType.UNKNOWN or not solutions:
        # Try base64 decoding
        try:
            # Check if the value could be base64 encoded
            if re.match(r"^[A-Za-z0-9+/]+={0,2}$", value):
                decoded = base64.b64decode(value).decode('utf-8')
                if all(32 <= ord(c) < 127 for c in decoded):  # Printable ASCII
                    solutions.append({
                        "type": "base64",
                        "value": decoded,
                        "confidence": 70,
                        "description": "Base64 decoded value"
                    })
        except (binascii.Error, UnicodeDecodeError):
            pass
        
        # Try ASCII value directly
        if all(32 <= ord(c) < 127 for c in value):  # Printable ASCII
            solutions.append({
                "type": "ascii",
                "value": value,
                "confidence": 60,
                "description": "Raw ASCII value"
            })
        
        # Try hex value directly
        if re.match(r"^[0-9a-fA-F]+$", value):
            solutions.append({
                "type": "hex_raw",
                "value": value,
                "confidence": 50,
                "description": "Raw hex string"
            })
    
    return solutions

# -----------------------------------------------------------------------------
# Automated Flag Discovery
# -----------------------------------------------------------------------------

def discover_flags(device: Any) -> Dict[str, List[Dict[str, Any]]]:
    """
    Automatically discover and process flags from a BLE CTF device.
    
    Parameters
    ----------
    device : Any
        The connected BLE device
        
    Returns
    -------
    Dict[str, List[Dict[str, Any]]]
        A dictionary mapping flag names to lists of potential solutions
    """
    results = {}
    
    # Read each flag characteristic
    for flag_name, char_name in BLE_CTF__CHARACTERISTIC_FLAGS.items():
        # Skip special flags
        if flag_name in ["Flag-01", "Flag-Score", "Flag-Write"]:
            continue
            
        try:
            print_and_log(f"[*] Reading {flag_name} ({char_name})...", LOG__GENERAL)
            value = ble_ctf__read_characteristic(char_name, device)
            
            if isinstance(value, bytes):
                try:
                    value = value.decode('utf-8')
                except UnicodeDecodeError:
                    value = value.hex()
            
            print_and_log(f"[+] {flag_name} value: {value}", LOG__GENERAL)
            
            # Process the flag value
            solutions = process_flag(value)
            if solutions:
                results[flag_name] = solutions
                
                # Log the best solution
                best = max(solutions, key=lambda x: x["confidence"])
                print_and_log(f"[+] {flag_name} likely solution: {best['description']} -> {best['value']}", LOG__GENERAL)
            else:
                print_and_log(f"[-] No solution found for {flag_name}", LOG__GENERAL)
                results[flag_name] = [{
                    "type": "unknown",
                    "value": value,
                    "confidence": 0,
                    "description": "No solution found"
                }]
        except Exception as e:
            print_and_log(f"[-] Error reading {flag_name}: {e}", LOG__GENERAL)
            results[flag_name] = [{
                "type": "error",
                "value": str(e),
                "confidence": 0,
                "description": f"Error: {e}"
            }]
    
    return results

def auto_solve_flags(device: Any) -> Dict[str, bool]:
    """
    Automatically attempt to solve all flags on a BLE CTF device.
    
    Parameters
    ----------
    device : Any
        The connected BLE device
        
    Returns
    -------
    Dict[str, bool]
        A dictionary mapping flag names to solve status (True if solved)
    """
    results = {}
    
    # Parse score format to extract number
    def parse_score(score_text):
        match = re.search(r"Score:(\d+)\s*/\s*(\d+)", score_text)
        if match:
            return int(match.group(1)), int(match.group(2))
        return 0, 0  # Default if parsing fails
    
    # Get initial score
    try:
        score_char = BLE_CTF__CHARACTERISTIC_FLAGS["Flag-Score"]
        initial_score_text = ble_ctf__read_characteristic(score_char, device)
        initial_score, total_flags = parse_score(initial_score_text)
        print_and_log(f"[*] Initial score: {initial_score_text} ({initial_score}/{total_flags})", LOG__GENERAL)
    except Exception as e:
        print_and_log(f"[-] Failed to read initial score: {e}", LOG__GENERAL)
        initial_score_text = "Unknown"
        initial_score, total_flags = 0, 0
    
    # Discover flags and potential solutions
    flag_solutions = discover_flags(device)
    
    # Try to solve each flag
    for flag_name, solutions in flag_solutions.items():
        print_and_log(f"\n[*] Attempting to solve {flag_name}...", LOG__GENERAL)
        
        if not solutions or solutions[0]["type"] == "error":
            print_and_log(f"[-] No valid solutions for {flag_name}", LOG__GENERAL)
            results[flag_name] = False
            continue
        
        # Get the highest confidence solution
        best_solution = max(solutions, key=lambda x: x["confidence"])
        
        try:
            # Handle special cases
            if best_solution["type"] == "handle_lookup":
                # Need to read from a specific handle first
                handle_hex = best_solution["value"]
                handle_int = int(handle_hex, 16)
                handle_char = f"char{handle_hex}"
                
                print_and_log(f"[*] Looking up handle 0x{handle_hex}...", LOG__GENERAL)
                try:
                    handle_value = ble_ctf__read_characteristic(handle_char, device)
                    print_and_log(f"[+] Handle value: {handle_value}", LOG__GENERAL)
                    
                    # Process the handle value
                    handle_solutions = process_flag(handle_value)
                    if handle_solutions:
                        best_handle_solution = max(handle_solutions, key=lambda x: x["confidence"])
                        value_to_write = best_handle_solution["value"]
                    else:
                        value_to_write = handle_value
                except Exception as e:
                    print_and_log(f"[-] Failed to read handle: {e}", LOG__GENERAL)
                    results[flag_name] = False
                    continue
            elif best_solution["type"] == "specific_value":
                # Use the exact value for specific value types
                value_to_write = best_solution["value"]
                if value_to_write == "anything":
                    # For "Write anything here", use a specific value
                    value_to_write = "BLEEP_SOLVED"
            else:
                value_to_write = best_solution["value"]
            
            # Read score before attempting solution
            try:
                before_score_text = ble_ctf__read_characteristic(score_char, device)
                before_score, _ = parse_score(before_score_text)
            except Exception:
                before_score = initial_score
            
            # Write the solution to Flag-Write
            print_and_log(f"[*] Writing solution: {value_to_write}", LOG__GENERAL)
            
            # Try to determine if this is a hex value that should be written as bytes
            if isinstance(value_to_write, str) and re.match(r'^[0-9a-fA-F]+$', value_to_write) and len(value_to_write) % 2 == 0:
                try:
                    # Try to write as raw bytes
                    byte_value = bytes.fromhex(value_to_write)
                    print_and_log(f"[*] Writing as raw bytes (hex): {len(byte_value)} bytes", LOG__GENERAL)
                    ble_ctf__write_flag(byte_value, device)
                except (ValueError, TypeError):
                    # Fall back to string if conversion fails
                    print_and_log("[*] Writing as string (conversion to bytes failed)", LOG__GENERAL)
                    ble_ctf__write_flag(value_to_write, device)
            else:
                # Write as normal value
                ble_ctf__write_flag(value_to_write, device)
                
            print_and_log(f"[+] Solution submitted for {flag_name}", LOG__GENERAL)
            
            # Wait a moment for the device to process
            time.sleep(0.5)
            
            # Check if score increased to verify solution
            try:
                after_score_text = ble_ctf__read_characteristic(score_char, device)
                after_score, _ = parse_score(after_score_text)
                
                if after_score > before_score:
                    print_and_log(f"[+] Solution VERIFIED for {flag_name} - Score increased!", LOG__GENERAL)
                    results[flag_name] = True
                else:
                    print_and_log(f"[-] Solution FAILED for {flag_name} - Score unchanged", LOG__GENERAL)
                    results[flag_name] = False
                    
                    # Try alternative solutions if available
                    if len(solutions) > 1:
                        print_and_log(f"[*] Trying alternative solution for {flag_name}...", LOG__GENERAL)
                        # Sort solutions by confidence, skip the first (already tried)
                        alt_solutions = sorted(solutions, key=lambda x: x["confidence"], reverse=True)[1:]
                        
                        for alt_solution in alt_solutions:
                            alt_value = alt_solution["value"]
                            print_and_log(f"[*] Trying alternative: {alt_value}", LOG__GENERAL)
                            
                            # Try to determine if this is a hex value that should be written as bytes
                            if isinstance(alt_value, str) and re.match(r'^[0-9a-fA-F]+$', alt_value) and len(alt_value) % 2 == 0:
                                try:
                                    # Try to write as raw bytes
                                    byte_value = bytes.fromhex(alt_value)
                                    print_and_log(f"[*] Writing as raw bytes (hex): {len(byte_value)} bytes", LOG__GENERAL)
                                    ble_ctf__write_flag(byte_value, device)
                                except (ValueError, TypeError):
                                    # Fall back to string if conversion fails
                                    print_and_log("[*] Writing as string (conversion to bytes failed)", LOG__GENERAL)
                                    ble_ctf__write_flag(alt_value, device)
                            else:
                                # Write as normal value
                                ble_ctf__write_flag(alt_value, device)
                            
                            # Wait a moment for the device to process
                            time.sleep(0.5)
                            
                            # Check if score increased
                            try:
                                new_score_text = ble_ctf__read_characteristic(score_char, device)
                                new_score, _ = parse_score(new_score_text)
                                
                                if new_score > after_score:
                                    print_and_log(f"[+] Alternative solution VERIFIED for {flag_name}!", LOG__GENERAL)
                                    results[flag_name] = True
                                    break
                            except Exception as _rx:
                                print_and_log(
                                    f"[ctf] flag-read attempt for {flag_name} failed "
                                    f"(trying next candidate): {_rx}", LOG__DEBUG)
            except Exception as e:
                print_and_log(f"[-] Failed to verify solution: {e}", LOG__GENERAL)
                results[flag_name] = False
            
        except Exception as e:
            print_and_log(f"[-] Failed to solve {flag_name}: {e}", LOG__GENERAL)
            results[flag_name] = False
    
    # Get final score
    try:
        final_score_text = ble_ctf__read_characteristic(score_char, device)
        final_score, _ = parse_score(final_score_text)
        print_and_log(f"[*] Final score: {final_score_text}", LOG__GENERAL)
    except Exception as e:
        print_and_log(f"[-] Failed to read final score: {e}", LOG__GENERAL)
        final_score_text = "Unknown"
        final_score = 0
    
    # Summary
    print_and_log("\n[*] --- Challenge Summary ---", LOG__GENERAL)
    solved = sum(1 for status in results.values() if status)
    total = len(results)
    print_and_log(f"[*] Attempted {total} challenges, solved {solved}", LOG__GENERAL)
    print_and_log(f"[*] Initial score: {initial_score_text}", LOG__GENERAL)
    print_and_log(f"[*] Final score: {final_score_text}", LOG__GENERAL)
    print_and_log(f"[*] Score improvement: {final_score - initial_score} points", LOG__GENERAL)
    
    for flag_name, status in results.items():
        status_str = "✓" if status else "✗"
        solutions = flag_solutions.get(flag_name, [])
        description = solutions[0]["description"] if solutions else "Unknown"
        print_and_log(f"[*] {status_str} {flag_name}: {description}", LOG__GENERAL)
    
    return results

# -----------------------------------------------------------------------------
# Flag Visualization
# -----------------------------------------------------------------------------

def generate_flag_visualization(device: Any) -> str:
    """
    Generate a visual representation of the BLE CTF device's flags and their status.
    
    Parameters
    ----------
    device : Any
        The connected BLE device
        
    Returns
    -------
    str
        A string containing the visualization
    """
    # Read the current score
    try:
        score_char = BLE_CTF__CHARACTERISTIC_FLAGS["Flag-Score"]
        score = ble_ctf__read_characteristic(score_char, device)
    except Exception:
        score = "Unknown"
    
    # Discover flags and solutions
    flag_solutions = discover_flags(device)
    
    # Parse the score. The raw characteristic value already contains "Score:..." (and may carry a
    # space, e.g. "Score: 0/20"), so match "N/M" directly and build a clean display — otherwise the
    # header double-prints the prefix ("Score: Score:19/20").
    solved_count = 0
    score_display = str(score)
    try:
        match = re.search(r"(\d+)\s*/\s*(\d+)", str(score))
        if match:
            solved_count = int(match.group(1))
            score_display = f"{match.group(1)}/{match.group(2)}"
    except Exception:
        pass

    # Generate the visualization
    lines = []
    lines.append("┌─" + "─" * 60 + "┐")
    lines.append(f"│ BLE CTF Flag Status                 Score: {score_display:<15} │")
    lines.append("├─" + "─" * 60 + "┤")
    
    # Add header
    lines.append("│ Flag     │ Status  │ Confidence │ Solution                     │")
    lines.append("├─" + "─" * 60 + "┤")
    
    # Add each flag
    for flag_name, solutions in sorted(flag_solutions.items()):
        if solutions:
            best = max(solutions, key=lambda x: x["confidence"])
            # Show a checkmark if we have a solution, but add a note if score is 0
            status = "✓" if best["confidence"] >= 70 else "?"
            if solved_count == 0 and status == "✓":
                status = "✓*"  # Add asterisk to indicate "solution found but not verified"
            confidence = f"{best['confidence']}%" if best["confidence"] > 0 else "N/A"
            solution = str(best["value"])
            if len(solution) > 25:
                solution = solution[:22] + "..."
        else:
            status = "✗"
            confidence = "N/A"
            solution = "Unknown"
        
        lines.append(f"│ {flag_name:<8} │ {status:<7} │ {confidence:<10} │ {solution:<27} │")
    
    lines.append("└─" + "─" * 60 + "┘")
    
    # Add a note if we're showing solutions but score is 0
    if solved_count == 0 and any("✓*" in line for line in lines):
        lines.append("")
        lines.append("* Solutions found but not verified (score is 0)")
    
    return "\n".join(lines)


# ===========================================================================
# Phase 2a — discovery-driven, score-verified solver
# ===========================================================================
#
# The previous auto-solver hardcoded a flag-number -> value map and reported
# success from a local condition, so it scored 0/20 on the live device even
# when it "found" flags (and the flag SUBMISSION corrupted hex-looking flags via
# bytes.fromhex — fixed in ble_ctf__write_flag). This engine instead reads each
# challenge characteristic's LIVE hint, acts on it with the correct mechanic,
# submits the flag as ASCII, and confirms success by a before/after SCORE delta.

from bleep.ble_ops.le.ctf import (
    ble_ctf__write_characteristic,
    ble_ctf__start_notify,
    ble_ctf__stop_notify,
)

# Readable challenge characteristics of the live BLECTF, by BlueZ handle label.
_CHALLENGE_CHARS = [
    "char002d", "char002f", "char0031", "char0033", "char0035", "char0037",
    "char003b", "char003d", "char003f", "char0041", "char0043", "char0045",
    "char0047", "char0049", "char004b", "char004d", "char004f", "char0051",
    "char0053", "char0055", "char0015",
]

# A submittable flag token: a hex string of flag length (20) or md5 length (32).
_FLAG_SUBMIT_RX = re.compile(r"^[0-9a-f]{16,40}$", re.IGNORECASE)

# ---------------------------------------------------------------------------
# Outcome-driven retry backstop for timing-flaky GATT-phase flags
# ---------------------------------------------------------------------------
# Two challenges solve over BlueZ but not on *every* run:
#   * FF14 / char004f (Flag-17, "Write+resp 'hello'" → reads md5("")): after the
#     with-response write the characteristic value updates a beat later, so an
#     immediate re-read can return the stale *hint* (status ``no_flag``) — observed
#     live: three tight re-reads in one connection all returned the hint, yet a
#     fresh connection read the token first try.
#   * FF0F / char0045 (Flag-13, "multi notifications"): one capture window may not
#     assemble every notification fragment.
# The correct backstop is *outcome-driven*, not acquisition-driven: re-run the WHOLE
# mechanic (fresh write/capture + submit) for the flaky char until the score
# actually moves. Acquisition-only retry was insufficient — FF14's re-read kept
# returning the hint, and FF13's token *did* score but the immediate score re-read
# raced (mis-reported ``submitted_no_delta``; fixed by :func:`_score_after_submit`).
# Scoped to these chars only; every other char keeps single-attempt behaviour.
_RETRY_BACKSTOP_CHARS = frozenset({"char004f", "char0045"})
_BACKSTOP_ATTEMPTS = 4          # total attempts for a flaky char (incl. the first)
_BACKSTOP_DELAY_S = 0.8         # pause between whole-mechanic re-runs
_BACKSTOP_SETTLE_S = 1.0        # GLib pump: let the device update its value / score
# Only re-run when the first attempt failed to *land a scoring token*. A
# ``submitted_no_delta`` means a valid token was already submitted (already-solved
# or a score race that _score_after_submit handles) — re-running cannot help and
# would needlessly repeat an expensive capture, so it is NOT retried.
_BACKSTOP_RETRY_STATUSES = frozenset({"no_flag", "read_error", "submit_error", "error"})


def _score_after_submit(device, before: Optional[int]) -> Optional[int]:
    """Read the score after a submit, tolerating the device's brief update lag.

    The ESP32 can report the old score on an immediate read right after a flag is
    accepted, so a flag that *did* score would be mis-marked ``submitted_no_delta``.
    If the first read shows no gain over ``before``, pump GLib once and re-read, and
    keep the higher of the two. Never lowers the reading (no false positives)."""
    after = _score_int(device)
    if before is not None and (after is None or after <= before):
        _pump_glib(_BACKSTOP_SETTLE_S)
        after2 = _score_int(device)
        if after2 is not None and (after is None or after2 > after):
            return after2
    return after


def _score_int(device) -> Optional[int]:
    """Read the CTF score characteristic and return the solved-flag count."""
    try:
        txt = ble_ctf__read_characteristic(
            BLE_CTF__CHARACTERISTIC_FLAGS["Flag-Score"], device)
    except Exception:
        return None
    m = re.search(r"Score:\s*(\d+)\s*/\s*\d+", str(txt))
    return int(m.group(1)) if m else None


def _pump_glib(duration_s: float) -> None:
    """Run a bounded GLib main loop so BlueZ notification/indication signals are
    dispatched into the registered callbacks. Falls back to a passive sleep."""
    try:
        from gi.repository import GLib
        loop = GLib.MainLoop()
        GLib.timeout_add_seconds(int(max(1, round(duration_s))), loop.quit)
        loop.run()
    except Exception:  # noqa: BLE001
        time.sleep(duration_s)


def _as_ascii(payload) -> str:
    try:
        return bytes(payload).decode("ascii", "ignore")
    except Exception:  # noqa: BLE001
        return str(payload)


def _clean_hex(payload) -> Optional[str]:
    """Return *payload* as a clean lowercase hex token, or ``None`` if it is not pure hex.

    The device pads some notification chunks with a trailing ``0x00`` trigger-echo (and the
    anchored flag regex / pure-hex filter would otherwise reject the whole chunk), so strip
    surrounding NULs and whitespace first. Only chunks that are *entirely* hex after that are
    accepted — the hint echo and decoys ("U no want this msg") contain non-hex characters and
    are correctly skipped.
    """
    s = _as_ascii(payload).strip().strip("\x00").strip().lower()
    return s if s and re.fullmatch(r"[0-9a-f]+", s) else None


_CAPTURE_SLICE_S = 2.0   # pump granularity for incremental capture with early-exit


def _extract_flag(captured: List[bytes]) -> Optional[str]:
    """Reconstruct a flag token from captured notification payloads.

    (1) A single notification that is itself a full flag token; else (2) concatenate the
    pure-hex chunks of a *split* flag (each chunk re-emitted by the device), collapsing
    consecutive repeats, and find a 20-char flag. The hint echo and decoys carry non-hex
    characters and are skipped by :func:`_clean_hex`.
    """
    for payload in captured:
        h = _clean_hex(payload)
        if h and _FLAG_SUBMIT_RX.match(h):
            return h
    hexes = [h for h in (_clean_hex(p) for p in captured) if h]
    deduped: List[str] = []
    for h in hexes:
        if not deduped or deduped[-1] != h:
            deduped.append(h)
    m = re.search(r"[0-9a-f]{20}", "".join(deduped))
    return m.group(0) if m else None


def _capture_flag(device, subscribe_char: str, trigger_char: str,
                  duration_s: float = 12.0) -> Optional[str]:
    """Phase 2b: subscribe to notifications/indications on *subscribe_char*, trigger by
    writing to *trigger_char*, and return the flag token reconstructed from the captured
    payloads (:func:`_extract_flag`). BlueZ delivers both notify and indicate through the
    same signal, so one path covers both.

    Triggers **once**, then pumps in :data:`_CAPTURE_SLICE_S` slices and **stops as soon as a
    flag is reconstructable**, so single-notification flags return almost immediately while a
    *split* flag (e.g. FF16 "so many properties": ``07e4a0cc48`` then ``fbb966958f``, emitted
    over several seconds) gets the full budget for its second half to arrive. The trigger is
    sent only once — re-triggering mid-capture can restart the device's emission at the first
    chunk and starve the second half.
    """
    captured: List[bytes] = []

    def _cb(value, *_a):
        try:
            captured.append(bytes(value))
        except Exception:  # noqa: BLE001
            captured.append(value)

    try:
        ble_ctf__start_notify(subscribe_char, _cb, device)
    except Exception:  # noqa: BLE001
        return None
    try:
        try:
            ble_ctf__write_characteristic(trigger_char, b"\x01", device)
        except Exception as exc:  # noqa: BLE001
            print_and_log(
                f"[ctf] trigger-characteristic write failed "
                f"(score may not advance): {exc}", LOG__DEBUG)
        waited = 0.0
        while waited < duration_s:
            _pump_glib(_CAPTURE_SLICE_S)
            waited += _CAPTURE_SLICE_S
            if _extract_flag(captured):
                break
    finally:
        try:
            ble_ctf__stop_notify(subscribe_char, device)
        except Exception:  # noqa: BLE001
            pass

    # Diagnostic: record exactly what the device sent, so a failed extraction can be
    # diagnosed from debug.log without re-instrumenting (CTF multi-notification work).
    for i, p in enumerate(captured):
        print_and_log(f"[capture] {subscribe_char} payload[{i}] hex={bytes(p).hex()} "
                      f"ascii={_as_ascii(p)!r}", LOG__DEBUG)
    return _extract_flag(captured)


def _brute_force_flag(device, char: str) -> Optional[str]:
    """Phase 2c: write each byte 0x00..0xff in-place and re-read — the device
    reveals the flag when the correct value is written."""
    for b in range(256):
        try:
            ble_ctf__write_characteristic(char, bytes([b]), device)
            val = str(ble_ctf__read_characteristic(char, device)).strip()
        except Exception:  # noqa: BLE001
            continue
        if _FLAG_SUBMIT_RX.match(val):
            return val
    return None


def _read_loop_flag(device, char: str, times: int = 1500) -> Optional[str]:
    """Phase 2c: read a characteristic repeatedly — the device reveals the flag
    after enough reads ("Read me 1000 times"). Each read must reach the device
    (not a cached value) for the counter to advance."""
    for _ in range(times):
        try:
            val = str(ble_ctf__read_characteristic(char, device)).strip()
        except Exception:  # noqa: BLE001
            continue
        if _FLAG_SUBMIT_RX.match(val):
            return val
    return None


# CTF value handles (from the live GATT layout) used by the raw/privileged solvers.
_H_SCORE = 0x002A    # FF01 Score value
_H_SUBMIT = 0x002C   # FF02 Flag-Write value
_H_FF12 = 0x004C     # BD_ADDR flag value ("connect with BT MAC …")
_H_FF13 = 0x004E     # MTU flag value ("set your connection MTU to 444")
_H_FF15 = 0x0052     # notify-trigger flag value ("No notifications here! really?") —
                     # advertises no notify flag and has no CCCD; emits on a write-trigger
_H_FF16 = 0x0054     # "So many properties!" flag value — a SPLIT flag: one half is the
                     # characteristic READ value, the other arrives as a triggered notification


def _score_from_att(client) -> Optional[int]:
    try:
        txt = bytes(client.read_handle(_H_SCORE)).decode("ascii", "ignore")
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"Score:\s*(\d+)", txt)
    return int(m.group(1)) if m else None


def _read_flag_with_retry(client, handle: int, *, tries: int = 5, delay: float = 0.5) -> str:
    """Read a flag handle over raw ATT, retrying briefly. A freshly (re)established
    LE connection — e.g. right after an MTU exchange or a BD_ADDR spoof + reconnect —
    can return a stale/empty value on the first read before the peer serves the flag."""
    import time as _t
    flag = ""
    for _ in range(max(1, tries)):
        try:
            flag = bytes(client.read_handle(handle)).decode("ascii", "ignore").strip()
        except Exception:  # noqa: BLE001
            flag = ""
        if _FLAG_SUBMIT_RX.match(flag):
            return flag
        _t.sleep(delay)
    return flag


def solve_mtu_flag(mac: str, *, flag_handle: int = _H_FF13, mtu: int = 444,
                   method: str = "auto") -> dict:
    """FF13 ("set your connection MTU to 444"): negotiate a specific ATT MTU and
    read the flag. Tries the **native** raw-L2CAP ATT client (no privilege) first,
    then the **external** gatttool path. BlueZ must not hold the ACL — the caller
    disconnects it first. ``method``: "auto" | "native" | "gatttool"."""
    # native path
    if method in ("auto", "native"):
        try:
            from bleep.ble_ops.le.att_raw import AttClient
            with AttClient(mac) as c:
                negotiated = c.exchange_mtu(mtu)
                flag = _read_flag_with_retry(c, flag_handle)
                if _FLAG_SUBMIT_RX.match(flag):
                    before = _score_from_att(c)
                    c.write_handle(_H_SUBMIT, flag.encode("ascii"))
                    after = _score_from_att(c)
                    return {"method": "native", "mtu": negotiated, "flag": flag,
                            "before": before, "after": after,
                            "solved": (after or 0) > (before or 0)}
                return {"method": "native", "mtu": negotiated, "flag": None,
                        "solved": False, "detail": "no flag at handle after MTU exchange"}
        except Exception as exc:  # noqa: BLE001
            # The native raw-ATT path needs LE L2CAP CID sockets (Python 3.14+); on 3.12 this
            # raises and we fall through to gatttool. Log it so the real cause is visible
            # rather than a silent fallback (CTF-E / Flag-16).
            print_and_log(f"[mtu] native raw-ATT path unavailable: {exc}", LOG__DEBUG)
            if method == "native":
                return {"method": "native", "solved": False, "detail": str(exc)}
    # external gatttool path: interactive MTU exchange + read, then SUBMIT + verify.
    flag = _mtu_via_gatttool(mac, flag_handle, mtu)
    if flag and _FLAG_SUBMIT_RX.match(flag):
        solved = _submit_flag_via_gatttool(mac, flag)   # True / False / None(unverifiable)
        return {"method": "gatttool", "flag": flag, "solved": bool(solved),
                "detail": ("flag read + submitted (score verified)" if solved
                           else "flag read + submit sent; score unchanged" if solved is False
                           else "flag read + submit sent; score could not be verified")}
    return {"method": "gatttool", "flag": None, "solved": False,
            "detail": "gatttool did not yield a flag"}


def solve_notify_flag(mac: str, *, value_handle: int = _H_FF15, trigger: bytes = b"\x01",
                      timeout: float = 4.0, method: str = "auto") -> dict:
    """FF15 ("No notifications here! really?"): the characteristic advertises **no** notify
    flag and has **no** CCCD, yet emits a Handle Value Notification carrying the flag in
    response to a **write** to its value handle. BlueZ cannot subscribe to it, so capture at
    the raw-ATT layer (write-trigger + passive listen) via :func:`triggered_notify_capture`,
    decode the token, submit, and score-verify. BlueZ must not hold the ACL — the caller
    disconnects first. ``method``: "auto" | "gatttool" | "native" (see att_notify)."""
    cap = triggered_notify_capture(mac, value_handle, trigger=trigger,
                                   timeout=timeout, backend=method,
                                   settle=0.3, retries=2)
    backend = cap.get("backend", method)
    if cap.get("error") and not cap.get("payloads"):
        return {"method": backend, "flag": None, "solved": False, "detail": cap["error"]}
    flag = _extract_flag(cap.get("payloads") or [])
    if not (flag and _FLAG_SUBMIT_RX.match(flag)):
        return {"method": backend, "flag": None, "solved": False,
                "detail": "no flag token in captured notification(s)"}
    solved = _submit_flag_via_gatttool(mac, flag)   # True / False / None(unverifiable)
    return {"method": backend, "flag": flag, "solved": bool(solved),
            "detail": ("flag captured + submitted (score verified)" if solved
                       else "flag captured + submit sent; score unchanged" if solved is False
                       else "flag captured + submit sent; score could not be verified")}


# Flags whose token is a LITERAL given in the challenge description, not read from any
# characteristic. BLE-CTF Flag-1 ("Gimme" / intro) is the 20-char string below, submitted to the
# Flag-Write handle (0x2c) like any other flag. The read-driven engine never produces it (there is
# no char to read it from), so it is submitted here, score-verified. (FF09/char0039 is NOT a flag —
# it is the Flag-8 *write target* "write 0xC9 to handle 58"; Flag-8's token is read from FF08. The
# brute challenge is Flag-9 = FF0A/char003b/0x3c, already handled by the `brute` class +
# `_brute_force_flag`. Confirmed against camercu/jasper/lessonsec writeups 2026-11-02.)
_KNOWN_LITERAL_FLAGS = ["12345678901234567890"]


def solve_literal_flags(device, flags: Optional[List[str]] = None) -> Dict[str, bool]:
    """Submit flags whose token is a **literal** from the challenge description rather than read
    from a characteristic (BLE-CTF Flag-1 = ``12345678901234567890``). Each is submitted only if it
    moves the score (score-verified), so a wrong or already-solved literal is inert. Returns
    ``{flag: solved_bool}``. Runs in the connected phase."""
    out: Dict[str, bool] = {}
    for literal in (flags if flags is not None else _KNOWN_LITERAL_FLAGS):
        before = _score_int(device)
        try:
            ble_ctf__write_flag(literal, device)
        except Exception:  # noqa: BLE001
            out[literal] = False
            continue
        after = _score_int(device)
        out[literal] = bool(before is not None and after is not None and after > before)
    return out


def _read_handle_raw_att(mac: str, handle: int, *, method: str = "auto",
                         addr_type: str = "public") -> Optional[str]:
    """Read a value handle over raw ATT (native ``AttClient`` on Python 3.14+, else gatttool).

    Returns the ASCII-decoded value (NUL/whitespace-stripped), or ``None``. ``method``:
    "auto" | "native" | "gatttool". BlueZ must not hold the ACL — the caller disconnects first."""
    if method in ("auto", "native"):
        try:
            import socket
            from bleep.ble_ops.le.att_raw import AttClient, _BDADDR_LE_PUBLIC
            at = (getattr(socket, "BDADDR_LE_RANDOM", 0x02)
                  if str(addr_type).lower() == "random" else _BDADDR_LE_PUBLIC)
            with AttClient(mac, addr_type=at) as c:
                raw = bytes(c.read_handle(handle))
            val = raw.decode("ascii", "ignore").strip().strip("\x00").strip()
            return val or None
        except Exception as exc:  # noqa: BLE001
            if method == "native":
                print_and_log(f"[properties] native read failed: {exc}", LOG__DEBUG)
                return None
            print_and_log(f"[properties] native read unavailable ({exc}); using gatttool", LOG__DEBUG)
    return _read_handle_via_gatttool(mac, handle)


def solve_properties_flag(mac: str, *, value_handle: int = _H_FF16, trigger: bytes = b"\x01",
                          timeout: float = 4.0, method: str = "auto") -> dict:
    """FF16 ("So many properties!"): the 20-char flag is **split** — one half is the
    characteristic's READ value, the other half arrives as a **notification on a write-trigger**
    (the char exposes many properties incl. an unadvertised notify that BlueZ's StartNotify
    capture handles unreliably). Read the handle AND capture the triggered notification over
    raw-ATT, reassemble the two halves (trying both orders — a wrong order simply yields no
    score delta), and submit. Score-verified. Live-probed 2026-11-02 (Kali/native): read
    ``fbb966958f`` + notification ``07e4a0cc48`` → ``07e4a0cc48fbb966958f``."""
    read_val = _read_handle_raw_att(mac, value_handle, method=method)
    cap = triggered_notify_capture(mac, value_handle, trigger=trigger,
                                   timeout=timeout, backend=method,
                                   settle=0.3, retries=2)
    backend = cap.get("backend", method)
    notif_chunks: List[bytes] = list(cap.get("payloads") or [])
    read_chunks: List[bytes] = [read_val.encode("ascii", "ignore")] if read_val else []
    if not notif_chunks and not read_chunks:
        detail = cap.get("error") or "no read value and no notification captured"
        return {"method": backend, "flag": None, "solved": False, "detail": detail}

    candidates: List[str] = []
    for chunks in (notif_chunks + read_chunks, read_chunks + notif_chunks):
        flag = _extract_flag(chunks)
        if flag and flag not in candidates:
            candidates.append(flag)
    if not candidates:
        return {"method": backend, "flag": None, "solved": False,
                "detail": (f"could not reassemble a 20-char flag "
                           f"(notif_chunks={len(notif_chunks)}, read={'y' if read_val else 'n'})")}

    for flag in candidates:
        if _submit_flag_via_gatttool(mac, flag):
            return {"method": backend, "flag": flag, "solved": True,
                    "detail": "split flag reassembled (read + notification) + submitted (score verified)"}
    return {"method": backend, "flag": candidates[0], "solved": False,
            "detail": "reassembled flag submitted; score unchanged (already solved or wrong halves)"}


def solve_with_retry(solver: Callable[[], dict], *, max_passes: int = 3, settle: float = 1.5,
                     sleep: Callable[[float], None] = time.sleep, label: str = "") -> dict:
    """Run a capture-style advanced solver up to *max_passes* times, retrying **only** on a
    capture/read failure.

    The advanced solvers (:func:`solve_notify_flag`, :func:`solve_properties_flag`,
    :func:`solve_mtu_flag`) each open their **own fresh raw-ATT connection** per call (BlueZ's
    ACL is released during the ``--advanced`` phase), so a re-invocation *is* a fresh reconnect —
    the decisive recovery for the device/link intermittency where a pass yields no flag token
    (observed on a freshly-reset BLE-CTF: passes 1–2 "no flag token", pass 3 captured). It is
    **not** built on ``reconnect_check`` (that reconnects a BlueZ-managed ``_LEDevice``, which the
    raw-ATT solvers do not use).

    The retry trigger is strictly ``result["flag"] is None`` (a genuine capture/read failure).
    A pass that **obtains a flag token stops the loop** even if ``solved`` is False/None:
    BLE-CTF flags persist until power-cycle, so re-submitting an already-captured/already-solved
    flag is inert (no score delta) and a retry would only mask the real outcome. The returned
    result carries ``passes_used``. ``max_passes=1`` is byte-identical to a single solver call.
    """
    max_passes = max(1, int(max_passes))
    result: dict = {}
    for p in range(1, max_passes + 1):
        result = solver() or {}
        if result.get("flag") is not None:
            result["passes_used"] = p
            if p > 1 and label:
                print_and_log(f"[{label}] flag captured on pass {p}/{max_passes}", LOG__GENERAL)
            return result
        if p < max_passes:
            if label:
                print_and_log(f"[{label}] no flag on pass {p}/{max_passes} "
                              f"(detail: {result.get('detail', '?')}); fresh-reconnect retry "
                              f"after {settle}s", LOG__GENERAL)
            sleep(settle)
    result["passes_used"] = max_passes
    return result


def _mtu_via_gatttool(mac: str, flag_handle: int, mtu: int) -> Optional[str]:
    """External gatttool MTU exchange + flag read. Prefers the **interactive** path (pexpect,
    with proper inter-step waits) and falls back to the piped form.

    Context (Flag-16): the native raw-ATT client is the proven path but needs Python 3.14+
    for LE L2CAP CID sockets, so on 3.12 gatttool is the only avenue. The one-shot `--mtu`
    does not trigger the exchange before the read, and piping all commands at once races the
    async connect/exchange (the documented failure). Driving gatttool interactively and
    waiting for `Connection successful` and the MTU result before reading is the documented
    fix.
    """
    flag = _mtu_via_gatttool_interactive(mac, flag_handle, mtu)
    return flag if flag else _mtu_via_gatttool_piped(mac, flag_handle, mtu)


def _mtu_via_gatttool_interactive(mac: str, flag_handle: int, mtu: int) -> Optional[str]:
    """gatttool -I driven with pexpect: connect → wait → exchange MTU → wait → read handle."""
    try:
        import pexpect
    except Exception:  # noqa: BLE001
        return None
    child = None
    try:
        child = pexpect.spawn("gatttool", ["-b", mac, "-t", "public", "-I"],
                              timeout=20, encoding="utf-8")
        child.expect(r"\]>")                                   # the [LE]> prompt
        child.sendline("connect")
        child.expect(r"Connection successful", timeout=20)     # wait for the link
        child.sendline(f"mtu {mtu}")
        child.expect([r"MTU was exchanged.*", r"\]>"], timeout=10)  # wait for the exchange
        child.sendline(f"char-read-hnd 0x{flag_handle:04x}")
        child.expect(r"Characteristic value/descriptor:\s*([0-9a-fA-F ]+)", timeout=10)
        hexstr = child.match.group(1)
        child.sendline("quit")
        return bytes.fromhex(hexstr.replace(" ", "").strip()).decode("ascii", "ignore").strip()
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[mtu] gatttool interactive path failed: {exc}", LOG__DEBUG)
        return None
    finally:
        if child is not None:
            try:
                child.close(force=True)
            except Exception:  # noqa: BLE001
                pass


def _mtu_via_gatttool_piped(mac: str, flag_handle: int, mtu: int) -> Optional[str]:
    """Piped gatttool fallback (timing-sensitive — the async connect/exchange may race)."""
    import subprocess
    script = f"connect\nmtu {mtu}\nchar-read-hnd 0x{flag_handle:04x}\nquit\n"
    try:
        out = subprocess.run(["gatttool", "-b", mac, "-I"], input=script,
                             capture_output=True, text=True, timeout=30).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"Characteristic value/descriptor:\s*([0-9a-fA-F ]+)", out)
    if not m:
        return None
    raw = bytes.fromhex(m.group(1).replace(" ", ""))
    return raw.decode("ascii", "ignore").strip()


def _read_handle_via_gatttool(mac: str, handle: int) -> Optional[str]:
    """Read a raw attribute handle via gatttool — for handles BlueZ won't translate to a
    characteristic (e.g. the GAP Device Name at 0x0015). One-shot; no MTU needed."""
    import subprocess
    try:
        out = subprocess.run(
            ["gatttool", "-b", mac, "-t", "public", "--char-read", "-a", f"0x{handle:04x}"],
            capture_output=True, text=True, timeout=20).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"Characteristic value/descriptor:\s*([0-9a-fA-F ]+)", out)
    if not m:
        return None
    return bytes.fromhex(m.group(1).replace(" ", "")).decode("ascii", "ignore").strip()


def _submit_flag_via_gatttool(mac: str, flag: str) -> Optional[bool]:
    """Submit *flag* (ASCII) to FF02 (handle ``_H_SUBMIT``) via gatttool and verify the FF01
    score delta. The MTU flag is only *readable* at MTU 444, but submission is an ordinary
    write, so a plain gatttool session suffices. Returns True/False on a verified score
    delta, or ``None`` when the score could not be read (write still sent)."""
    try:
        import pexpect
    except Exception:  # noqa: BLE001
        return None

    def _read_score(c) -> Optional[int]:
        c.sendline(f"char-read-hnd 0x{_H_SCORE:04x}")
        try:
            c.expect(r"Characteristic value/descriptor:\s*([0-9a-fA-F ]+)", timeout=10)
            txt = bytes.fromhex(c.match.group(1).replace(" ", "").strip()).decode("ascii", "ignore")
            m = re.search(r"(\d+)\s*/\s*20", txt)
            return int(m.group(1)) if m else None
        except Exception:  # noqa: BLE001
            return None

    child = None
    try:
        child = pexpect.spawn("gatttool", ["-b", mac, "-t", "public", "-I"],
                              timeout=20, encoding="utf-8")
        child.expect(r"\]>")
        child.sendline("connect")
        child.expect(r"Connection successful", timeout=20)
        before = _read_score(child)
        child.sendline(f"char-write-req 0x{_H_SUBMIT:04x} {flag.encode('ascii').hex()}")
        child.expect([r"Characteristic value was written successfully", r"\]>"], timeout=10)
        after = _read_score(child)
        child.sendline("quit")
        if before is None or after is None:
            return None
        return after > before
    except Exception as exc:  # noqa: BLE001
        print_and_log(f"[mtu] gatttool submit failed: {exc}", LOG__DEBUG)
        return None
    finally:
        if child is not None:
            try:
                child.close(force=True)
            except Exception:  # noqa: BLE001
                pass


def solve_bdaddr_flag(mac: str, *, target: str = "11:22:33:44:55:66",
                      adapter: str = "hci0", flag_handle: int = _H_FF12,
                      method: str = "auto") -> dict:
    """FF12 ("connect with BT MAC 11:22:33:44:55:66"): spoof the adapter public
    address, connect to the CTF from it, read + submit the flag, then restore.

    Avenue chain (``method="auto"``): **native mgmt** → **external btmgmt** → **native
    CSR BCCMD** (for CSR controllers, where mgmt 0x0039 is unsupported). All require
    **root**. ``method`` may pin one of ``native``/``btmgmt``/``csr``."""
    from bleep.hardware import bd_addr
    from bleep.ble_ops.le.att_raw import AttClient
    import time as _time
    restore = None
    used = None  # which path actually set the address ("mgmt" | "btmgmt" | "csr")
    # "native" is a back-compat alias for the mgmt avenue.
    _method = "mgmt" if method == "native" else method
    try:
        # Single canonical avenue chain (mgmt → btmgmt → CSR BCCMD), shared with the
        # adapter layer / honeypot via hardware.bd_addr.spoof_adapter_bdaddr.
        try:
            restore, used = bd_addr.spoof_adapter_bdaddr(adapter, target, method=_method)
        except (bd_addr.MgmtError, OSError) as exc:
            # All avenues require root. The native mgmt path raises PermissionError/OSError
            # ([Errno 1] Operation not permitted) unprivileged — not a MgmtError — which would
            # otherwise propagate past the advanced-solver block and abort `ctf --solve` after
            # the MTU/NOTIFY flags already succeeded. Degrade gracefully with an operator_command,
            # exactly as the btmgmt-subprocess avenue does (observed on Kali 2026-11-02).
            res = {"method": _method, "solved": False, "detail": str(exc),
                   "operator_command": bd_addr.operator_command(adapter, target)}
            if _method in ("auto", "mgmt") and bd_addr.is_csr(adapter):
                res["hint"] = "CSR controller — retry with --bdaddr-method csr"
            return res
        if used == "csr":
            _time.sleep(2)  # let the controller re-init after the warm reset
        # connect from the spoofed adapter and read/submit the flag
        with AttClient(mac, adapter_addr=target) as c:
            flag = _read_flag_with_retry(c, flag_handle)
            if not _FLAG_SUBMIT_RX.match(flag):
                return {"method": used, "solved": False,
                        "detail": "no flag at handle after spoof"}
            before = _score_from_att(c)
            c.write_handle(_H_SUBMIT, flag.encode("ascii"))
            after = _score_from_att(c)
        return {"method": used, "flag": flag,
                "before": before, "after": after, "solved": (after or 0) > (before or 0)}
    finally:
        if restore is not None:
            try:
                restore()
            except Exception:  # noqa: BLE001
                pass


def _plan_for_hint(hint: str) -> Tuple[str, Any]:
    """Classify a live challenge hint into an action plan.

    Returns ``(kind, payload)`` where kind is one of: ``submit`` (hint already
    IS the flag), ``write_then_submit`` (write payload to this char, re-read for
    flag), ``write_handle`` (write a byte to a target handle, then re-read this
    char), ``md5_name`` (flag = md5(device name)), or ``defer`` (a class handled
    by a later phase — notifications/indications/brute/MTU/BD_ADDR/…).
    """
    # Strip the device's trailing 0x00 pad (and whitespace) before classifying — several
    # challenge slots hold a flag token padded with a NUL (e.g. FF14/char004f reads
    # "d41d8cd98f00b204e980\x00"), which the anchored regex below would otherwise reject,
    # deferring a slot that in fact already holds a submittable flag (CTF-E).
    h = (hint or "").strip().strip("\x00").strip()
    # The slot already holds a flag token (20-char flag, or a 32-char md5 flag).
    if re.match(r"^[0-9a-f]{16,40}$", h, re.IGNORECASE):
        return ("submit", h)
    low = h.lower()
    m = re.search(r'write the ascii value "(.+?)" here', low)
    if m:
        return ("write_then_submit", m.group(1).encode("ascii", "ignore"))
    m = re.search(r"write the hex value 0x([0-9a-f]+) here", low)
    if m:
        return ("write_then_submit", bytes.fromhex(m.group(1).zfill(2)))
    m = re.search(r"write\+resp '(.+?)'", low)
    if m:
        return ("write_then_submit", m.group(1).encode("ascii", "ignore"))
    if "write anything here" in low:
        return ("write_then_submit", b"BLEEP")
    m = re.search(r"write 0x([0-9a-f]+) to handle (\d+)", low)
    if m:
        return ("write_handle", (bytes.fromhex(m.group(1).zfill(2)), int(m.group(2))))
    if "md5 of device name" in low:
        return ("md5_name", None)
    # Phase 2b: notification / indication capture.
    m = re.search(r"listen to handle 0x([0-9a-f]+) for", low)
    if m:
        value_handle = int(m.group(1), 16)
        # The hint names a VALUE handle; BlueZ exposes the characteristic as a D-Bus object
        # named by its DECLARATION handle (value_handle-1) — there is no `charNNNN` object for
        # the value handle itself. That declaration char is the real, *writable* notification
        # characteristic. Subscribe to it AND trigger it there: the hint char (SELF) is
        # read-only, so triggering SELF silently fails and the device never fires (CTF-C).
        decl = f"char{value_handle - 1:04x}"
        return ("capture", {"subscribe": decl, "trigger": decl})
    if "listen to me for" in low and ("notification" in low or "indication" in low):
        return ("capture", {"subscribe": "SELF", "trigger": "SELF"})
    # Phase 2c: brute-force + repeated-read.
    if "brute force" in low and "00 to ff" in low:
        return ("brute", None)
    if re.search(r"read me \d+ times", low):
        return ("read_loop", None)
    # Phase 2e: write-variants, notify tricks, known-answer md5.
    if "md5 of author" in low or ("md5" in low and "twitter" in low):
        # The ESP32 BLE CTF author is "hackgnar" (Ryan Holeman); the flag is the
        # md5 of the twitter handle. Try the plausible forms (score-verified).
        return ("md5_known", ["hackgnar", "@hackgnar", "Hackgnar"])
    if "notifications here" in low:
        # FF15 advertises NO notify/indicate flag and has NO CCCD, yet emits a Handle Value
        # Notification carrying the flag in response to a WRITE to its value handle — traffic
        # BlueZ cannot subscribe to (StartNotify gates on the advertised Flags). Handled
        # post-disconnect by the raw-ATT advanced solver (solve_notify_flag); defer here, since
        # an inline BlueZ write→re-read cannot work (proven: it returned no_flag).
        return ("defer", "FF15 notify-trigger -> raw-ATT advanced solver")
    if "so many properties" in low:
        # FF16 — exposes notify among "so many properties"; capture it.
        return ("capture", {"subscribe": "SELF", "trigger": "SELF"})
    # A short pure-hex read value is a leftover *chunk* of a split-notification flag whose
    # value rotates (e.g. FF16 "so many properties" sometimes reads "fbb966958f", one half of
    # 07e4a0cc48fbb966958f) — capture it rather than deferring, so the flag is reassembled
    # from the notifications regardless of which fragment the read happened to return (CTF-E).
    if re.fullmatch(r"[0-9a-f]{6,15}", h, re.IGNORECASE):
        return ("capture", {"subscribe": "SELF", "trigger": "SELF"})
    return ("defer", h[:60])


def _md5_flag_forms(strings: List[str]) -> List[str]:
    """Candidate flag strings for an md5-answer challenge. The ESP32 BLE CTF submits
    the **first 20 hex chars** of the md5 (``md5 | head -c 20``; the score char holds
    20-char flags) — so the truncated form is tried first, then the full 32-char
    digest as a fallback. Deduped, order-preserving. (Flag length per the BLE CTF
    scoring convention — upstream `ble_ctf` and community writeups.)"""
    seen: set = set()
    out: List[str] = []
    for s in strings:
        digest = hashlib.md5(s.encode()).hexdigest()
        for form in (digest[:20], digest):
            if form not in seen:
                seen.add(form)
                out.append(form)
    return out


def _submit_md5_forms(device, strings: List[str]) -> Optional[str]:
    """Submit each md5 candidate form (truncated-first), keeping the first that moves
    the score. Self-contained submit+verify; returns the winning flag or None."""
    for candidate in _md5_flag_forms(strings):
        before = _score_int(device)
        try:
            ble_ctf__write_flag(candidate, device)
        except Exception:  # noqa: BLE001
            continue
        after = _score_int(device)
        if after is not None and before is not None and after > before:
            return candidate
    return None


def _solve_one_char(device, char: str) -> Dict[str, Any]:
    """Solve a single challenge char end-to-end (read hint → classify → act →
    submit → verify by score delta) and return its result dict. Never raises.

    Factored out of :func:`solve_ctf_live` so a timing-flaky char can be re-run as
    a *whole* unit (the outcome-driven backstop): each call does a fresh hint read,
    a fresh write/capture and a fresh submit, so a stale re-read or a missed
    notification window on one attempt does not poison the next.
    """
    try:
        hint = ble_ctf__read_characteristic(char, device)
    except Exception as exc:  # noqa: BLE001
        return {"status": "read_error", "detail": str(exc)}
    kind, payload = _plan_for_hint(str(hint))
    if kind == "defer":
        return {"status": "deferred", "hint": payload}
    before = _score_int(device)
    try:
        candidate: Optional[str] = None
        if kind == "submit":
            candidate = payload
        elif kind == "write_then_submit":
            ble_ctf__write_characteristic(char, payload, device)
            # FF14 ("Write+resp 'hello'") updates its value a beat after the
            # with-response write; an immediate re-read can return the stale hint.
            # Let it settle for the flaky chars before re-reading.
            if char in _RETRY_BACKSTOP_CHARS:
                _pump_glib(_BACKSTOP_SETTLE_S)
            candidate = str(ble_ctf__read_characteristic(char, device)).strip()
            if char in _RETRY_BACKSTOP_CHARS:
                print_and_log(f"[backstop] {char}: write_then_read re-read -> {candidate!r}",
                              LOG__DEBUG)
        elif kind == "write_handle":
            byte_val, handle = payload
            # The hint names a VALUE handle; a GATT write targets the
            # characteristic *declaration*, so try the value handle then the
            # declaration (handle-1) — BlueZ rejects a write to a bare value
            # handle label.
            _wrote = False
            for _h in (handle, handle - 1):
                try:
                    ble_ctf__write_characteristic(f"char{_h:04x}", byte_val, device)
                    _wrote = True
                    break
                except Exception:  # noqa: BLE001
                    continue
            if not _wrote:
                return {"status": "error", "detail": f"write to handle {handle} failed"}
            candidate = str(ble_ctf__read_characteristic(char, device)).strip()
        elif kind == "md5_name":
            # Flag-3 = md5(device name). The name is the GAP/BlueZ Name ("BLECTF"), which
            # is not reliably readable via the char0015 handle on this device (that read
            # errored), so prefer BlueZ's Name/Alias property and fall back to the char.
            # Each form is score-verified by _submit_md5_forms.
            names: List[str] = []
            for _getter in (lambda: device.get_name(), lambda: device.get_alias(),
                            lambda: ble_ctf__read_characteristic("char0015", device),
                            lambda: "BLECTF"):   # ESP32 BLE-CTF default name — BlueZ may
                                                 # report a renamed/placeholder Name (e.g.
                                                 # "devname123"); score-verified, so adding
                                                 # the known default is safe.
                try:
                    n = _getter()
                    n = str(n).strip() if n is not None else ""
                except Exception:  # noqa: BLE001
                    n = ""
                if n and n not in names:
                    names.append(n)
            print_and_log(f"[md5_name] char002f names tried: {names}", LOG__DEBUG)
            _won = _submit_md5_forms(device, names) if names else None
            return ({"status": "solved", "flag": _won, "before": before}
                    if _won else {"status": "no_flag", "hint": "md5 of device name"})
        elif kind == "capture":
            sub = char if payload["subscribe"] == "SELF" else payload["subscribe"]
            trig = char if payload["trigger"] == "SELF" else payload["trigger"]
            # _capture_flag early-exits once a flag is reconstructable, so a uniform
            # budget is safe: single-notification flags return fast; split flags (e.g.
            # FF16 "so many properties", whose hint lacks "multi") get the full window.
            # FF0F/char0045 ("multi notifications") is timing-flaky — one window may miss
            # a fragment (→ no_flag) — and is re-run as a whole by the outcome-driven
            # backstop in solve_ctf_live when that happens.
            candidate = _capture_flag(device, sub, trig)
        elif kind == "brute":
            candidate = _brute_force_flag(device, char)
        elif kind == "read_loop":
            candidate = _read_loop_flag(device, char)
        elif kind == "md5_known":
            # Try each candidate's md5 forms (20-char first, then full), keeping
            # the one that moves the score (self-contained submit+verify).
            _won = _submit_md5_forms(device, payload)
            return ({"status": "solved", "flag": _won, "before": before}
                    if _won else {"status": "no_flag", "hint": str(hint)[:60]})
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "detail": str(exc)}
    if not (candidate and _FLAG_SUBMIT_RX.match(candidate)):
        return {"status": "no_flag", "hint": str(hint)[:60]}
    try:
        ble_ctf__write_flag(candidate, device)
    except Exception as exc:  # noqa: BLE001
        return {"status": "submit_error", "detail": str(exc)}
    # The score-settle (pump + re-read) tolerates the device's update lag, but it only
    # matters for the timing-flaky chars whose submit can race the score read. Applying
    # it to every char would add a ~1s pump to each no-delta char on an already-solved
    # re-run (~15 chars). Scope it to the flaky chars; others read the score directly.
    after = (_score_after_submit(device, before)
             if char in _RETRY_BACKSTOP_CHARS else _score_int(device))
    solved = before is not None and after is not None and after > before
    return {
        "status": "solved" if solved else "submitted_no_delta",
        "before": before, "after": after, "flag": candidate,
    }


def solve_ctf_live(device, chars: Optional[List[str]] = None) -> Dict[str, Dict[str, Any]]:
    """Discovery-driven, score-verified BLE CTF solver (Phase 2a).

    Read each readable challenge characteristic's live hint, act on it with the
    correct mechanic, submit the flag as ASCII, and confirm via a before/after
    score delta (no false positives). Classes not yet supported (notifications/
    indications/brute/repeated-read/MTU/BD_ADDR/extended-properties/external) are
    reported as ``deferred`` for later phases.

    The timing-flaky chars (:data:`_RETRY_BACKSTOP_CHARS` — FF14 write-then-read,
    FF0F multi-notification) get an *outcome-driven* backstop: if the first attempt
    did not land a scoring token (status in :data:`_BACKSTOP_RETRY_STATUSES`), the
    whole mechanic is re-run up to :data:`_BACKSTOP_ATTEMPTS` times until the score
    moves. ``submitted_no_delta`` is NOT retried (a valid token was already
    submitted — already-solved or a score race handled by _score_after_submit — so
    re-running cannot help and would needlessly repeat an expensive capture).
    """
    chars = chars or _CHALLENGE_CHARS
    results: Dict[str, Dict[str, Any]] = {}
    for char in chars:
        result = _solve_one_char(device, char)
        if char in _RETRY_BACKSTOP_CHARS:
            attempt = 1
            while (result.get("status") in _BACKSTOP_RETRY_STATUSES
                   and attempt < _BACKSTOP_ATTEMPTS):
                attempt += 1
                time.sleep(_BACKSTOP_DELAY_S)
                result = _solve_one_char(device, char)
            if attempt > 1:
                _st = result.get("status")
                print_and_log(
                    f"[backstop] {char}: {'solved' if _st == 'solved' else _st} "
                    f"after {attempt} attempt(s)",
                    LOG__GENERAL if _st == "solved" else LOG__DEBUG)
        results[char] = result
    return results


def probe_ctf(device, *, mac: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Enumerate + probe the remaining BLE-CTF flags.

    Reads every challenge value (incl. the GAP Device-Name handle ``0x0015``, which BlueZ won't
    translate — read via gatttool), logs each (so unsolved mechanics can be understood), and
    opportunistically **submits any flag token found**, verified by a before/after score delta
    (no false positives). For the md5-of-twitter-handle slot (FF17) it also tries an expanded
    candidate set. Non-destructive: reads + flag submissions only (no speculative writes to the
    challenge characteristics). Returns ``{label: {value?, solved?, error?}}``.
    """
    results: Dict[str, Dict[str, Any]] = {}
    the_mac = mac or getattr(device, "mac_address", None) or getattr(device, "address", None)
    before = _score_int(device)
    print_and_log(f"[probe] score before: {before}/20", LOG__GENERAL)

    def _try_submit(label: str, token: str) -> bool:
        s0 = _score_int(device)
        try:
            ble_ctf__write_flag(token, device)
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[probe] {label}: submit error ({exc})", LOG__DEBUG)
            return False
        s1 = _score_int(device)
        ok = (s1 or 0) > (s0 or 0)
        if ok:
            print_and_log(f"[probe] {label}: submitted {token} -> SOLVED ({s1}/20)", LOG__GENERAL)
        return ok

    # 1) the FF challenge characteristics (via BlueZ)
    for char in _CHALLENGE_CHARS:
        if char == "char0015":
            continue   # GAP handle, handled below via gatttool
        try:
            val = str(ble_ctf__read_characteristic(char, device))
        except Exception as exc:  # noqa: BLE001
            print_and_log(f"[probe] {char}: read error ({exc})", LOG__GENERAL)
            results[char] = {"error": str(exc)}
            continue
        token = val.strip().strip("\x00").strip()
        print_and_log(f"[probe] {char} = {val!r}", LOG__GENERAL)
        results[char] = {"value": val}
        if re.fullmatch(r"[0-9a-f]{16,40}", token, re.IGNORECASE):
            results[char]["solved"] = _try_submit(char, token)

    # 2) the GAP Device-Name handle (0x0015) that BlueZ can't translate — read via gatttool
    if the_mac:
        gap = _read_handle_via_gatttool(the_mac, 0x0015)
        print_and_log(f"[probe] GAP 0x0015 (device name) = {gap!r}", LOG__GENERAL)
        results["char0015_gap"] = {"value": gap}
        if gap:
            token = gap.strip().strip("\x00").strip()
            if re.fullmatch(r"[0-9a-f]{16,40}", token, re.IGNORECASE):
                results["char0015_gap"]["solved"] = _try_submit("char0015", token)
            else:
                # Flag-4 may be md5 of the GAP name — try it (score-verified).
                for form in _md5_flag_forms([gap.strip()]):
                    if _try_submit("char0015(md5-name)", form):
                        results["char0015_gap"]["solved_md5"] = form
                        break

    # 3) FF17 (Flag-20) "md5 of author's twitter handle" — expanded candidate set
    if not (results.get("char0055") or {}).get("solved"):
        cands = ["hackgnar", "@hackgnar", "Hackgnar", "ryanholeman", "@ryanholeman",
                 "Ryan Holeman", "RyanHoleman"]
        for form in _md5_flag_forms(cands):
            if _try_submit("char0055(md5-twitter)", form):
                results.setdefault("char0055", {})["solved_md5"] = form
                break

    after = _score_int(device)
    print_and_log(f"[probe] score after: {after}/20", LOG__GENERAL)
    results["_score"] = {"before": before, "after": after}
    return results
