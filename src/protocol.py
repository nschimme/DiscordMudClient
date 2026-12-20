# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
import asyncio
import codecs
import zlib
from enum import IntEnum, auto
from .config import MAX_BUFFER_SIZE, ANSI_TIMEOUT, TRANSLITERATE, APP_VERSION
from .gmcp import GmcpHandler
from .utils import transliterate_emojis
from .ansi_transformer import transform_ansi_to_discord
from . import mnes

MAX_SB_DATA = 8192

class DecompressionError(Exception):
    """Raised when MCCP decompression fails."""
    pass

class Telnet:
    IAC, DONT, DO, WONT, WILL = 255, 254, 253, 252, 251
    SB, SE = 250, 240
    ECHO, TTYPE, NAWS, CHARSET, COMPRESS2 = 1, 24, 31, 42, 86
    GMCP = 201
    NEW_ENVIRON = 39
    IS, SEND, REQUEST, ACCEPTED, REJECTED = 0, 1, 1, 2, 3
    NOP = 241
    BEL = 7

# NAWS limits
NAWS_MIN = 1
NAWS_MAX = 65535

class AnsiState(IntEnum):
    TEXT = auto()
    ESC = auto()
    CSI = auto()
    OSC = auto()
    OSC_ESC = auto()
    OSC_DROP = auto()
    OSC_DROP_ESC = auto()

class ChunkType(IntEnum):
    TEXT = auto()
    ANSI = auto()

class TelnetState(IntEnum):
    DATA = auto()
    IAC = auto()
    IAC_COMMAND = auto()
    SB = auto()
    SB_DATA = auto()
    SB_IAC = auto()
    SB_DROP = auto()
    SB_DROP_IAC = auto()

class AnsiLayer:
    """Handles ANSI escape sequences."""
    MAX_OSC = 4096

    def __init__(self):
        self.state = AnsiState.TEXT
        self.current_ansi = bytearray()
        self.output = [] # List of [type, bytearray]

    def _emit_text(self, data):
        if not self.output or self.output[-1][0] != ChunkType.TEXT:
            self.output.append([ChunkType.TEXT, bytearray(data)])
        else:
            self.output[-1][1].extend(data)

    def feed_byte(self, byte):
        if self.state == AnsiState.TEXT:
            if byte == 27: # ESC
                self.state = AnsiState.ESC
                self.current_ansi = bytearray([27])
            else:
                self._emit_text([byte])
        elif self.state == AnsiState.ESC:
            self.current_ansi.append(byte)
            if byte == ord('['):
                self.state = AnsiState.CSI
            elif byte == ord(']'):
                self.state = AnsiState.OSC
            else:
                # Not a CSI, just output what we have as text and reset
                self._emit_text(self.current_ansi)
                self.state = AnsiState.TEXT
        elif self.state == AnsiState.OSC:
            self.current_ansi.append(byte)
            if byte == Telnet.BEL:
                self._emit_text(self.current_ansi)
                self.state = AnsiState.TEXT
            elif byte == 27:
                self.state = AnsiState.OSC_ESC
            elif len(self.current_ansi) >= self.MAX_OSC:
                self.state = AnsiState.OSC_DROP
        elif self.state == AnsiState.OSC_ESC:
            self.current_ansi.append(byte)
            if byte == Telnet.BEL:
                self._emit_text(self.current_ansi)
                self.state = AnsiState.TEXT
            elif byte == 0x5C: # '\'
                self._emit_text(self.current_ansi)
                self.state = AnsiState.TEXT
            elif byte == 27:
                # Keep watching: this ESC could open the ESC-backslash
                # terminator instead of being plain payload. Still bound
                # the buffer so long runs of ESCs cannot grow it without
                # limit.
                if len(self.current_ansi) >= self.MAX_OSC:
                    self.state = AnsiState.OSC_DROP
            elif len(self.current_ansi) >= self.MAX_OSC:
                self.state = AnsiState.OSC_DROP
            else:
                self.state = AnsiState.OSC
        elif self.state == AnsiState.OSC_DROP:
            if byte == Telnet.BEL:
                self.state = AnsiState.TEXT
            elif byte == 27:
                self.state = AnsiState.OSC_DROP_ESC
        elif self.state == AnsiState.OSC_DROP_ESC:
            if byte == Telnet.BEL:
                self.state = AnsiState.TEXT
            elif byte == 27:
                # Keep watching: the next byte could be the backslash
                # that terminates the sequence
                pass
            elif byte == 0x5C: # '\'
                self.state = AnsiState.TEXT
            else:
                self.state = AnsiState.OSC_DROP
        elif self.state == AnsiState.CSI:
            self.current_ansi.append(byte)
            # Standard ANSI CSI sequence ends with a byte in 0x40-0x7E range
            if 0x40 <= byte <= 0x7E:
                self.output.append([ChunkType.ANSI, self.current_ansi])
                self.state = AnsiState.TEXT
            elif len(self.current_ansi) > 32: # Safety limit
                self.output.append([ChunkType.TEXT, self.current_ansi])
                self.state = AnsiState.TEXT

    def get_output(self):
        out = self.output
        self.output = []
        return out

