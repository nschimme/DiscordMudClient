# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
import sys
import os
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
_discord = MagicMock()
sys.modules.setdefault('discord', _discord)
sys.modules.setdefault('discord.ui', _discord.ui)
sys.modules.setdefault('discord.ext', _discord.ext)
sys.modules.setdefault('discord.ext.commands', _discord.ext.commands)
sys.modules.setdefault('discord.app_commands', _discord.app_commands)

from src.protocol import Telnet, TelnetProtocol, AnsiLayer, AnsiState
from src import mnes


class FakeWriter:
    def __init__(self):
        self.packets = []

    def write(self, data):
        self.packets.append(bytes(data))

    async def drain(self):
        pass


def make_protocol():
    client = SimpleNamespace(
        session_manager=SimpleNamespace(get=lambda uid: None),
        log_event=lambda *a: None,
        close_session=None,
        is_shutting_down=False,
    )
    writer = FakeWriter()
    protocol = TelnetProtocol(client, writer, 42, 'tester')
    return protocol, writer


def subneg(option, data):
    return bytes([Telnet.IAC, Telnet.SB, option]) + data + bytes([Telnet.IAC, Telnet.SE])


async def wait_for_packets(packets, count, timeout=2.0):
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while len(packets) < count and loop.time() < deadline:
        await asyncio.sleep(0.01)


class TestTtypeCycling(unittest.IsolatedAsyncioTestCase):
    async def test_cycle_identity_terminal_mtts(self):
        protocol, writer = make_protocol()
        for _ in range(3):
            protocol.feed(subneg(Telnet.TTYPE, bytes([Telnet.SEND])))
            await asyncio.sleep(0)
        self.assertEqual(len(writer.packets), 3)
        identity = writer.packets[0]
        self.assertIn(b'DiscordMudClient (UID:42)', identity)
        self.assertEqual(writer.packets[1], bytes([Telnet.IAC, Telnet.SB, Telnet.TTYPE, Telnet.IS]) + b'ANSI-TRUECOLOR' + bytes([Telnet.IAC, Telnet.SE]))
        self.assertEqual(writer.packets[2], bytes([Telnet.IAC, Telnet.SB, Telnet.TTYPE, Telnet.IS]) + b'MTTS 781' + bytes([Telnet.IAC, Telnet.SE]))

    async def test_dont_ttype_resets_cycle(self):
        protocol, writer = make_protocol()
        protocol.feed(subneg(Telnet.TTYPE, bytes([Telnet.SEND])))
        protocol.feed(subneg(Telnet.TTYPE, bytes([Telnet.SEND])))
        await wait_for_packets(writer.packets, 2)
        protocol.feed(bytes([Telnet.IAC, Telnet.DONT, Telnet.TTYPE]))
        await wait_for_packets(writer.packets, 3)
        self.assertEqual(writer.packets[2], bytes([Telnet.IAC, Telnet.WONT, Telnet.TTYPE]))
        # SEND is ignored while TTYPE is disabled by the server
        protocol.feed(subneg(Telnet.TTYPE, bytes([Telnet.SEND])))
        await asyncio.sleep(0.05)
        self.assertEqual(len(writer.packets), 3)
        # DO re-enables TTYPE and restarts the cycle with the identity
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.TTYPE]))
        await wait_for_packets(writer.packets, 4)
        protocol.feed(subneg(Telnet.TTYPE, bytes([Telnet.SEND])))
        await wait_for_packets(writer.packets, 5)
        self.assertIn(b'DiscordMudClient (UID:42)', writer.packets[4])


