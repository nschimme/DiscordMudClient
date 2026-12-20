# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
import asyncio
import discord
from .config import MAX_BUFFER_SIZE, SESSION_CLOSE_TIMEOUT
from .protocol import TelnetProtocol
from .utils import extract_urls, suppress_discord_mentions, escape_discord_markdown, neutralize_code_fences
from .osc import parse_osc_sequences
from .editor import EditorManager

class MudSession:
    def __init__(self, manager, user_id, reader, writer, channel, username):
        self.manager = manager
        self.client = manager.client
        self.user_id = user_id
        self.reader = reader
        self.writer = writer
        self.channel = channel
        self.username = username
        self.protocol = TelnetProtocol(self.client, writer, user_id, username, session=self)
        self.echo_off = False
        self.bell_pending = False
        self.sending = False
        self.buffer = ""
        # Overflow link lines that failed with a non-429 error; retried on
        # later worker wake-ups instead of being lost
        self.pending_overflow = []
        # Stream coordinate of the buffer's first character; the listener
        # advances it when it truncates the buffer front while sending
        self.buffer_offset = 0
        self.msg_queue = asyncio.Queue()
        self.activity_event = asyncio.Event()
        self.worker_task = asyncio.create_task(self.worker())
        self.heartbeat_task = asyncio.create_task(self.gmcp_heartbeat())
        self.listener_task = None

        # Explicitly initialize the EditorManager to keep MudSession shape predictable
        self.editor_manager = EditorManager(self)

    def notify_activity(self):
        self.activity_event.set()
        self.activity_event.clear()

    def advance_buffer(self, consumed, offset):
        """
        Drop `consumed` characters that started at stream coordinate `offset`
        from the front of the buffer. Tolerates front-truncation performed by
        the listener while a chunk was in flight: if the region is already
        gone, the buffer is left untouched.
        """
        if consumed <= 0:
            return
        target = offset + consumed
        if target < self.buffer_offset:
            return
        drop = min(target - self.buffer_offset, len(self.buffer))
        self.buffer = self.buffer[drop:]
        stripped = len(self.buffer) - len(self.buffer.lstrip('\n'))
        self.buffer = self.buffer.lstrip('\n')
        self.buffer_offset += drop + stripped

    async def _send_link_lines(self, lines):
        """
        Send 🔗 link lines in batches under Discord's message limit.
        Rate-limited batches are retried in place. Lines belonging to a
        batch that fails with a non-429 HTTP error are returned so the
        caller can keep them pending instead of losing them.
        """
        failed_lines = []
        idx = 0
        while idx < len(lines):
            batch = ""
            batch_lines = []
            while idx < len(lines) and len(batch) + len(lines[idx]) < 1990:
                batch += lines[idx]
                batch_lines.append(lines[idx])
                idx += 1
            if not batch_lines:
                # A single line too long for any batch: send it truncated
                batch = lines[idx][:1990]
                batch_lines = [lines[idx]]
                idx += 1
            while True:
                try:
                    await self.channel.send(batch.strip(),
                                            allowed_mentions=discord.AllowedMentions.none())
                    break
                except discord.HTTPException as e:
                    if e.status != 429:
                        failed_lines.extend(batch_lines)
                        break
                    await asyncio.sleep(5)
        return failed_lines

    async def gmcp_heartbeat(self):
        try:
            while True:
                try:
                    await asyncio.wait_for(self.activity_event.wait(), timeout=45.0)
                except asyncio.TimeoutError:
                    if self.protocol and self.protocol.gmcp.enabled:
                        await self.protocol.gmcp.send("Core.Ping", self.protocol.gmcp.last_rtt)
                except Exception as e:
                    self.client.log_event(self.user_id, self.username, f"Heartbeat error: {e}")
                    await asyncio.sleep(5)
        except asyncio.CancelledError:
            pass

    async def worker(self):
        try:
            while True:
                await self.msg_queue.get()
                await asyncio.sleep(0.03)
                while not self.msg_queue.empty():
                    self.msg_queue.get_nowait()

                # Retry overflow link lines that failed with a non-429 error
                if self.pending_overflow:
                    self.pending_overflow = await self._send_link_lines(self.pending_overflow)

                while (self.buffer or self.bell_pending) and not self.client.is_shutting_down:
                    current_snapshot = self.buffer
                    snapshot_offset = self.buffer_offset

                    had_bell = self.bell_pending

                    # Reserve space for mention and a few potential links
                    mention = f" <@{self.user_id}> 🔔" if had_bell else ""
                    reserved_for_links = 400 # Reserve some space for links
                    extra_len = len(mention) + reserved_for_links

                    chunk, remainder = self.manager.split_buffer(current_snapshot, extra_len=extra_len)

                    # Strip OSC sequences and collect OSC 8 hrefs for this chunk
                    raw_chunk = chunk
                    chunk, osc_hrefs = parse_osc_sequences(chunk)

                    if not chunk.strip() and not self.bell_pending and not osc_hrefs:
                        self.advance_buffer(len(raw_chunk), snapshot_offset)
                        if not self.buffer: break
                        continue

                    # Extract URLs actually present in this chunk
                    chunk_urls = extract_urls(chunk)
                    for href in osc_hrefs:
                        if href not in chunk_urls:
                            chunk_urls.append(href)
                    chunk = suppress_discord_mentions(chunk)
                    chunk = neutralize_code_fences(chunk)
                    chunk_urls = [escape_discord_markdown(suppress_discord_mentions(u)) for u in chunk_urls]
                    final_links_text = ""
                    overflow_links = []
                    if chunk_urls:
                        # Add links one by one as long as we stay under the limit
                        for url in chunk_urls:
                            new_link = f"\n🔗 {url}"
                            if len(f"```ansi\n{chunk}\n```{mention}{final_links_text}{new_link}") < 1995:
                                final_links_text += new_link
                            else:
                                overflow_links.append(url)

                    if chunk.strip():
                        content = f"```ansi\n{chunk}\n```{mention}{final_links_text}"
                    else:
                        content = f"{mention}{final_links_text}".strip()

                    try:
                        self.sending = True
                        if content:
                            # Clear the bell before sending so a bell arriving
                            # during the send is not silently dropped
                            self.bell_pending = False
                            await self.channel.send(content,
                                                    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                                                                                             users=[discord.Object(id=self.user_id)]))

                        # Advance past the sent chunk, tolerating front-
                        # truncation of the buffer by the listener
                        self.advance_buffer(len(raw_chunk), snapshot_offset)

                        # Handle overflow links in follow-up messages.
                        # Rate-limited sends are retried in place; links that
                        # fail with a non-429 error stay pending for a later
                        # retry instead of being lost.
                        if overflow_links:
                            failed = await self._send_link_lines([f"🔗 {u}\n" for u in overflow_links])
                            if failed:
                                self.pending_overflow.extend(failed)
                        await asyncio.sleep(0.6)
                    except discord.HTTPException as e:
                        if e.status == 429:
                            # Restore the bell mention so the retry still notifies
                            self.bell_pending = had_bell or self.bell_pending
                            await asyncio.sleep(5)
                            continue
                        # Non-429 failure: keep the bell for the next attempt
                        self.bell_pending = had_bell or self.bell_pending
                        break
                    except Exception:
                        self.bell_pending = had_bell or self.bell_pending
                        break
                    finally:
                        self.sending = False
        except asyncio.CancelledError:
            pass
        except Exception as e:
            self.client.log_event(self.user_id, self.username, f"Worker error: {e}")

    def stop(self):
        if self.worker_task:
            self.worker_task.cancel()
        if self.heartbeat_task:
            self.heartbeat_task.cancel()
        if self.listener_task and self.listener_task != asyncio.current_task():
            self.listener_task.cancel()

