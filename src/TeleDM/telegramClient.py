"""
telegramClient.py — Telethon-based async Telegram client for TeleDM
Handles:
- one-time user authentication (phone login)
- session reuse
- async file downloads with progress callbacks
- getting message & file info
"""

from __future__ import annotations

import atexit
import asyncio
import re

from collections import deque
from itertools import cycle
from pathlib import Path
from typing import Optional, Callable, Any
from urllib.parse import parse_qs, urlsplit

from telethon import TelegramClient as _TelethonClient, errors, functions, types, utils
from telethon.sessions import MemorySession
from telethon.tl.types import Message

from .utils import LogManager, get_session_dir, is_image_or_video
from .utils import ConfigManager


PARALLEL_REQUEST_SIZE = 512 * 1024
PARALLEL_REQUESTS = 4
PARALLEL_MIN_REMAINING = 8 * 1024 * 1024


class TelegramClient:
    """Async Telethon wrapper providing a clean API for the DownloadManager."""

    def __init__(self, api_id: int, api_hash: str, phone: str):
        # API credentials
        if not api_id or not api_hash or not phone:
            config_mgr = ConfigManager()
            stored_cfg = config_mgr.get_telegram_config()
            self.api_id = api_id or stored_cfg.api_id
            self.api_hash = api_hash or stored_cfg.api_hash
            self.phone = phone or stored_cfg.phone
        else:
            self.api_id = api_id
            self.api_hash = api_hash
            self.phone = phone

        self.logger = LogManager.get("TelegramClient")

        # Telethon session file stored inside app's session directory
        session_dir = Path(get_session_dir())
        session_dir.mkdir(parents=True, exist_ok=True)
        self.session_path = str(session_dir / "telethon")

        self.client: Optional[_TelethonClient] = None
        self.initialized = False

        # ensuring graceful exit
        atexit.register(lambda: asyncio.run(self.close()))

    # ----------------------------------------------------------------------
    # Initialization & Login
    # ----------------------------------------------------------------------

    async def initialize(self) -> bool:
        """
        Initialize Telethon client.
        If session exists → auto-login.
        If not → ask user for code (only on first run).
        """
        try:
            self.client = _TelethonClient(
                session=self.session_path,
                api_id=self.api_id,
                api_hash=self.api_hash,
            )

            await self.client.connect()

            if not await self.client.is_user_authorized():
                self.logger.info("No valid session found. Sending login code...")
                await self.client.send_code_request(self.phone)

                code = input("Enter the code you received on Telegram: ")
                await self.client.sign_in(self.phone, code)

                self.logger.info("Login successful. Session saved.")

            else:
                self.logger.info("Telethon session loaded. Logged in automatically.")

            self.initialized = True
            return True

        except errors.PhoneCodeInvalidError:
            self.logger.error("Invalid authentication code.")
            return False

        except Exception as e:
            self.logger.error(f"Error initializing Telegram client: {e}")    # TODO: handle corrupted/invalid session files
            return False

    # ----------------------------------------------------------------------
    # Download file
    # ----------------------------------------------------------------------

    async def list_joined_chats(self):
        if not self.initialized:
            raise RuntimeError("Connect to Telegram first.")
        chats = [
            (dialog.id, dialog.name, bool(getattr(dialog.entity, "forum", False)))
            async for dialog in self.client.iter_dialogs()
            if (dialog.is_group or dialog.is_channel) and not getattr(dialog.entity, "left", False)
        ]
        return sorted(chats, key=lambda chat: chat[1].casefold())

    async def open_files_link(self, link):
        if not self.initialized:
            raise RuntimeError("Connect to Telegram first.")

        link = link.strip()
        if link.startswith("@"):
            link = "https://t.me/" + link[1:]
        elif link.lower().startswith(("t.me/", "telegram.me/")):
            link = "https://" + link
        url = urlsplit(link)
        query = parse_qs(url.query, keep_blank_values=True)
        if url.scheme in ("http", "https") and url.hostname in ("t.me", "telegram.me"):
            parts = url.path.strip("/").split("/")
            if parts[0] == "s":
                parts = parts[1:]
        elif url.scheme == "tg" and url.netloc == "privatepost":
            parts = ["c", query.get("channel", [""])[0], query.get("post", [""])[0]]
        elif url.scheme == "tg" and url.netloc == "resolve":
            parts = [query.get("domain", [""])[0]]
        elif url.scheme == "tg" and url.netloc == "join":
            parts = ["joinchat", query.get("invite", [""])[0]]
        else:
            parts = []
        if not parts or any(key in query for key in ("start", "startapp", "startgroup", "direct")):
            raise ValueError("Paste a Telegram channel link or a message link from the Files channel.")

        private_id = None
        invite = None
        if parts[0] == "c" and len(parts) in (3, 4) and all(re.fullmatch(r"[1-9][0-9]{0,18}", p) for p in parts[1:]):
            private_id = int(parts[1])
        elif parts[0] == "joinchat" and len(parts) == 2:
            invite = parts[1]
        elif len(parts) == 1 and parts[0].startswith("+"):
            invite = parts[0][1:]

        if private_id is not None:
            if private_id > 2**63 - 1:
                raise ValueError("Invalid Telegram channel ID.")
            try:
                chat = await self.client.get_entity(types.PeerChannel(private_id))
            except (ValueError, errors.ChannelPrivateError) as exc:
                raise ValueError("Open the Files channel in Telegram and join it, then reopen this browser and paste its link.") from exc
        elif invite is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", invite):
                raise ValueError("Invalid Telegram invite link.")
            result = await self.client(functions.messages.CheckChatInviteRequest(invite))
            if not isinstance(result, types.ChatInviteAlready):
                raise ValueError("Join this Files channel in Telegram first, then reopen this browser and paste its link.")
            chat = result.chat
        elif (len(parts) <= 3 and parts[0] not in ("c", "joinchat", "addlist", "share")
              and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", parts[0]) and all(re.fullmatch(r"[1-9][0-9]*", part) for part in parts[1:])):
            chat = await self.client.get_entity("@" + parts[0])
        else:
            raise ValueError("Paste a Telegram channel link or a message link from the Files channel.")

        if not isinstance(chat, (types.Channel, types.Chat)):
            raise ValueError("This link opens a person or bot. Open the Files channel in Telegram and copy a message link there.")
        return utils.get_peer_id(chat), chat.title, bool(getattr(chat, "forum", False))

    async def list_topics(self, chat_id):
        if not self.initialized:
            raise RuntimeError("Connect to Telegram first.")
        chat = await self.client.get_input_entity(chat_id)
        get_topics = getattr(functions.messages, "GetForumTopicsRequest", None)
        if get_topics is None:
            get_topics = functions.channels.GetForumTopicsRequest
        topics = {}
        cursor = (None, 0, 0)
        seen_cursors = {cursor}
        while True:
            offset_date, offset_id, offset_topic = cursor
            result = await self.client(get_topics(chat, offset_date=offset_date, offset_id=offset_id, offset_topic=offset_topic, limit=100))
            page = [topic for topic in result.topics if getattr(topic, "title", None)]
            if not page:
                break
            topics.update((topic.id, topic.title) for topic in page)
            if len(topics) >= result.count:
                break
            last = page[-1]
            last_message = next((msg for msg in result.messages if msg.id == last.top_message), None)
            date = last.date if result.order_by_create_date or last_message is None else last_message.date
            cursor = (date, last.top_message, last.id)
            if cursor in seen_cursors:
                raise RuntimeError("Telegram repeated a page of topics. Try loading the chat again.")
            seen_cursors.add(cursor)
        return sorted(topics.items(), key=lambda topic: topic[1].casefold())

    async def iter_attachments(self, chat_id, topic_id):
        if not self.initialized:
            raise RuntimeError("Connect to Telegram first.")
        chat = await self.client.get_entity(chat_id)
        if getattr(chat, "noforwards", False):
            raise ValueError("This chat has Telegram's Restrict Saving Content enabled.")
        if topic_id is not None and not getattr(chat, "forum", False):
            raise ValueError("The selected chat does not have topics.")

        thread_id = topic_id if topic_id not in (None, 1) else None
        async for message in self.client.iter_messages(chat, reply_to=thread_id):
            if topic_id == 1 and getattr(message.reply_to, "forum_topic", False):
                continue
            if not isinstance(message.media, types.MessageMediaDocument) or message.noforwards:
                continue
            file = message.file
            if not file or getattr(message, "sticker", None) or getattr(message, "video", None):
                continue
            if is_image_or_video(file.name or f"attachment{file.ext or ''}", file.mime_type or ""):
                continue
            yield message.id, file.name, file.ext, file.size, getattr(message, "grouped_id", None)

    async def _matching_partial_size(self, message, path):
        document = getattr(message, "document", None)
        if document is None:
            return 0

        sample_size = 4096
        with path.open("rb") as stream:
            initial = path.stat()
            length = initial.st_size
            if not 0 < length < document.size:
                return 0

            offsets = {0, (length // 2 // sample_size) * sample_size, ((length - 1) // sample_size) * sample_size}
            for offset in sorted(offsets):
                stream.seek(offset)
                local = stream.read(min(sample_size, length - offset))
                remote = self.client.iter_download(
                    message.media, offset=offset, limit=1, request_size=sample_size, file_size=document.size
                )
                try:
                    chunk = await remote.__anext__()
                except StopAsyncIteration:
                    return 0
                finally:
                    await remote.close()
                if bytes(chunk[:len(local)]) != local:
                    return 0

            final = path.stat()
            if (initial.st_size, initial.st_mtime_ns) != (final.st_size, final.st_mtime_ns):
                return 0
            return length

    async def matching_partial_size(self, chat_id, message_id, path, expected_size):
        if not self.initialized:
            return 0
        try:
            message = await self.client.get_messages(entity=chat_id, ids=message_id)
            document = getattr(message, "document", None)
            if document is None or document.size != expected_size or getattr(message, "noforwards", False):
                return 0
            return await self._matching_partial_size(message, path)
        except (OSError, ValueError, errors.RPCError) as exc:
            self.logger.debug("Could not verify partial file %s: %s", path.name, exc)
            return 0

    async def _resume_document(self, message, path, downloaded, progress):
        total = message.document.size
        offset = downloaded - downloaded % 4096
        overlap = downloaded - offset
        self.logger.info("Resuming %s at %s of %s bytes", path.name, downloaded, total)
        with path.open("r+b") as stream:
            if stream.seek(0, 2) != downloaded:
                raise OSError(f"The partial file changed before it could be resumed: {path.name}")
            progress(downloaded, total)
            remote = self.client.iter_download(message.media, offset=offset, file_size=total)
            try:
                async for chunk in remote:
                    if overlap:
                        ignored = min(overlap, len(chunk))
                        chunk = chunk[ignored:]
                        overlap -= ignored
                    if not chunk:
                        continue
                    if downloaded + len(chunk) > total:
                        raise OSError("Telegram returned more bytes than expected.")
                    stream.write(chunk)
                    downloaded += len(chunk)
                    progress(downloaded, total)
            finally:
                await remote.close()

        if downloaded != total:
            raise OSError(f"Incomplete download: {downloaded:,} of {total:,} bytes.")

    async def _download_multi_connection_document(self, message, path, downloaded, progress):
        session = self.client.session
        if not session.auth_key:
            return downloaded, RuntimeError("No Telegram session is available for additional connections.")

        connections = []
        try:
            for _ in range(PARALLEL_REQUESTS - 1):
                transfer_session = MemorySession()
                transfer_session.set_dc(session.dc_id, session.server_address, session.port)
                transfer_session.auth_key = session.auth_key
                connections.append(_TelethonClient(
                    transfer_session, self.api_id, self.api_hash, receive_updates=False,
                    connection_retries=1, flood_sleep_threshold=0,
                ))
            connected = await asyncio.gather(*(connection.connect() for connection in connections), return_exceptions=True)
            for result in connected:
                if isinstance(result, BaseException):
                    return downloaded, result
            self.logger.info("Downloading %s over %s Telegram connections", path.name, PARALLEL_REQUESTS)
            return await self._download_parallel_document(message, path, downloaded, progress, clients=(self.client, *connections))
        finally:
            if connections:
                await asyncio.gather(*(connection.disconnect() for connection in connections), return_exceptions=True)

    async def _download_parallel_document(self, message, path, downloaded, progress, *, clients=None):
        """Fetch ahead with bounded concurrency and append only contiguous bytes."""
        total = message.document.size
        request_size = PARALLEL_REQUEST_SIZE
        start_offset = downloaded - downloaded % request_size
        offsets = iter(range(start_offset, total, request_size))
        pending = deque()
        senders = cycle(clients or (self.client,))

        async def fetch(client, offset):
            remote = client.iter_download(message.media, offset=offset, limit=1, request_size=request_size, file_size=total)
            try:
                chunk = await remote.__anext__()
            except BaseException:
                # Telethon can fail before its download iterator has acquired a sender.
                try:
                    await remote.close()
                except AttributeError:
                    pass
                raise

            await remote.close()
            if len(chunk) != min(request_size, total - offset):
                raise OSError(f"Telegram returned an incomplete chunk at byte {offset:,}.")
            return chunk

        def schedule_next():
            offset = next(offsets, None)
            if offset is not None:
                pending.append((offset, asyncio.create_task(fetch(next(senders), offset))))

        mode = "r+b" if downloaded else ("ab" if path.exists() else "xb")
        with path.open(mode) as stream:
            if stream.seek(0, 2) != downloaded:
                raise OSError(f"The destination changed before it could be downloaded: {path.name}")
            progress(downloaded, total)
            try:
                for _ in range(PARALLEL_REQUESTS):
                    schedule_next()
                while pending:
                    offset, task = pending[0]
                    try:
                        chunk = await task
                    except Exception as exc:
                        return downloaded, exc
                    pending.popleft()
                    new_data = chunk[downloaded - offset:]
                    stream.write(new_data)
                    downloaded += len(new_data)
                    progress(downloaded, total)
                    schedule_next()
            finally:
                for _, task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*(task for _, task in pending), return_exceptions=True)
        return downloaded, None

    async def download_file(
        self,
        chat_id: int,
        message_id: int,
        download_path: str,
        progress_cb: Optional[Callable[[int, int], Any]] = None,
        *,
        parallel: bool = False,
        multiple_connections: bool = False,
    ) -> bool:
        """
        Download a file from Telegram using chat_id + message_id.
        """

        if not self.initialized:
            raise RuntimeError("TelegramClient not initialized")

        try:
            msg: Message = await self.client.get_messages(entity=chat_id, ids=message_id)

            if not msg or not msg.media or getattr(msg, "noforwards", False):
                self.logger.error(f"Message {chat_id}:{message_id} has no downloadable media.")
                return False

            dst = Path(download_path)
            dst.parent.mkdir(parents=True, exist_ok=True)

            # Progress wrapper for Telethon
            def telethon_progress(current, total):
                try:
                    if progress_cb:
                        progress_cb(current, total)
                except Exception:
                    pass

            existing_size = dst.stat().st_size if dst.is_file() else 0
            if existing_size:
                existing_size = await self._matching_partial_size(msg, dst)
                if not existing_size:
                    raise OSError(f"The existing file could not be verified as a resumable copy: {dst.name}")

            parallel_complete = False
            if (parallel or multiple_connections) and msg.document and msg.document.size - existing_size >= PARALLEL_MIN_REMAINING:
                download = self._download_multi_connection_document if multiple_connections else self._download_parallel_document
                existing_size, failure = await download(msg, dst, existing_size, telethon_progress)
                parallel_complete = failure is None
                if failure is not None:
                    if isinstance(failure, errors.FloodError):
                        if not hasattr(failure, "seconds"):
                            raise failure
                        self.logger.info("Waiting %s seconds before resuming %s", failure.seconds, dst.name)
                        await asyncio.sleep(failure.seconds)
                    self.logger.info("Continuing %s with the standard downloader: %s", dst.name, failure)

            if not parallel_complete:
                if existing_size:
                    await self._resume_document(msg, dst, existing_size, telethon_progress)
                else:
                    with dst.open("ab" if dst.exists() else "xb") as stream:
                        if stream.tell():
                            raise OSError(f"The destination changed before the download could start: {dst.name}")
                        saved = await self.client.download_media(msg, file=stream, progress_callback=telethon_progress)
                        if saved is None:
                            return False
                    if msg.document and dst.stat().st_size != msg.document.size:
                        raise OSError(f"Incomplete download: {dst.name}")
            self.logger.info(f"Downloaded → {dst}")
            return True

        except Exception as e:
            self.logger.error(f"Download failed for {chat_id}:{message_id} — {e}")
            raise

    # ----------------------------------------------------------------------
    # File Info
    # ----------------------------------------------------------------------

    async def get_file_info(self, chat_id, message_id) -> Optional[dict]:
        if not self.initialized:
            raise RuntimeError("TelegramClient not initialized")

        try:
            msg = await self.client.get_messages(entity=chat_id, ids=message_id)
            if not msg or not msg.file or getattr(msg, "noforwards", False):
                return None

            return {
                "chat_id": chat_id,
                "message_id": message_id,
                "file_size": msg.file.size,
                "file_name": msg.file.name,
                "extension": msg.file.ext,
                "mime_type": msg.file.mime_type,
            }

        except Exception as e:
            self.logger.error(f"Error getting file info: {e}")
            return None

    # ----------------------------------------------------------------------
    # Cleanup
    # ----------------------------------------------------------------------

    async def close(self):
        try:
            if self.client:
                await self.client.disconnect()
            self.logger.info("Telethon client closed.")
        except Exception as e:
            self.logger.error(f"Error closing client: {e}")
