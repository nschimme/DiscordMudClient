# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
import sys
import os
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from src import mnes


class TestEscape(unittest.TestCase):
    def test_escape_ambiguous_bytes(self):
        self.assertEqual(mnes.escape(b'a\x00b\x01\x02\x03\xff'), b'a\x02\x00b\x02\x01\x02\x02\x02\x03\x02\xff')

    def test_escape_plain(self):
        self.assertEqual(mnes.escape(b'ABC'), b'ABC')

    def test_roundtrip(self):
        data = bytes([0, 1, 2, 3, 255]) + b'plain'
        self.assertEqual(mnes.unescape(mnes.escape(data)), data)


class TestEncode(unittest.TestCase):
    def test_encode_entries(self):
        expected = (bytes([mnes.VAR]) + b'CHARSET' + bytes([mnes.VAL]) + b'UTF-8'
                    + bytes([mnes.VAR]) + b'MTTS' + bytes([mnes.VAL]) + b'781')
        self.assertEqual(mnes.encode_entries([('CHARSET', 'UTF-8'), ('MTTS', '781')]), expected)

    def test_encode_entries_escapes(self):
        expected = bytes([mnes.VAR]) + b'X' + bytes([mnes.VAL]) + bytes([mnes.ESC, 0])
        self.assertEqual(mnes.encode_entries([('X', '\x00')]), expected)


class TestParse(unittest.TestCase):
    def test_parse_is(self):
        data = bytes([mnes.IS, mnes.VAR]) + b'CLIENT_NAME' + bytes([mnes.VAL]) + b'DiscordMudClient'
        command, items = mnes.parse_new_environ(data)
        self.assertEqual(command, mnes.IS)
        self.assertEqual(items, [('VAR', b'CLIENT_NAME'), ('VAL', b'DiscordMudClient')])

    def test_parse_send_multiple_vars(self):
        data = bytes([mnes.SEND, mnes.VAR]) + b'CHARSET' + bytes([mnes.VAR]) + b'MTTS'
        names = mnes.requested_variables(data)
        self.assertEqual(names, [b'CHARSET', b'MTTS'])

    def test_parse_bare_send(self):
        data = bytes([mnes.SEND])
        self.assertEqual(mnes.requested_variables(data), [])

    def test_parse_send_var_no_names(self):
        data = bytes([mnes.SEND, mnes.VAR])
        self.assertEqual(mnes.requested_variables(data), [])

    def test_parse_non_send(self):
        data = bytes([mnes.IS, mnes.VAR]) + b'X'
        self.assertIsNone(mnes.requested_variables(data))

    def test_parse_escaped_value(self):
        data = bytes([mnes.IS, mnes.VAR]) + b'X' + bytes([mnes.VAL]) + bytes([mnes.ESC, 0, mnes.ESC, 255])
        command, items = mnes.parse_new_environ(data)
        self.assertEqual(items[1], ('VAL', bytes([0, 255])))

    def test_parse_escaped_item_byte_not_a_boundary(self):
        # An escaped VAR byte inside a value must not split the item
        data = bytes([mnes.IS, mnes.VAR]) + b'X' + bytes([mnes.VAL]) + bytes([mnes.ESC, mnes.VAR, 0x41])
        command, items = mnes.parse_new_environ(data)
        self.assertEqual(items, [('VAR', b'X'), ('VAL', bytes([mnes.VAR, 0x41]))])

    def test_parse_empty(self):
        self.assertEqual(mnes.parse_new_environ(b''), (None, []))


class TestConstants(unittest.TestCase):
    def test_mtts_bitvector(self):
        self.assertEqual(mnes.MTTS_BITVECTOR, 1 | 4 | 8 | 256 | 512)

    def test_terminal_type(self):
        self.assertEqual(mnes.TERMINAL_TYPE, 'ANSI-TRUECOLOR')


if __name__ == '__main__':
    unittest.main()