class SessionManager:
    def __init__(self, client):
        self.client = client
        self.sessions = {}  # {user_id: MudSession}
        self.connecting = set()

    def get(self, user_id):
        return self.sessions.get(user_id)

    def is_connecting(self, user_id):
        return user_id in self.connecting

    def start_connecting(self, user_id):
        self.connecting.add(user_id)

    def stop_connecting(self, user_id):
        self.connecting.discard(user_id)

    async def close_session(self, user_id, reason=None):
        """
        Centralized session cleanup logic.
        If `reason` is given, the user is told about the disconnect (unless the bot is
        shutting down). Callers that already show their own message (/disconnect, shutdown)
        pass no reason.
        """
        session = self.sessions.pop(user_id, None)
        if not session:
            return

        self.client.log_event(user_id, session.username, f"Initiating session cleanup. Reason: {reason}")

        # Always end pending edit prompts so stale buttons can't be used; keep drafts.
        try:
            await session.editor_manager.end_all(reason or "session closed")
        except Exception as e:
            self.client.log_event(user_id, session.username, f"Error ending edit sessions: {e}")

        if reason and not self.client.is_shutting_down:
            try:
                await session.channel.send(f"⚠️ **Disconnected:** {reason}")
            except Exception as e:
                self.client.log_event(user_id, session.username, f"Failed to send disconnect notice: {e}")

        try:
            session.stop()
        except Exception as e:
            self.client.log_event(user_id, session.username, f"Error stopping worker: {e}")

        try:
            if session.writer:
                session.writer.close()
                try:
                    await asyncio.wait_for(session.writer.wait_closed(), timeout=SESSION_CLOSE_TIMEOUT)
                except asyncio.TimeoutError:
                    self.client.log_event(user_id, session.username, "SSL/Socket shutdown timed out. Force closing.")
                except Exception as e:
                    self.client.log_event(user_id, session.username, f"Error during wait_closed: {e}")
        except Exception as e:
            self.client.log_event(user_id, session.username, f"Error during writer.close: {e}")

        self.client.log_event(user_id, session.username, "Session cleanup complete.")

    def split_buffer(self, buf, extra_len=0):
        # Ensure limit is at least a reasonable minimum (e.g., 500) to avoid infinite loops
        # and stay within Discord's 2000 character limit.
        limit = max(500, 1900 - extra_len)
        if len(buf) <= limit:
            return buf, ""

        split_at = buf.rfind('\n', 0, limit)
        if split_at == -1 or split_at < 500:
            split_at = limit

        # If the chunk would end inside an unterminated OSC, move the
        # split to that sequence's opener so it stays intact in the next
        # chunk. Only the last opener before the split can matter: if its
        # sequence terminates before the split, no earlier one reaches past
        # it either, so a single forward scan decides
        idx = buf.rfind('\x1b]', 0, split_at)
        if idx != -1:
            inside = True
            j = idx + 2
            while j < len(buf):
                if buf[j] == '\x07':
                    inside = j >= split_at
                    break
                if buf[j] == '\x1b' and j + 1 < len(buf) and buf[j + 1] == '\\':
                    inside = j + 1 >= split_at
                    break
                j += 1
            if inside and idx > 0:
                split_at = idx

        last_esc = buf.rfind('\x1b', 0, split_at)
        if last_esc != -1:
            terminated = False
            if last_esc + 1 < len(buf) and buf[last_esc + 1] == ']':
                # OSC sequence: terminated by BEL or ESC \
                j = last_esc + 2
                while j < len(buf):
                    if buf[j] == '\x07':
                        if j < split_at:
                            terminated = True
                        break
                    if buf[j] == '\x1b' and j + 1 < len(buf) and buf[j + 1] == '\\':
                        if j + 1 < split_at:
                            terminated = True
                        break
                    j += 1
            else:
                for j in range(last_esc + 1, min(split_at + 10, len(buf))):
                    if 0x40 <= ord(buf[j]) <= 0x7E:
                        if j < split_at:
                            terminated = True
                        break
            if not terminated and last_esc > 0:
                split_at = last_esc

        return buf[:split_at], buf[split_at:].lstrip('\n')
