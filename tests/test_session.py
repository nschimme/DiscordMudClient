# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
import sys
import os
import re
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
_discord = MagicMock()
sys.modules.setdefault('discord', _discord)
sys.modules.setdefault('discord.ui', _discord.ui)
sys.modules.setdefault('discord.ext', _discord.ext)
sys.modules.setdefault('discord.ext.commands', _discord.ext.commands)
sys.modules.setdefault('discord.app_commands', _discord.app_commands)

# The worker catches discord.HTTPException; give the mock a real exception
# class so rate-limit handling can be tested
class _HTTPException(Exception):
    status = 0

# The discord mock may already be registered by another test module's import
sys.modules['discord'].HTTPException = _HTTPException


class RateLimitError(_HTTPException):
    def __init__(self):
        super().__init__('rate limited')
        self.status = 429


from src.session import MudSession, SessionManager
from src.utils import neutralize_code_fences, escape_discord_markdown


class FakeChannel:
    def __init__(self):
        self.sent = []

    async def send(self, content, **kwargs):
        self.sent.append(content)
        return MagicMock()


class RateLimitedChannel(FakeChannel):
    """Fails the configured 1-based send indices with a 429."""
    def __init__(self, fail_indices):
        super().__init__()
        self.fail_indices = set(fail_indices)
        self.send_count = 0

    async def send(self, content, **kwargs):
        self.send_count += 1
        if self.send_count in self.fail_indices:
            raise RateLimitError()
        return await super().send(content, **kwargs)


class ForbiddenError(_HTTPException):
    def __init__(self):
        super().__init__('forbidden')
        self.status = 403


class ForbiddenChannel(FakeChannel):
    """Fails the configured 1-based send indices with a non-429 error."""
    def __init__(self, fail_indices):
        super().__init__()
        self.fail_indices = set(fail_indices)
        self.send_count = 0

    async def send(self, content, **kwargs):
        self.send_count += 1
        if self.send_count in self.fail_indices:
            raise ForbiddenError()
        return await super().send(content, **kwargs)


class BellDuringSendChannel(FakeChannel):
    """Runs a callback once, while the first send is in flight."""
    def __init__(self):
        super().__init__()
        self.on_first_send = lambda: None
        self.rung = False

    async def send(self, content, **kwargs):
        if not self.rung:
            self.rung = True
            if self.on_first_send:
                self.on_first_send()
        return await super().send(content, **kwargs)


class TestWorkerFooterLinks(unittest.IsolatedAsyncioTestCase):
    async def _run_session(self, buffer):
        client = SimpleNamespace(
            is_shutting_down=False,
            log_event=lambda *a: None,
            session_manager=SimpleNamespace(get=lambda uid: None),
        )
        manager = SessionManager(client)
        channel = FakeChannel()
        session = MudSession(manager, 7, None, None, channel, 'tester')
        try:
            session.buffer = buffer
            await session.msg_queue.put('go')
            await asyncio.sleep(0.4)
            return channel.sent
        finally:
            session.stop()

    async def test_osc_href_and_plain_url_both_in_footer(self):
        sent = await self._run_session(
            'click \x1b]8;;https://example.com\x07here\x1b]8;;\x07 plain https://other.com'
        )
        self.assertTrue(sent)
        msg = sent[0]
        self.assertIn('click here plain https://other.com', msg)
        self.assertIn('\U0001f517 https://example.com', msg)
        self.assertIn('\U0001f517 https://other.com', msg)
        self.assertNotIn('\x1b', msg)

    async def test_invalid_href_stays_plain(self):
        sent = await self._run_session(
            'mail \x1b]8;;javascript:alert(1)\x07text\x1b]8;;\x07'
        )
        self.assertTrue(sent)
        msg = sent[0]
        self.assertIn('mail text', msg)
        self.assertNotIn('\U0001f517', msg)

    async def test_duplicate_href_not_listed_twice(self):
        sent = await self._run_session(
            '\x1b]8;;https://example.com\x07https://example.com\x1b]8;;\x07'
        )
        self.assertTrue(sent)
        self.assertEqual(sent[0].count('\U0001f517 https://example.com'), 1)

    async def test_buffer_fully_consumed_with_osc(self):
        client = SimpleNamespace(
            is_shutting_down=False,
            log_event=lambda *a: None,
            session_manager=SimpleNamespace(get=lambda uid: None),
        )
        manager = SessionManager(client)
        channel = FakeChannel()
        session = MudSession(manager, 7, None, None, channel, 'tester')
        try:
            session.buffer = 'click \x1b]8;;https://example.com\x07here\x1b]8;;\x07 done'
            await session.msg_queue.put('go')
            await asyncio.sleep(0.4)
            self.assertEqual(session.buffer, '')
            self.assertIn('click here done', channel.sent[0])
        finally:
            session.stop()

    async def test_mud_mention_is_neutralized(self):
        sent = await self._run_session('hello <@7> world')
        self.assertTrue(sent)
        self.assertIn('\u200b<@7>', sent[0])
        self.assertIsNone(re.search(r'(?<!\u200b)<@7>', sent[0]))

    async def test_code_fence_in_chunk_stays_closed(self):
        # A triple-backtick run in server text must not close the fenced
        # block early
        sent = await self._run_session('before ``` after')
        self.assertTrue(sent)
        msg = sent[0]
        self.assertTrue(msg.startswith('```ansi\n'))
        self.assertIn('``\u200b`', msg)
        # Only the opening and closing fences contain a triple-backtick run
        self.assertEqual(msg.count('```'), 2)

    async def test_whitespace_only_chunk_keeps_href(self):
        sent = await self._run_session('\x1b]8;;https://example.com\x07   \x1b]8;;\x07')
        self.assertTrue(sent)
        self.assertIn('\U0001f517 https://example.com', sent[0])
        self.assertNotIn('```ansi', sent[0])

    async def test_osc_only_buffer_terminates(self):
        client = SimpleNamespace(
            is_shutting_down=False,
            log_event=lambda *a: None,
            session_manager=SimpleNamespace(get=lambda uid: None),
        )
        manager = SessionManager(client)
        channel = FakeChannel()
        session = MudSession(manager, 7, None, None, channel, 'tester')
        try:
            session.buffer = '\x1b]0;title\x07'
            await session.msg_queue.put('go')
            await asyncio.sleep(0.3)
            self.assertEqual(session.buffer, '')
            self.assertEqual(channel.sent, [])
        finally:
            session.stop()


