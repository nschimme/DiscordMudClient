# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
"""
OSC (Operating System Command) sequence parsing for MUD output.

Handles OSC 8 hyperlinks (ESC ] 8 ; [params] uri ST/BEL) and strips
all other OSC sequences so they never reach the Discord message.
"""
import re
from urllib.parse import urlsplit

# OSC payload: any byte except BEL and ESC, or an ESC that is not part of a
# terminator (ESC \). Runs of consecutive ESCs are payload (like the ANSI
# layer); an ESC only ends the sequence when immediately followed by a
# backslash.
OSC_PAYLOAD = r'(?:[^\x07\x1b]|\x1b(?!\x5c))*'

# OSC sequence: ESC ] payload terminated by BEL or ESC \
OSC_RE = re.compile(r'\x1b\](' + OSC_PAYLOAD + r')(?:\x07|\x1b\\)')

# Trailing, unterminated OSC sequence at the end of text
OSC_TRAILING_RE = re.compile(r'\x1b\]' + OSC_PAYLOAD + r'$')

# OSC 8 payload: 8 ; [id=...;] uri
OSC8_RE = re.compile(r'^8;(.*)$')

def valid_href(href: str) -> bool:
    """
    Only printable-ASCII http/https URLs with a host and mailto: URLs with
    a non-empty address are accepted; anything else is shown as plain text.
    """
    if not href:
        return False
    if any(ord(c) <= 0x20 or ord(c) > 0x7E for c in href):
        return False
    # Angle brackets could hide a second link in the Discord footer
    if '<' in href or '>' in href:
        return False
    lower = href.lower()
    if lower.startswith('http://') or lower.startswith('https://'):
        try:
            parts = urlsplit(href)
            host = parts.hostname
            parts.port  # raises ValueError for malformed ports
        except ValueError:
            return False
        # urlsplit strips brackets from IPv6 literals, so a colon marks one
        return bool(host) and (':' in host or host[0].isalnum())
    if lower.startswith('mailto:'):
        recipient = href[len('mailto:'):].split('?', 1)[0]
        local, _, domain = recipient.partition('@')
        return bool(local and domain)
    return False

def parse_osc_sequences(text: str):
    """
    Strips all OSC sequences from text and collects valid OSC 8 hrefs.
    Returns (clean_text, hrefs) with hrefs in order of appearance.
    Unterminated OSC sequences at the end of text are dropped as well.
    """
    if not text:
        return text, []

    hrefs = []
    def replace(match):
        payload = match.group(1)
        osc8 = OSC8_RE.match(payload)
        if osc8:
            _, _, uri = osc8.group(1).partition(';')
            if valid_href(uri) and uri not in hrefs:
                hrefs.append(uri)
        return ''

    clean = OSC_RE.sub(replace, text)
    # Drop a trailing, unterminated OSC sequence
    clean = OSC_TRAILING_RE.sub('', clean)
    return clean, hrefs
