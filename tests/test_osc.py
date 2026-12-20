# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
import sys
import os
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from src.osc import parse_osc_sequences, valid_href


class TestValidHref(unittest.TestCase):
    def test_http(self):
        self.assertTrue(valid_href('http://example.com'))
        self.assertTrue(valid_href('https://example.com/path?q=1'))

    def test_http_without_host(self):
        self.assertFalse(valid_href('http://'))
        self.assertFalse(valid_href('https://'))
        self.assertFalse(valid_href('http://?q=1'))

    def test_uppercase_scheme(self):
        self.assertTrue(valid_href('HTTP://example.com'))
        self.assertTrue(valid_href('MAILTO:user@example.com'))

    def test_fragment_only_authority(self):
        self.assertFalse(valid_href('http://#fragment'))
        self.assertFalse(valid_href('http://?q=1'))

    def test_mailto_without_recipient(self):
        self.assertFalse(valid_href('mailto:?subject=x'))
        self.assertTrue(valid_href('mailto:user@example.com'))

    def test_mailto(self):
        self.assertTrue(valid_href('mailto:user@example.com'))

    def test_mailto_empty(self):
        self.assertFalse(valid_href('mailto:'))

    def test_other_scheme(self):
        self.assertFalse(valid_href('ftp://example.com'))
        self.assertFalse(valid_href('javascript:alert(1)'))

    def test_non_printable(self):
        self.assertFalse(valid_href('http://example.com/\x00'))
        self.assertFalse(valid_href('http://example.com/ space'))

    def test_malformed_ipv6_literal(self):
        self.assertFalse(valid_href('http://['))
        self.assertFalse(valid_href('https://[::'))

    def test_invalid_port(self):
        self.assertFalse(valid_href('http://example.com:bad'))
        self.assertFalse(valid_href('http://example.com:99999999'))

    def test_ipv6_literal(self):
        self.assertTrue(valid_href('http://[::1]/x'))
        self.assertTrue(valid_href('https://[fe80::1]:8080/'))

    def test_empty(self):
        self.assertFalse(valid_href(''))

    def test_angle_brackets(self):
        self.assertFalse(valid_href('https://x.example/<https://evil.example>'))
        self.assertFalse(valid_href('mailto:a@b.example><c@d.example'))


class TestParseOscSequences(unittest.TestCase):
    def test_plain_text(self):
        self.assertEqual(parse_osc_sequences('hello world'), ('hello world', []))

    def test_osc8_bel(self):
        text = 'click \x1b]8;;https://example.com\x07here\x1b]8;;\x07 end'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'click here end')
        self.assertEqual(hrefs, ['https://example.com'])

    def test_osc8_st(self):
        text = '\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'link')
        self.assertEqual(hrefs, ['https://example.com'])

    def test_osc8_with_id_param(self):
        text = '\x1b]8;id=42;https://example.com\x07text\x1b]8;;\x07'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'text')
        self.assertEqual(hrefs, ['https://example.com'])

    def test_osc8_uri_with_semicolon(self):
        text = '\x1b]8;;https://example.com/?a=1;b=2\x07text\x1b]8;;\x07'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(hrefs, ['https://example.com/?a=1;b=2'])

    def test_osc_payload_with_internal_esc(self):
        text = 'a\x1b]0;ti\x1bXtle\x07b'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'ab')
        self.assertEqual(hrefs, [])

    def test_osc_payload_with_consecutive_esc(self):
        text = 'a\x1b]0;\x1b\x1bX\x07b'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'ab')
        self.assertEqual(hrefs, [])

    def test_st_terminator_after_triple_esc(self):
        # The old regex could not match three consecutive ESCs before the
        # terminator and let the sequence leak into the output
        text = 'a\x1b]0;x\x1b\x1b\x1b\\b'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'ab')
        self.assertEqual(hrefs, [])

    def test_payload_with_trailing_esc_is_invalid(self):
        text = 'a\x1b]8;;http://x.example\x1b\x1b\\b'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'ab')
        self.assertEqual(hrefs, [])

    def test_unterminated_osc_with_internal_esc_dropped(self):
        clean, hrefs = parse_osc_sequences('abc\x1b]8;;http://x.example\x1b')
        self.assertEqual(clean, 'abc')
        self.assertEqual(hrefs, [])

    def test_invalid_href_kept_as_text(self):
        text = '\x1b]8;;ftp://example.com\x07text\x1b]8;;\x07'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'text')
        self.assertEqual(hrefs, [])

    def test_href_with_angle_brackets_not_collected(self):
        text = '\x1b]8;;https://x.example/<https://evil.example>\x07click\x1b]8;;\x07'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'click')
        self.assertEqual(hrefs, [])

    def test_other_osc_stripped(self):
        text = 'a\x1b]0;title\x07b'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'ab')
        self.assertEqual(hrefs, [])

    def test_unterminated_osc_dropped(self):
        text = 'abc\x1b]8;;https://example.com'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, 'abc')
        self.assertEqual(hrefs, [])

    def test_duplicate_hrefs(self):
        text = '\x1b]8;;https://a.com\x07x\x1b]8;;\x07\x1b]8;;https://a.com\x07y\x1b]8;;\x07'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(hrefs, ['https://a.com'])

    def test_sgr_passes_through(self):
        text = '\x1b[31mred\x1b[0m'
        clean, hrefs = parse_osc_sequences(text)
        self.assertEqual(clean, text)
        self.assertEqual(hrefs, [])


if __name__ == '__main__':
    unittest.main()
