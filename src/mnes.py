# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
"""
MNES (Mud New Environ Standard): NEW-ENVIRON telnet option sub-negotiation
wire format and the standardized MNES client variables.
"""

# Sub-negotiation commands
IS = 0
SEND = 1
INFO = 2

# Data item types
VAR = 0
VAL = 1
ESC = 2
USERVAR = 3

# Bytes that cannot appear unescaped in names/values (MNES)
ESCAPED_BYTES = (0, 1, 2, 3, 255)

# MTTS bitvector: ANSI(1) | UTF8(4) | 256COLORS(8) | TRUECOLOR(256) | MNES(512)
MTTS_BITVECTOR = 781

TERMINAL_TYPE = "ANSI-TRUECOLOR"
CLIENT_NAME = "DiscordMudClient"

def escape(data: bytes) -> bytes:
    """Escapes bytes that would be ambiguous in the NEW-ENVIRON stream."""
    out = bytearray()
    for byte in data:
        if byte in ESCAPED_BYTES:
            out.append(ESC)
        out.append(byte)
    return bytes(out)

def unescape(data: bytes) -> bytes:
    """Reverses NEW-ENVIRON escaping."""
    out = bytearray()
    i = 0
    while i < len(data):
        if data[i] == ESC and i + 1 < len(data):
            out.append(data[i + 1])
            i += 2
        else:
            out.append(data[i])
            i += 1
    return bytes(out)

def encode_entries(pairs):
    """Encodes (name, value) pairs as VAR/VAL items, without a command byte."""
    out = bytearray()
    for name, value in pairs:
        out += bytes([VAR]) + escape(name.encode('ascii'))
        out += bytes([VAL]) + escape(value.encode('ascii'))
    return bytes(out)

def parse_new_environ(data: bytes):
    """
    Parses a NEW-ENVIRON sub-negotiation payload.
    Returns (command, items) where items is a list of ('VAR', name),
    ('VAL', value) or ('USERVAR', name) entries in stream order.
    """
    if not data:
        return None, []
    command = data[0]
    items = []
    pending_key = None  # 'VAR' or 'VAL' for the next data item
    buf = bytearray()
    def flush():
        if pending_key and (buf or pending_key == 'USERVAR'):
            items.append((pending_key, unescape(bytes(buf))))
    i = 1
    while i < len(data):
        byte = data[i]
        if byte == VAR or byte == VAL:
            flush()
            pending_key = 'VAR' if byte == VAR else 'VAL'
            buf = bytearray()
        elif byte == USERVAR:
            flush()
            pending_key = 'USERVAR'
            buf = bytearray()
        elif byte == ESC and i + 1 < len(data):
            # Keep the pair intact so the escaped byte can never be
            # mistaken for an item boundary; unescape() strips it at flush
            buf.append(byte)
            buf.append(data[i + 1])
            i += 1
        else:
            buf.append(byte)
        i += 1
    flush()
    return command, items

def requested_variables(data: bytes):
    """
    Extracts the list of variable names a server requested via SEND.
    Returns None if this is not a SEND request or if the request only
    names user variables (which this client has none of), or an empty
    list if the request asks for all variables (bare SEND or SEND VAR
    with no name).
    """
    command, items = parse_new_environ(data)
    if command != SEND:
        return None
    names = [value for key, value in items if key == 'VAR']
    if not names and any(key == 'USERVAR' for key, _ in items):
        # User-variable-only request: we have no user variables to report
        return None
    return names