SUPPORTED_CHARSETS = [
    ('UTF-8', 'utf-8'),
    ('ISO-8859-2', 'iso8859_2'),
    ('CP1250', 'cp1250'),
    ('KOI8-R', 'koi8_r'),
    ('KOI8-U', 'koi8_u'),
    ('ISO-8859-5', 'iso8859_5'),
    ('CP1251', 'cp1251'),
    ('ISO-8859-1', 'iso8859_1'),
    ('CP1252', 'cp1252'),
    ('US-ASCII', 'ascii'),
    ('CP437', 'cp437'),
]

class TelnetProtocol:
    """Handles Telnet protocol state machine and outgoing packet construction."""
    def __init__(self, client, writer, user_id, username, session=None):
        self.client = client
        self.writer = writer
        self.user_id = user_id
        self.username = username
        self.session = session
        self.state = TelnetState.DATA
        self.sb_option = None
        self.sb_data = bytearray()
        self.iac_cmd = None
        self.ansi = AnsiLayer()
        self.encoding = 'utf-8'
        self.decoder = codecs.getincrementaldecoder(self.encoding)(errors='ignore')
        self.compressing = False
        self.decompressor = None
        self.gmcp = GmcpHandler(self)
        self.ttype_count = 0
        self.ttype_disabled = False
        self.new_environ_enabled = False
        self.new_environ_generation = 0
        self.charset_name = 'UTF-8'

    def set_encoding(self, encoding):
        try:
            codecs.lookup(encoding)
            self.encoding = encoding
            self.decoder = codecs.getincrementaldecoder(encoding)(errors='ignore')
            for name, codec in SUPPORTED_CHARSETS:
                if codec == encoding:
                    self.charset_name = name
                    break
            if self.new_environ_enabled:
                # The announced MNES CHARSET is stale after a charset change
                asyncio.create_task(self.announce_variables())
            return True
        except LookupError:
            return False

    def mnes_variables(self):
        """MNES variables reported via NEW-ENVIRON INFO/IS."""
        return [
            ("CHARSET", self.charset_name),
            ("CLIENT_NAME", mnes.CLIENT_NAME),
            ("CLIENT_VERSION", APP_VERSION),
            ("MTTS", str(mnes.MTTS_BITVECTOR)),
            ("TERMINAL_TYPE", mnes.TERMINAL_TYPE),
        ]

    async def announce_variables(self):
        """Send a NEW-ENVIRON INFO announcement of the MNES variables."""
        # The option may have been disabled between scheduling and running
        if not self.new_environ_enabled:
            return
        packet = bytes([mnes.INFO]) + mnes.encode_entries(self.mnes_variables())
        await self.send_subnegotiation(Telnet.NEW_ENVIRON, packet)

    async def send_new_environ_response(self, packet):
        """Send a NEW-ENVIRON IS response unless the option was disabled meanwhile."""
        if not self.new_environ_enabled:
            return
        await self.send_subnegotiation(Telnet.NEW_ENVIRON, packet)

    async def enable_new_environ(self, generation):
        """Accept NEW-ENVIRON negotiation and announce the MNES variables."""
        # The option may have been disabled between scheduling and running
        if not self.new_environ_enabled or generation != self.new_environ_generation:
            return
        await self.send_command(Telnet.WILL, Telnet.NEW_ENVIRON)
        await self.announce_variables()

    def feed(self, data: bytes):
        if data and self.session:
            self.session.notify_activity()
        self._feed_internal(data)

        chunks = self.ansi.get_output()
        result = ""
        for type, content in chunks:
            if type == ChunkType.TEXT:
                result += self.decoder.decode(content)
            else: # ANSI
                ansi_str = content.decode('ascii', errors='ignore')
                result += transform_ansi_to_discord(ansi_str)
        return result

    def _feed_internal(self, data: bytes):
        if self.compressing:
            try:
                decompressed = self.decompressor.decompress(data)
                for byte in decompressed:
                    self._feed_byte(byte)
                if self.decompressor.eof:
                    remainder = self.decompressor.unused_data
                    self.compressing = False
                    self.decompressor = None
                    if remainder:
                        self._feed_internal(remainder)
            except zlib.error as e:
                raise DecompressionError(str(e))
        else:
            for i, byte in enumerate(data):
                self._feed_byte(byte)
                if self.compressing:
                    # Compression started during processing of this buffer
                    remaining = data[i+1:]
                    if remaining:
                        self._feed_internal(remaining)
                    break

    def _feed_byte(self, byte):
        if self.state == TelnetState.DATA:
            if byte == Telnet.IAC:
                self.state = TelnetState.IAC
            elif byte == Telnet.BEL:
                if self.ansi.state in (AnsiState.OSC, AnsiState.OSC_ESC,
                                       AnsiState.OSC_DROP, AnsiState.OSC_DROP_ESC):
                    self.ansi.feed_byte(byte)
                elif self.session:
                    self.session.bell_pending = True
            else:
                self.ansi.feed_byte(byte)
        elif self.state == TelnetState.IAC:
            if byte == Telnet.IAC:
                self.ansi.feed_byte(Telnet.IAC)
                self.state = TelnetState.DATA
            elif byte == Telnet.SB:
                self.state = TelnetState.SB
                self.sb_data = bytearray()
            elif byte in (Telnet.WILL, Telnet.WONT, Telnet.DO, Telnet.DONT):
                self.iac_cmd = byte
                self.state = TelnetState.IAC_COMMAND
            else:
                self.handle_single_byte_command(byte)
                self.state = TelnetState.DATA
        elif self.state == TelnetState.IAC_COMMAND:
            self.handle_command(self.iac_cmd, byte)
            self.state = TelnetState.DATA
        elif self.state == TelnetState.SB:
            self.sb_option = byte
            self.state = TelnetState.SB_DATA
        elif self.state == TelnetState.SB_DATA:
            if byte == Telnet.IAC:
                self.state = TelnetState.SB_IAC
            else:
                self.sb_data.append(byte)
                if len(self.sb_data) > MAX_SB_DATA:
                    self.state = TelnetState.SB_DROP
        elif self.state == TelnetState.SB_IAC:
            if byte == Telnet.SE:
                self.handle_subnegotiation(self.sb_option, self.sb_data)
                self.state = TelnetState.DATA
            elif byte == Telnet.IAC:
                self.sb_data.append(Telnet.IAC)
                if len(self.sb_data) > MAX_SB_DATA:
                    self.state = TelnetState.SB_DROP
                else:
                    self.state = TelnetState.SB_DATA
            else:
                # Invalid sequence, ignore and return to DATA
                self.state = TelnetState.DATA
        elif self.state == TelnetState.SB_DROP:
            # Oversized subnegotiation: discard through the terminator so the
            # remaining payload is never processed as output or commands
            if byte == Telnet.IAC:
                self.state = TelnetState.SB_DROP_IAC
        elif self.state == TelnetState.SB_DROP_IAC:
            if byte == Telnet.SE:
                self.state = TelnetState.DATA
            elif byte == Telnet.IAC:
                pass  # escaped IAC, keep discarding
            else:
                self.state = TelnetState.SB_DROP

    def handle_single_byte_command(self, cmd):
        if cmd == Telnet.BEL:
            if self.session:
                self.session.bell_pending = True

    def handle_command(self, cmd, opt):
        if opt == Telnet.GMCP and cmd == Telnet.WILL:
            asyncio.create_task(self.gmcp.enable())
        elif opt == Telnet.ECHO:
            asyncio.create_task(self.send_command((Telnet.DO if cmd == Telnet.WILL else Telnet.DONT), Telnet.ECHO))
            session = self.client.session_manager.get(self.user_id)
            if session:
                if cmd == Telnet.WILL:
                    if not session.echo_off:
                        session.echo_off = True
                        asyncio.create_task(session.channel.send("🔑 **Password Mode:** Please use `/password <your_password>` to enter your password securely."))
                else:
                    session.echo_off = False
        elif opt == Telnet.TTYPE and cmd == Telnet.DO:
            self.ttype_disabled = False
            asyncio.create_task(self.send_command(Telnet.WILL, Telnet.TTYPE))
        elif opt == Telnet.TTYPE and cmd == Telnet.DONT:
            # Honor the server's request to stop TTYPE negotiation and reset
            # the cycling state, as if the client had just connected
            self.ttype_disabled = True
            self.ttype_count = 0
            asyncio.create_task(self.send_command(Telnet.WONT, Telnet.TTYPE))
        elif opt == Telnet.NEW_ENVIRON and cmd == Telnet.DO:
            if not self.new_environ_enabled:
                self.new_environ_enabled = True
                self.new_environ_generation += 1
                asyncio.create_task(self.enable_new_environ(self.new_environ_generation))
        elif opt == Telnet.NEW_ENVIRON and cmd == Telnet.DONT:
            self.new_environ_enabled = False
            self.new_environ_generation += 1
            asyncio.create_task(self.send_command(Telnet.WONT, Telnet.NEW_ENVIRON))
        elif opt == Telnet.NAWS and cmd == Telnet.DO:
            asyncio.create_task(self.send_naws())
        elif opt == Telnet.CHARSET and cmd == Telnet.DO:
            asyncio.create_task(self.send_command(Telnet.WILL, Telnet.CHARSET))
        elif opt == Telnet.CHARSET and cmd == Telnet.WILL:
            asyncio.create_task(self.send_command(Telnet.DO, Telnet.CHARSET))
        elif opt == Telnet.COMPRESS2 and cmd == Telnet.WILL:
            asyncio.create_task(self.send_command(Telnet.DO, Telnet.COMPRESS2))

    def handle_subnegotiation(self, opt, data):
        if opt == Telnet.GMCP:
            self.gmcp.handle(data)
        elif opt == Telnet.COMPRESS2:
            self.compressing = True
            self.decompressor = zlib.decompressobj()
        elif opt == Telnet.TTYPE and len(data) > 0 and data[0] == Telnet.SEND:
            if self.ttype_disabled:
                return
            self.ttype_count += 1
            if self.ttype_count == 1:
                identity = f"DiscordMudClient (UID:{self.user_id})"
                packet = bytes([Telnet.IS]) + identity.encode('ascii', errors='ignore')
            elif self.ttype_count == 2:
                packet = bytes([Telnet.IS]) + mnes.TERMINAL_TYPE.encode('ascii')
            else:
                packet = bytes([Telnet.IS]) + f"MTTS {mnes.MTTS_BITVECTOR}".encode('ascii')
            asyncio.create_task(self.send_subnegotiation(Telnet.TTYPE, packet))
        elif opt == Telnet.NEW_ENVIRON:
            if not self.new_environ_enabled:
                return
            requested = mnes.requested_variables(data)
            if requested is None:
                return
            known = dict(self.mnes_variables())
            if requested:
                requested = [n.decode('ascii', errors='ignore') if isinstance(n, bytes) else n for n in requested]
            else:
                requested = list(known)
            entries = [(name, known[name]) for name in requested if name in known]
            if entries:
                packet = bytes([mnes.IS]) + mnes.encode_entries(entries)
                asyncio.create_task(self.send_new_environ_response(packet))
        elif opt == Telnet.CHARSET and len(data) > 0 and data[0] == Telnet.REQUEST:
            try:
                # RFC 2066: The first byte after REQUEST is the separator
                separator_byte = data[1:2]
                if not separator_byte:
                    return
                separator = separator_byte.decode('ascii')
                charsets_raw = data[2:].decode('ascii', errors='ignore')
                requested_charsets = [c.strip().upper() for c in charsets_raw.split(separator)]

                match = None
                for name, codec in SUPPORTED_CHARSETS:
                    if name in requested_charsets:
                        match = (name, codec)
                        break

                if match:
                    name, codec = match
                    if self.set_encoding(codec):
                        packet = bytes([Telnet.ACCEPTED]) + name.encode('ascii')
                        asyncio.create_task(self.send_subnegotiation(Telnet.CHARSET, packet))
                    else:
                        packet = bytes([Telnet.REJECTED])
                        asyncio.create_task(self.send_subnegotiation(Telnet.CHARSET, packet))
                else:
                    packet = bytes([Telnet.REJECTED])
                    asyncio.create_task(self.send_subnegotiation(Telnet.CHARSET, packet))
            except Exception:
                pass

    def escape_iac(self, data: bytes) -> bytes:
        return data.replace(b'\xff', b'\xff\xff')

    async def safe_send(self, data):
        if data and self.session:
            self.session.notify_activity()
        try:
            self.writer.write(data)
            await asyncio.wait_for(self.writer.drain(), timeout=ANSI_TIMEOUT)
        except Exception as e:
            self.client.log_event(self.user_id, self.username, f"Telnet write failed: {e}")
            await self.client.close_session(self.user_id, reason=f"Could not send data to the MUD ({type(e).__name__}: {e or 'timed out'}).")

    async def send_command(self, cmd, opt=None):
        if opt is not None:
            packet = bytes([Telnet.IAC, cmd, opt])
        else:
            packet = bytes([Telnet.IAC, cmd])
        await self.safe_send(packet)

    async def send_subnegotiation(self, opt, data: bytes):
        packet = bytes([Telnet.IAC, Telnet.SB, opt]) + \
                 self.escape_iac(data) + \
                 bytes([Telnet.IAC, Telnet.SE])
        await self.safe_send(packet)

    async def send_text(self, text: str, transliterate: bool = True):
        if TRANSLITERATE and transliterate:
            text = transliterate_emojis(text)
        data = text.encode(self.encoding, errors='ignore')
        packet = self.escape_iac(data)
        await self.safe_send(packet)

    async def send_naws(self, width=80, height=150):
        if not (NAWS_MIN <= width <= NAWS_MAX) or not (NAWS_MIN <= height <= NAWS_MAX):
            raise ValueError(f"Terminal dimensions must be between {NAWS_MIN} and {NAWS_MAX}")

        w_hi, w_lo = divmod(width, 256)
        h_hi, h_lo = divmod(height, 256)
        data = bytes([w_hi, w_lo, h_hi, h_lo])
        await self.send_subnegotiation(Telnet.NAWS, data)
