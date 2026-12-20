# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
import sys
import os
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
_discord = MagicMock()
sys.modules.setdefault('discord', _discord)
sys.modules.setdefault('discord.ui', _discord.ui)
sys.modules.setdefault('discord.ext', _discord.ext)
sys.modules.setdefault('discord.ext.commands', _discord.ext.commands)
sys.modules.setdefault('discord.app_commands', _discord.app_commands)

from src.session import SessionManager


class SplitBufferOSC(unittest.TestCase):
    def setUp(self):
        self.manager = SessionManager.__new__(SessionManager)

    def _split(self, buf, extra_len=0):
        return self.manager.split_buffer(buf, extra_len=extra_len)

    def test_unterminated_osc_moves_to_next_chunk(self):
        # The unterminated OSC starts BEFORE the selected split point
        buf = 'x' * 1500 + '\x1b]8;;https://example.com' + '\n' + 'y' * 500
        chunk, remainder = self._split(buf)
        self.assertEqual(chunk, 'x' * 1500)
        self.assertEqual(remainder, '\x1b]8;;https://example.com' + '\n' + 'y' * 500)

    def test_terminated_osc_stays_with_its_text(self):
        url = 'https://example.com/' + 'a' * 60
        osc = '\x1b]8;;' + url + '\x07' + 'link' + '\x1b]8;;\x07'
        buf = 'a' * 1500 + '\n' + osc + '\n' + 'z' * 500
        chunk, remainder = self._split(buf)
        self.assertTrue(chunk.endswith(osc))
        self.assertNotIn('\x1b', chunk[:-len(osc)])
        self.assertEqual(remainder, 'z' * 500)

    def test_osc_st_terminator(self):
        osc = '\x1b]8;;https://e.com\x1b\\text\x1b]8;;\x1b\\'
        buf = 'x' * 1500 + '\n' + osc + '\n' + 'tail' * 100
        chunk, remainder = self._split(buf)
        self.assertTrue(chunk.endswith(osc))
        self.assertNotIn('\x1b', remainder)
        self.assertEqual(remainder, 'tail' * 100)

    def test_unterminated_osc_at_start_makes_progress(self):
        # Regression: an unterminated OSC at index 0 used to collapse
        # split_at to 0, returning an empty chunk forever (worker hang).
        buf = '\x1b]8;;https://example.com' + 'y' * 2500
        chunk, remainder = self._split(buf)
        self.assertTrue(chunk)
        self.assertNotEqual(chunk, buf)

    def test_st_terminator_split_across_chunks(self):
        # Newline falls between the ESC and backslash of an OSC ST
        # terminator: the whole OSC must stay in the next chunk.
        osc_open = '\x1b]8;;https://e.com\x1b'
        buf = 'x' * 1500 + '\n' + osc_open + '\n' + '\\' + 'z' * 500
        chunk, remainder = self._split(buf)
        self.assertEqual(chunk, 'x' * 1500 + '\n')
        self.assertTrue(remainder.startswith(osc_open))

    def test_plain_text_split_unchanged(self):
        buf = 'a' * 1500 + '\n' + 'b' * 500
        chunk, remainder = self._split(buf)
        self.assertEqual(chunk, 'a' * 1500)
        self.assertEqual(remainder, 'b' * 500)

    def test_terminated_dense_run_not_held_back(self):
        # Several openers sharing one terminator, entirely before the split:
        # the split must not be held back
        run = '\x1b]' * 3 + 'payload' + '\x07'
        buf = 'x' * 1850 + run + 'y' * 600
        chunk, remainder = self._split(buf)
        self.assertIn(run, chunk)
        self.assertNotIn('\x1b', remainder)
        self.assertEqual(remainder, 'y' * 564)

    def test_unterminated_dense_openers_split_at_last_opener(self):
        # Openers sharing an unterminated run: the split moves to the last
        # opener before the split point (then to the trailing ESC by the
        # last-ESC rule), keeping the unterminated OSC out of the chunk
        run = '\x1b]' * 4 + 'payload'
        buf = 'x' * 1850 + run + 'y' * 600
        chunk, remainder = self._split(buf)
        self.assertEqual(chunk, 'x' * 1850 + '\x1b]\x1b]')
        self.assertEqual(remainder, '\x1b]\x1b]payload' + 'y' * 600)


if __name__ == '__main__':
    unittest.main()