class TestWorkerRobustness(unittest.IsolatedAsyncioTestCase):
    def _make_session(self, channel):
        client = SimpleNamespace(
            is_shutting_down=False,
            log_event=lambda *a: None,
            session_manager=SimpleNamespace(get=lambda uid: None),
        )
        manager = SessionManager(client)
        return MudSession(manager, 7, None, None, channel, 'tester')

    async def test_overflow_links_survive_rate_limit(self):
        # URLs end with '/' so extract_urls' wrapped-URL healing does not
        # merge them across lines
        urls = ['https://link%d.example/' % i + 'a' * 179 + '/' for i in range(10)]
        buffer = 'body ' + 'x' * 200 + '\n' + '\n'.join('see ' + u for u in urls)
        channel = RateLimitedChannel(fail_indices={2})
        session = self._make_session(channel)
        try:
            session.buffer = buffer
            await session.msg_queue.put('go')

            real_sleep = asyncio.sleep

            async def fast_sleep(t):
                if t >= 5:
                    t = 0.01
                await real_sleep(t)

            with mock.patch('asyncio.sleep', fast_sleep):
                await asyncio.sleep(2.5)

            self.assertEqual(channel.send_count, 4)
            for url in urls:
                # URLs also appear in the code-block body; assert the
                # clickable footer line is delivered exactly once
                footer_line = f'\U0001f517 {url}'
                count = sum(1 for msg in channel.sent if footer_line in msg)
                self.assertEqual(count, 1, f'{url} footer delivered {count} times')
        finally:
            session.stop()

    async def test_overflow_links_survive_non429_error(self):
        urls = ['https://link%d.example/' % i + 'a' * 179 + '/' for i in range(10)]
        buffer = 'body ' + 'x' * 200 + '\n' + '\n'.join('see ' + u for u in urls)
        channel = ForbiddenChannel(fail_indices={2})
        session = self._make_session(channel)
        try:
            session.buffer = buffer
            await session.msg_queue.put('go')
            await asyncio.sleep(1.5)
            # The follow-up batch failed with a non-429 error and stayed
            # pending instead of being lost
            self.assertTrue(session.pending_overflow)
            # The next wake-up retries the pending lines
            await session.msg_queue.put('go')
            await asyncio.sleep(1.0)
            self.assertEqual(session.pending_overflow, [])
            for url in urls:
                footer_line = f'\U0001f517 {url}'
                count = sum(1 for msg in channel.sent if footer_line in msg)
                self.assertEqual(count, 1, f'{url} footer delivered {count} times')
        finally:
            session.stop()

    async def test_bell_preserved_across_rate_limit_retry(self):
        channel = RateLimitedChannel(fail_indices={1})
        session = self._make_session(channel)
        try:
            session.buffer = 'hello'
            session.bell_pending = True
            await session.msg_queue.put('go')

            real_sleep = asyncio.sleep

            async def fast_sleep(t):
                if t >= 5:
                    t = 0.01
                await real_sleep(t)

            with mock.patch('asyncio.sleep', fast_sleep):
                await asyncio.sleep(1.0)
            # The rate-limited send is retried and the mention is preserved
            self.assertEqual(len(channel.sent), 1)
            self.assertIn('<@7>', channel.sent[0])
            self.assertFalse(session.bell_pending)
            self.assertEqual(session.buffer, '')
        finally:
            session.stop()

    async def test_bell_preserved_across_non429_error(self):
        channel = ForbiddenChannel(fail_indices={1})
        session = self._make_session(channel)
        try:
            session.buffer = 'hello'
            session.bell_pending = True
            await session.msg_queue.put('go')
            await asyncio.sleep(1.0)
            # The failed send must not consume the bell mention
            self.assertTrue(session.bell_pending)
            self.assertEqual(session.buffer, 'hello')
            self.assertEqual(channel.sent, [])
            # A later successful send still notifies
            await session.msg_queue.put('go')
            await asyncio.sleep(1.0)
            self.assertEqual(len(channel.sent), 1)
            self.assertIn('<@7>', channel.sent[0])
            self.assertFalse(session.bell_pending)
            self.assertEqual(session.buffer, '')
        finally:
            session.stop()

    async def test_bell_during_send_is_not_lost(self):
        channel = BellDuringSendChannel()
        session = self._make_session(channel)
        channel.on_first_send = lambda: setattr(session, 'bell_pending', True)
        try:
            session.buffer = 'hello'
            await session.msg_queue.put('go')
            await asyncio.sleep(1.5)
            # The bell that arrived during the first send produced a second,
            # mention-only message instead of being silently dropped
            self.assertEqual(len(channel.sent), 2)
            self.assertIn('<@7>', channel.sent[1])
            self.assertFalse(session.bell_pending)
            self.assertEqual(session.buffer, '')
        finally:
            session.stop()

    async def test_footer_urls_markdown_escaped(self):
        sent = await self._run_session(
            'see https://example.com/[x](https://evil.com) end'
        )
        self.assertTrue(sent)
        msg = sent[0]
        self.assertIn('\\[x\\]', msg)
        self.assertIn('\U0001f517 https://example.com/\\[x\\](https://evil.com)', msg)

    async def test_advance_buffer_accounts_for_truncation(self):
        session = self._make_session(FakeChannel())
        try:
            # Normal case: consume the chunk prefix
            session.buffer = 'chunkremainder'
            session.advance_buffer(5, 0)
            self.assertEqual(session.buffer, 'remainder')
            self.assertEqual(session.buffer_offset, 5)

            # Partial front-truncation while the chunk was in flight
            session.buffer = 'yz'
            session.buffer_offset = 100
            session.advance_buffer(6, 95)
            self.assertEqual(session.buffer, 'z')
            self.assertEqual(session.buffer_offset, 101)

            # Truncation already dropped past the chunk: leave buffer alone
            session.buffer = 'abc'
            session.buffer_offset = 200
            session.advance_buffer(10, 180)
            self.assertEqual(session.buffer, 'abc')

            # Leading newlines after the chunk are consumed and accounted for
            session.buffer = 'chunk\n\nabc'
            session.buffer_offset = 0
            session.advance_buffer(5, 0)
            self.assertEqual(session.buffer, 'abc')
            self.assertEqual(session.buffer_offset, 7)
        finally:
            session.stop()

    async def _run_session(self, buffer):
        channel = FakeChannel()
        session = self._make_session(channel)
        try:
            session.buffer = buffer
            await session.msg_queue.put('go')
            await asyncio.sleep(0.4)
            return channel.sent
        finally:
            session.stop()


class TestTextHardening(unittest.TestCase):
    def test_code_fences_neutralized(self):
        self.assertEqual(neutralize_code_fences('a```b'), 'a``\u200b`b')
        self.assertEqual(neutralize_code_fences('``````'), '``\u200b``\u200b``')
        self.assertEqual(neutralize_code_fences('ab'), 'ab')
        self.assertEqual(neutralize_code_fences('``'), '``')

    def test_pipe_escaped(self):
        self.assertEqual(escape_discord_markdown('||x||'), '\\|\\|x\\|\\|')


if __name__ == '__main__':
    unittest.main()
