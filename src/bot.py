# Discord Mud Client
# Copyright (C) 2026 Nils Schimmelmann
# SPDX-License-Identifier: AGPL-3.0-or-later
# See LICENSE.md for the full license text.
import discord
from discord.ext import commands
import asyncio
import socket
import signal
from datetime import datetime
from .config import MUD_HOST, MUD_PORT, MUD_SCHEME, MUD_PATH, MAX_INPUT_LENGTH, MAX_BUFFER_SIZE, ANSI_TIMEOUT
from .protocol import Telnet, DecompressionError
from .session import MudSession, SessionManager
from .commands import MudCommands
from .utils import parse_mud_url, suppress_discord_mentions
from .connection import connect_mud

class DiscordMudClient(commands.Bot):
    def __init__(self, *args, **kwargs):
        # Using an obscure prefix since we want to only use Slash Commands,
        # but commands.Bot still requires one.
        super().__init__(command_prefix='\x00', help_command=None, *args, **kwargs)
        self.session_manager = SessionManager(self)
        self.is_shutting_down = False

    async def setup_hook(self):
        await self.add_cog(MudCommands(self))
        try:
            # Sync commands globally. Slash commands can take time to propagate in guilds,
            # but usually appear instantly in DMs.
            synced = await self.tree.sync()
            print(f"--- Synced {len(synced)} global slash commands ---")
        except Exception as e:
            print(f"--- Failed to sync slash commands: {e} ---")

    def log_event(self, user_id, username, message):
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{timestamp}] [User: {username} ({user_id})] {message}")

    async def on_ready(self):
        await self.change_presence(activity=discord.Game(name="DM to Play"))
        # Redundant sync to ensure everything is registered
        try:
            await self.tree.sync()
        except: pass
        print(f'--- DiscordMudClient Online as {self.user} ---')

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(self.shutdown()))

    async def shutdown(self):
        if self.is_shutting_down: return
        self.is_shutting_down = True
        self.log_event("SYSTEM", "CORE", "Shutdown signal received. Closing all sessions...")

        uids = list(self.session_manager.sessions.keys())

        async def notify_and_close(uid):
            session = self.session_manager.get(uid)
            if session:
                try:
                    await session.channel.send("🛑 **Bot Shutdown:** Bridge closing. Your session has ended.")
                except: pass
                await self.session_manager.close_session(uid)

        if uids:
            await asyncio.gather(*(notify_and_close(uid) for uid in uids), return_exceptions=True)

        await self.close()

    async def close_session(self, user_id, reason=None):
        """Helper to close session via manager."""
        await self.session_manager.close_session(user_id, reason=reason)

    async def mud_listener(self, user_id, channel, username):
        session = self.session_manager.get(user_id)
        if not session: return
        reason = "Connection closed by the MUD server."
        try:
            while True:
                data = await session.reader.read(8192)
                if not data:
                    self.log_event(user_id, username, "Connection closed by remote MUD host.")
                    break

                try:
                    raw_text = session.protocol.feed(data)
                    if raw_text or getattr(session, 'bell_pending', False):
                        if raw_text:
                            raw_text = suppress_discord_mentions(raw_text)
                            combined = session.buffer + raw_text
                            if session.sending:
                                new_buffer = combined[-MAX_BUFFER_SIZE * 4:]
                            else:
                                new_buffer = combined[-MAX_BUFFER_SIZE:]
                            # Track dropped characters so the worker can still
                            # advance past chunks that were partially truncated
                            session.buffer_offset += len(combined) - len(new_buffer)
                            session.buffer = new_buffer
                        await session.msg_queue.put(True)
                except DecompressionError as e:
                    self.log_event(user_id, username, f"Decompression error: {e}")
                    reason = "The compressed data stream from the MUD is corrupted."
                    break
        except (ConnectionResetError, BrokenPipeError):
            self.log_event(user_id, username, "Connection reset by peer.")
            reason = "Connection reset by the MUD server."
        except asyncio.CancelledError:
            # Session was closed by someone else (which reports its own reason).
            reason = None
        except Exception as e:
            self.log_event(user_id, username, f"Listener Error: {str(e)}")
            reason = f"Connection error: {e}"
        finally:
            await self.session_manager.close_session(user_id, reason=reason)

    async def init_session(self, user, channel, url=None):
        user_id = user.id
        display_name = str(user)

        if self.session_manager.get(user_id) or self.session_manager.is_connecting(user_id):
            return

        # Determine connection parameters
        if url:
            parsed = parse_mud_url(url)
            if not parsed:
                await channel.send("❌ Invalid URL format.")
                return
            protocol, host, port, path = parsed
        else:
            protocol = MUD_SCHEME
            host = MUD_HOST
            port = int(MUD_PORT)
            path = MUD_PATH

        if not host or not port:
            await channel.send("❌ Missing host or port.")
            return

        self.session_manager.start_connecting(user_id)

        # Display connection info
        conn_display = f"{protocol}://{host}:{port}{path if 'ws' in protocol else ''}"
        self.log_event(user_id, display_name, f"Attempting to connect to {conn_display}...")
        await channel.send(f"⏳ *Connecting to {conn_display}...*\n(Tip: Type `/` to see available Slash Commands)")

        async def on_warning(msg):
            self.log_event(user_id, display_name, msg)
            await channel.send(f"⚠️ *SSL verification failed. Continuing with unverified {protocol.upper()}.*")

        try:
            reader, writer = await connect_mud(protocol, host, port, path, on_warning=on_warning)
            session = MudSession(self.session_manager, user_id, reader, writer, channel, display_name)
            self.session_manager.sessions[user_id] = session

            # Check for encryption
            is_encrypted = False
            if protocol in ('telnets', 'wss'):
                is_encrypted = True
            elif hasattr(writer, 'get_extra_info'):
                # Handle both asyncio StreamWriter (returns SSL object or None)
                # and our WebSocket adapter (returns True/False)
                info = writer.get_extra_info('ssl_object')
                is_encrypted = bool(info)

            self.log_event(user_id, display_name, f"Successfully connected to MUD (Encrypted: {is_encrypted}).")

            await session.protocol.send_command(Telnet.WILL, Telnet.TTYPE)
            await session.protocol.send_command(Telnet.WILL, Telnet.NAWS)
            await session.protocol.send_naws()

            session.listener_task = asyncio.create_task(self.mud_listener(user_id, channel, display_name))
            self.session_manager.stop_connecting(user_id)

        except Exception as e:
            self.session_manager.stop_connecting(user_id)
            self.log_event(user_id, display_name, f"Connection failed: {str(e)}")
            if isinstance(e, ConnectionRefusedError):
                await channel.send("❌ Connection refused: The MUD server is likely down.")
            elif isinstance(e, (socket.timeout, asyncio.TimeoutError)):
                await channel.send("❌ Connection timed out.")
            else:
                await channel.send(f"❌ Could not connect: {type(e).__name__}")

    async def _send_to_session(self, session, content, message, is_edit):
        """Helper to send text and handle reactions."""
        # protocol.send_text calls safe_send which already handles logging
        # and closing the session on network errors.
        try:
            await session.protocol.send_text(content + "\n")
        except (UnicodeEncodeError, ValueError) as e:
            # Specific processing errors (e.g. encoding issues) should be logged
            # but don't necessarily require closing the entire session.
            self.log_event(session.user_id, session.username, f"Processing error for input: {e}")
            return
        except Exception as e:
            # Unexpected errors should be logged and re-raised to surface them
            self.log_event(session.user_id, session.username, f"Unexpected error sending input: {e}")
            raise

        if is_edit:
            try:
                await message.add_reaction("✅")
            except (discord.HTTPException, discord.Forbidden, discord.NotFound):
                # Non-critical: failing to react shouldn't break the main flow.
                pass

    def _is_text_attachment(self, attachment):
        """Helper to determine if an attachment is likely a text file."""
        if attachment.content_type:
            if attachment.content_type.startswith('text/') or attachment.content_type in ('application/json', 'application/xml'):
                return True
        if attachment.filename:
            ext = attachment.filename.lower().split('.')[-1]
            if ext in ('txt', 'md', 'py', 'js', 'json', 'xml', 'csv', 'log'):
                return True
        return False

    async def _handle_input(self, message, is_edit=False, before=None):
        if message.author.bot or self.is_shutting_down: return
        if message.guild: return

        user_id = message.author.id
        display_name = str(message.author)
        session = self.session_manager.get(user_id)

        # Don't handle edits if in password mode
        if is_edit and session and session.echo_off:
            return

        # If it's an edit, check if content actually changed before doing I/O
        if is_edit and before:
            before_attachment_ids = [a.id for a in before.attachments]
            after_attachment_ids = [a.id for a in message.attachments]
            if before.content == message.content and before_attachment_ids == after_attachment_ids:
                return

        # Intercept file uploads if there is an active edit session.
        # Check if they have an active edit session first, to see if they're uploading an edit.
        if session and hasattr(session, 'editor_manager') and session.editor_manager.active_sessions:
            text_attachments = [a for a in message.attachments if self._is_text_attachment(a)]
            if text_attachments:
                # We handle the first text attachment as an edit writeback.
                attachment = text_attachments[0]
                try:
                    content_bytes = await attachment.read()
                    # Pass off to editor manager. If it handles it, return early!
                    if await session.editor_manager.handle_file_upload(attachment.filename, content_bytes):
                        # Provide feedback if other text attachments were uploaded at the same time and ignored
                        if len(text_attachments) > 1:
                            ignored_names = ", ".join(f"`{a.filename}`" for a in text_attachments[1:])
                            await message.channel.send(
                                f"ℹ️ **Multiple files uploaded.** Processed `{attachment.filename}`, but other "
                                f"attachments ({ignored_names}) were ignored. Please upload files one at a time."
                            )
                        return
                except Exception as e:
                    self.log_event(user_id, display_name, f"Failed to read edit attachment: {e}")
                    # Surface the failure to the user so they know the upload was ignored
                    try:
                        await message.channel.send(
                            f"⚠️ **Attachment not processed.** There was an error reading "
                            f"`{attachment.filename}` and it was ignored. "
                            f"Please try re-uploading the file or use a different format."
                        )
                    except Exception:
                        # Avoid failing the handler due to notification issues
                        self.log_event(
                            user_id,
                            display_name,
                            f"Failed to notify user about edit attachment read error for "
                            f"{getattr(attachment, 'filename', 'unknown file')}."
                        )

        # Combine content and attachments while enforcing MAX_INPUT_LENGTH.
        # We check the message content first to short-circuit if it's already too long.
        if len(message.content) > MAX_INPUT_LENGTH:
            await message.channel.send(f"❌ Input too long (Max {MAX_INPUT_LENGTH} characters).")
            return

        full_content = message.content

        # Budget for attachments is whatever is left after message content
        remaining_budget = MAX_INPUT_LENGTH - len(full_content)

        if remaining_budget > 0:
            for attachment in message.attachments:
                if remaining_budget <= 0:
                    break

                if self._is_text_attachment(attachment) and attachment.size < 1024 * 50: # 50KB limit for safety
                    try:
                        content = await attachment.read()
                        decoded = content.decode('utf-8', errors='replace')

                        # Add a separator newline if we already have content
                        if full_content and not full_content.endswith('\n'):
                            decoded = "\n" + decoded

                        if len(decoded) > remaining_budget:
                            decoded = decoded[:remaining_budget]

                        if decoded:
                            full_content += decoded
                            remaining_budget -= len(decoded)
                    except Exception as e:
                        self.log_event(user_id, display_name, f"Failed to read attachment: {e}")

        if not full_content:
            return

        if session:
            if session.echo_off and not is_edit:
                # Password mode - only for new messages
                await message.channel.send("⚠️ **Security Warning:** Please use the `/password` command to enter your password instead of typing it directly.")

            await self._send_to_session(session, full_content, message, is_edit)
            return

        # Start a new session if they DM us and don't have one
        if not self.session_manager.is_connecting(user_id):
            await self.init_session(message.author, message.channel)

    async def on_message(self, message):
        await self._handle_input(message)

    async def on_message_edit(self, before, after):
        await self._handle_input(after, is_edit=True, before=before)