class TestNewEnviron(unittest.IsolatedAsyncioTestCase):
    async def test_do_announces_variables(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        await wait_for_packets(writer.packets, 2)
        self.assertTrue(writer.packets[0].startswith(bytes([Telnet.IAC, Telnet.WILL, Telnet.NEW_ENVIRON])))
        info = writer.packets[1]
        self.assertTrue(info.startswith(bytes([Telnet.IAC, Telnet.SB, Telnet.NEW_ENVIRON, mnes.INFO])))
        self.assertIn(b'CLIENT_NAME', info)
        self.assertIn(b'MTTS', info)
        self.assertIn(b'781', info)
        self.assertIn(b'ANSI-TRUECOLOR', info)

    async def test_send_named_var(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        await asyncio.sleep(0.05)
        writer.packets.clear()
        data = bytes([mnes.SEND, mnes.VAR]) + b'MTTS'
        protocol.feed(subneg(Telnet.NEW_ENVIRON, data))
        await asyncio.sleep(0)
        self.assertEqual(len(writer.packets), 1)
        self.assertTrue(writer.packets[0].startswith(bytes([Telnet.IAC, Telnet.SB, Telnet.NEW_ENVIRON, mnes.IS])))
        self.assertIn(b'MTTS', writer.packets[0])
        self.assertIn(b'781', writer.packets[0])

    async def test_send_bare_returns_all(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        await asyncio.sleep(0.05)
        writer.packets.clear()
        protocol.feed(subneg(Telnet.NEW_ENVIRON, bytes([mnes.SEND])))
        await asyncio.sleep(0)
        self.assertEqual(len(writer.packets), 1)
        for name in (b'CHARSET', b'CLIENT_NAME', b'CLIENT_VERSION', b'MTTS', b'TERMINAL_TYPE'):
            self.assertIn(name, writer.packets[0])

    async def test_send_unknown_var_no_response(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        await asyncio.sleep(0.05)
        writer.packets.clear()
        data = bytes([mnes.SEND, mnes.VAR]) + b'IPADDRESS'
        protocol.feed(subneg(Telnet.NEW_ENVIRON, data))
        await asyncio.sleep(0)
        self.assertEqual(writer.packets, [])

    async def test_send_after_dont_no_response(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DONT, Telnet.NEW_ENVIRON]))
        protocol.feed(subneg(Telnet.NEW_ENVIRON, bytes([mnes.SEND])))
        await wait_for_packets(writer.packets, 1)
        self.assertEqual(writer.packets, [bytes([Telnet.IAC, Telnet.WONT, Telnet.NEW_ENVIRON])])

    async def test_dont_sends_wont(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        await wait_for_packets(writer.packets, 2)
        protocol.feed(bytes([Telnet.IAC, Telnet.DONT, Telnet.NEW_ENVIRON]))
        await wait_for_packets(writer.packets, 3)
        self.assertEqual(writer.packets[-1], bytes([Telnet.IAC, Telnet.WONT, Telnet.NEW_ENVIRON]))

    async def test_send_uservar_only_no_response(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        await asyncio.sleep(0.05)
        writer.packets.clear()
        protocol.feed(subneg(Telnet.NEW_ENVIRON, bytes([mnes.SEND, mnes.USERVAR])))
        await asyncio.sleep(0)
        self.assertEqual(writer.packets, [])

    async def test_charset_change_reannounces_variables(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        await wait_for_packets(writer.packets, 2)
        self.assertIn(b'CHARSET', writer.packets[1])
        self.assertIn(b'UTF-8', writer.packets[1])
        writer.packets.clear()
        self.assertTrue(protocol.set_encoding('cp437'))
        await wait_for_packets(writer.packets, 1)
        self.assertTrue(writer.packets[0].startswith(bytes([Telnet.IAC, Telnet.SB, Telnet.NEW_ENVIRON, mnes.INFO])))
        self.assertIn(b'CP437', writer.packets[0])

    async def test_charset_change_without_new_environ_sends_nothing(self):
        protocol, writer = make_protocol()
        self.assertTrue(protocol.set_encoding('cp437'))
        await asyncio.sleep(0.05)
        self.assertEqual(writer.packets, [])

    async def test_announce_task_disabled_before_running(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        await wait_for_packets(writer.packets, 2)
        writer.packets.clear()
        self.assertTrue(protocol.set_encoding('cp437'))
        # DONT is processed before the scheduled announcement task runs
        protocol.feed(bytes([Telnet.IAC, Telnet.DONT, Telnet.NEW_ENVIRON]))
        await wait_for_packets(writer.packets, 1)
        await asyncio.sleep(0.05)
        self.assertEqual(writer.packets, [bytes([Telnet.IAC, Telnet.WONT, Telnet.NEW_ENVIRON])])

    async def test_send_response_disabled_before_running(self):
        protocol, writer = make_protocol()
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        await wait_for_packets(writer.packets, 2)
        writer.packets.clear()
        protocol.feed(subneg(Telnet.NEW_ENVIRON, bytes([mnes.SEND, mnes.VAR]) + b'MTTS'))
        protocol.feed(bytes([Telnet.IAC, Telnet.DONT, Telnet.NEW_ENVIRON]))
        await wait_for_packets(writer.packets, 1)
        await asyncio.sleep(0.05)
        self.assertEqual(writer.packets, [bytes([Telnet.IAC, Telnet.WONT, Telnet.NEW_ENVIRON])])

    async def test_will_not_sent_when_disabled_before_running(self):
        protocol, writer = make_protocol()
        # DONT is processed before the scheduled enable task runs, so the
        # client must not answer its own DONT with a WILL
        protocol.feed(bytes([Telnet.IAC, Telnet.DO, Telnet.NEW_ENVIRON]))
        protocol.feed(bytes([Telnet.IAC, Telnet.DONT, Telnet.NEW_ENVIRON]))
        await wait_for_packets(writer.packets, 1)
        await asyncio.sleep(0.05)
        self.assertEqual(writer.packets, [bytes([Telnet.IAC, Telnet.WONT, Telnet.NEW_ENVIRON])])


class TestFeed(unittest.TestCase):
    def test_osc_survives_ansi_layer(self):
        protocol, _ = make_protocol()
        result = protocol.feed(b'click \x1b]8;;https://x\x07here\x1b]8;;\x07')
        self.assertEqual(result, 'click \x1b]8;;https://x\x07here\x1b]8;;\x07')

    def test_unterminated_osc_capped(self):
        protocol, _ = make_protocol()
        self.assertEqual(protocol.feed(b'\x1b]8;;' + b'a' * 5000), '')
        self.assertLessEqual(len(protocol.ansi.current_ansi), 4096)
        self.assertEqual(protocol.feed(b'\x07'), '')
        self.assertEqual(protocol.feed(b'x'), 'x')

    def test_standalone_bell_still_rings(self):
        session = MagicMock()
        session.bell_pending = False
        client = SimpleNamespace(
            session_manager=SimpleNamespace(get=lambda uid: None),
            log_event=lambda *a: None,
        )
        protocol = TelnetProtocol(client, FakeWriter(), 1, 'tester', session=session)
        protocol.feed(b'\x07')
        self.assertTrue(session.bell_pending)

    def test_non_csi_escape_passes_through(self):
        protocol, _ = make_protocol()
        result = protocol.feed(b'a\x1bMb')
        self.assertEqual(result, 'a\x1bMb')

    def test_bel_terminates_after_internal_esc(self):
        protocol, _ = make_protocol()
        result = protocol.feed(b'\x1b]8;;https://x\x1b\x07y')
        self.assertEqual(result, '\x1b]8;;https://x\x1b\x07y')
        self.assertEqual(protocol.feed(b'z'), 'z')

    def test_sgr_transformed(self):
        protocol, _ = make_protocol()
        result = protocol.feed(b'\x1b[90mx')
        self.assertEqual(result, '\x1b[30mx')

    def test_osc_terminated_by_st_after_internal_esc(self):
        # ESC ESC \ must terminate the sequence even though the first ESC
        # is plain payload; the old state machine fell back to OSC and
        # swallowed the following text
        protocol, _ = make_protocol()
        result = protocol.feed(b'\x1b]0;x\x1b\x1b\\y')
        self.assertEqual(result, '\x1b]0;x\x1b\x1b\\y')
        self.assertEqual(protocol.feed(b'z'), 'z')

    def test_oversized_subnegotiation_discarded(self):
        protocol, _ = make_protocol()
        data = bytes([Telnet.IAC, Telnet.SB, Telnet.COMPRESS2]) + b'x' * 9000
        self.assertEqual(protocol.feed(data), '')
        self.assertFalse(protocol.compressing)
        # The terminator is consumed by the discard state
        self.assertEqual(protocol.feed(bytes([Telnet.IAC, Telnet.SE])), '')
        self.assertEqual(protocol.feed(b'hello'), 'hello')

    def test_oversized_subnegotiation_with_escaped_iac_discarded(self):
        protocol, _ = make_protocol()
        data = bytes([Telnet.IAC, Telnet.SB, Telnet.NAWS])
        data += b'y' * 8190 + bytes([Telnet.IAC, Telnet.IAC]) * 3
        data += bytes([Telnet.IAC, Telnet.SE])
        self.assertEqual(protocol.feed(data), '')
        self.assertEqual(protocol.feed(b'ok'), 'ok')

    def test_osc_esc_run_capped(self):
        # A long run of ESC bytes inside an OSC must not grow the ANSI
        # buffer without bound
        protocol, _ = make_protocol()
        protocol.feed(b'\x1b]8;;https://x')
        protocol.feed(b'\x1b' * 5000)
        self.assertLessEqual(len(protocol.ansi.current_ansi), AnsiLayer.MAX_OSC + 8)
        # The dropped sequence is still terminated by ESC \ and text flows
        self.assertEqual(protocol.feed(b'\x1b\\'), '')
        self.assertEqual(protocol.feed(b'y'), 'y')

    def test_osc_drop_terminates_on_esc_backslash(self):
        # After an oversized OSC is dropped, ESC ESC \ must still terminate
        # the drop so following text is delivered
        protocol, _ = make_protocol()
        protocol.feed(b'\x1b]8;;x' + b'a' * 4100)
        self.assertEqual(protocol.ansi.state, AnsiState.OSC_DROP)
        self.assertEqual(protocol.feed(b'\x1b\x1b\\'), '')
        self.assertEqual(protocol.feed(b'ok'), 'ok')


class TestCharset(unittest.TestCase):
    def test_charset_name_tracked(self):
        protocol, _ = make_protocol()
        self.assertEqual(protocol.charset_name, 'UTF-8')
        self.assertTrue(protocol.set_encoding('cp437'))
        self.assertEqual(protocol.charset_name, 'CP437')
        self.assertFalse(protocol.set_encoding('not-a-codec'))


if __name__ == '__main__':
    unittest.main()
