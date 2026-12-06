"""
downloadManager.py — Fully async Download Manager for TeleDM

Features:
- asyncio.Queue for download scheduling
- async worker pool
- async database operations
- async Telegram client download
- correct retry logic
- async-safe speed tracking
- clean callbacks
"""

from __future__ import annotations

import asyncio
import os
import time
import re
import atexit
from contextlib import asynccontextmanager
from dataclasses import replace
from itertools import count
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Dict, Any

from .archiveVersions import ArchiveMatch, archive_test_identity, find_archive_matches
from .database import Database, DownloadRecord
from .utils import LogManager, ZIP_VOLUME_NAME, OTHER_ARCHIVE_VOLUME_NAME, archive_selection_key


class DownloadManager:
    """Async Download Manager for TeleDM."""

    def __init__(self, config: Dict[str, Any], telegram_client):
        self.logger = LogManager.get("DownloadManager")

        # External dependencies
        self.config = config
        self.telegram = telegram_client
        self.db = Database()

        # Config values
        self.max_concurrent = config["max_concurrent_downloads"]
        self.retry_attempts = config["retry_attempts"]
        self.retry_delay = config["retry_delay"]
        self.single_download_method = config.get("single_download_method", "parallel")
        self.download_path = Path(config["download_path"]).expanduser()
        self.library_path = config.get("library_path", "")
        self.download_path.mkdir(parents=True, exist_ok=True)

        # Queue + workers
        self.queue: asyncio.Queue = asyncio.Queue()
        self.queued_items = {}
        self.queue_paused = False
        self.queue_ready = asyncio.Event()
        self.queue_ready.set()
        self.destination_lock = asyncio.Lock()
        self.workers: list[asyncio.Task] = []
        self.busy_workers: set[asyncio.Task] = set()
        self.worker_loop = None
        self.running = False

        # Tracking info
        self.active: Dict[str, Dict] = {}
        self.speed: Dict[str, float] = {}
        self.start_times: Dict[str, float] = {}
        self.last_update: Dict[str, tuple] = {}

        # Callbacks
        self.progress_callbacks: Dict[str, Any] = {}
        self.status_callbacks: list[Any] = []

        # ensuring graceful exit
        atexit.register(lambda: asyncio.run(self.stop()))

    # -------------------------------------------------------------------------
    # LIFECYCLE METHODS
    # -------------------------------------------------------------------------

    async def start(self, *, output_dir=None):
        if self.running:
            return

        await self.db.connect()
        self.destination_lock = asyncio.Lock()
        self.queue = asyncio.Queue()
        self.queued_items.clear()
        self.queue_ready = asyncio.Event()
        if not self.queue_paused:
            self.queue_ready.set()
        self.running = True
        self.logger.info("DownloadManager started")

        try:
            await self._load_pending_downloads(output_dir)
        except Exception:
            await self.stop()
            raise

        if self.running:
            self.worker_loop = asyncio.get_running_loop()
            self._resize_workers()
            self.logger.info("Spawned %s async workers", len(self.workers))

    def apply_settings(self, *, download_path, max_concurrent, retry_attempts, retry_delay, single_download_method=None, library_path=None):
        self.download_path = Path(download_path).expanduser()
        self.max_concurrent = max_concurrent
        self.retry_attempts = retry_attempts
        self.retry_delay = retry_delay
        if single_download_method is not None:
            self.single_download_method = single_download_method
        if library_path is not None:
            self.library_path = library_path

        loop = self.worker_loop
        if loop is not None:
            loop.call_soon_threadsafe(self._resize_workers)

    def _resize_workers(self):
        if self.worker_loop is not asyncio.get_running_loop():
            return

        current = asyncio.current_task()
        for worker in reversed(tuple(self.workers)):
            if len(self.workers) <= self.max_concurrent:
                break
            if worker not in self.busy_workers:
                self.workers.remove(worker)
                if worker is not current:
                    worker.cancel()

        while len(self.workers) < self.max_concurrent:
            self.workers.append(asyncio.create_task(self._worker(), name="download-worker"))

    async def stop(self):
        if not self.running:
            return

        self.logger.info("Stopping DownloadManager...")

        self.running = False
        self.worker_loop = None

        # Cancel workers
        for w in self.workers:
            w.cancel()

        # Await their cancellation
        await asyncio.gather(*self.workers, return_exceptions=True)
        self.workers.clear()

        await self.db.close()
        self.logger.info("DownloadManager stopped")

    # -------------------------------------------------------------------------
    # PUBLIC API
    # -------------------------------------------------------------------------

    async def add_download(self, file_id, file_name, chat_id=None, message_id=None, metadata=None, *, output_dir=None, file_size=None, held=False):
        directory = self.download_path if output_dir is None else Path(output_dir).expanduser()
        path = str(directory / file_name)

        # Register in DB
        record_id = await self.db.add_download(
            file_id=file_id,
            file_name=file_name,
            download_path=path,
            chat_id=chat_id,
            message_id=message_id,
            metadata=metadata,
            file_size=file_size,
            skip_existing=True,
            held=held,
        )
        if record_id is None or held:
            return record_id

        item = {
            "id": record_id,
            "file_id": file_id,
            "file_name": file_name,
            "download_path": path,
            "chat_id": chat_id,
            "message_id": message_id,
            "retry_count": 0,
        }

        self._queue_item(item)
        self._notify("download_added", item)

        return record_id

    @staticmethod
    def _safe_attachment_name(name):
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "attachment"
        if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]", name.split(".")[0], re.IGNORECASE):
            name = f"_{name}"
        return name

    @staticmethod
    def _matches_existing_file(path, size):
        try:
            return size is not None and path.is_file() and path.stat().st_size == size
        except OSError:
            return False

    @staticmethod
    def _numbered_filename(name, number):
        if number == 1:
            return name
        volume = ZIP_VOLUME_NAME.fullmatch(name) or OTHER_ARCHIVE_VOLUME_NAME.fullmatch(name)
        stem, suffix = volume.groups() if volume else (Path(name).stem, Path(name).suffix)
        extra = f" ({number}){suffix}"
        return f"{stem[:max(1, 240 - len(extra))]}{extra}"

    @staticmethod
    def _folder_ordinals(directory):
        numbers = {1}
        for path in directory.iterdir():
            numbers.update(int(number) for number in re.findall(r" \(([0-9]{1,7})\)(?=\.|$)", path.name) if int(number) > 1)
        return numbers

    def _choose_destinations(self, directory, entries, reserved, *, partials=None, numbers=(1,)):
        """Choose one suffix for the whole set to keep archive volumes compatible."""
        partials = {} if partials is None else partials

        def assess(number):
            paths = [directory / self._numbered_filename(name, number) for _, name, _ in entries]
            reused = 0
            for (owner, _, size), path in zip(entries, paths):
                if reserved.get(path, set()) - {owner}:
                    return None
                if not path.exists():
                    continue
                if self._matches_existing_file(path, size):
                    reused += size
                    continue
                prefix = partials.get((owner, path), 0)
                if not prefix or not self._matches_existing_file(path, prefix):
                    return None
                reused += prefix
            return reused, paths

        best = None
        for number in sorted(numbers):
            option = assess(number)
            if option is not None and (best is None or option[0] > best[0]):
                best = option
        if best is not None and best[0] > 0:
            return best[1]
        for number in count(1):
            option = assess(number)
            if option is not None:
                return option[1]

    async def _find_partial_copies(self, chat_id, message_id, paths, size):
        if not size:
            return {}
        try:
            chat_id = int(chat_id)
        except (ValueError, TypeError):
            return {}
        found = {}
        for path in paths:
            try:
                if not path.is_file() or not 0 < path.stat().st_size < size:
                    continue
            except OSError:
                continue
            matched = await self.telegram.matching_partial_size(chat_id, message_id, path, size)
            if matched:
                found[path] = matched
        return found

    @staticmethod
    def _copy_library_partial(source, destination, length):
        """Publish a verified library prefix without replacing an existing download."""
        temporary = None
        try:
            before = source.stat()
            if before.st_size != length:
                return False
            with source.open("rb") as incoming, NamedTemporaryFile(dir=destination.parent, prefix=".teledm-", delete=False) as outgoing:
                temporary = Path(outgoing.name)
                remaining = length
                while remaining:
                    chunk = incoming.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        return False
                    outgoing.write(chunk)
                    remaining -= len(chunk)
            after = source.stat()
            if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
                return False
            if os.name == "nt":
                temporary.rename(destination)
            else:
                os.link(temporary, destination)
            return True
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _library_directory(self, output_directory):
        if not self.library_path:
            return None
        directory = Path(self.library_path).expanduser().resolve()
        return directory if directory != output_directory else None

    def _library_copy(self, library, names, size, reserved):
        if library is not None:
            for name in names:
                candidate = library / name
                if candidate not in reserved and self._matches_existing_file(candidate, size):
                    return candidate
        return None

    async def add_manual_download(self, chat_id, message_id, output_dir, file_name=None):
        if not self.running:
            raise RuntimeError("Connect to Telegram before adding a download.")
        info = await self.telegram.get_file_info(chat_id, message_id)
        if info is None:
            raise ValueError("Telegram did not return a downloadable file for that message.")

        file_id = f"{chat_id}_{message_id}"
        name = self._safe_attachment_name(file_name or info["file_name"] or f"attachment{info['extension'] or ''}")
        directory = Path(output_dir).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        size = info["file_size"]
        original = self._safe_attachment_name(info["file_name"]) if info["file_name"] else name
        library = self._library_directory(directory)
        numbers = self._folder_ordinals(directory)
        alternatives = [directory / self._numbered_filename(name, number) for number in sorted(numbers)]
        checked = await self._find_partial_copies(chat_id, message_id, alternatives, size)
        partials = {(file_id, path): length for path, length in checked.items()}
        async with self.destination_lock:
            reserved = {Path(path).resolve(): {owner} for path, owner in (await self.db.get_reserved_paths()).items()}
            candidate = directory / name
            if candidate not in reserved and self._matches_existing_file(candidate, size):
                return "existing", name
            library_copy = self._library_copy(library, (name, original), size, reserved)
            if library_copy is not None:
                return "existing", library_copy.name
            prior = await self.db.get_download(file_id)
            if prior is not None:
                return "duplicate", prior.file_name

            candidate, = self._choose_destinations(directory, [(file_id, name, size)], reserved, partials=partials, numbers=numbers)
            if self._matches_existing_file(candidate, size):
                return "existing", candidate.name

            record = await self.add_download(
                file_id, candidate.name, chat_id, message_id, metadata={"original_name": original}, output_dir=directory, file_size=size
            )
            return ("queued" if record is not None else "duplicate"), candidate.name

    async def queue_attachments(self, chat_id, topic_id, output_dir, *, check_versions=False):
        directory = Path(output_dir).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        library = self._library_directory(directory)
        batches = {}
        occurrences = {}
        async for message_id, original, extension, size, album_id in self.telegram.iter_attachments(chat_id, topic_id):
            if not self.running:
                raise RuntimeError("The download manager stopped while scanning Telegram.")

            file_id = f"{chat_id}_{message_id}"
            name = self._safe_attachment_name(original or f"attachment{extension or ''}")
            archive = archive_selection_key(name)
            if archive:
                series, layout, _ = archive
                album = album_id if layout in ("multipart rar", ".rar", ".7z") else None
                volume = (series, layout, album, name.casefold())
                occurrence = occurrences.get(volume, 0)
                occurrences[volume] = occurrence + 1
                batch = (series, layout, album, occurrence)
            else:
                batch = file_id
            batches.setdefault(batch, []).append((file_id, message_id, name, size))

        async with self.destination_lock:
            reserved = {Path(path).resolve(): {owner} for path, owner in (await self.db.get_reserved_paths()).items()}
            queued = skipped = 0
            for batch in batches.values():
                if not self.running:
                    raise RuntimeError("The download manager stopped while queuing files.")
                entries = [(file_id, name, size) for file_id, _, name, size in batch]
                destinations = self._choose_destinations(directory, entries, reserved)
                for (file_id, message_id, name, size), destination in zip(batch, destinations):
                    if self._matches_existing_file(destination, size) or self._library_copy(library, (name,), size, reserved) is not None:
                        skipped += 1
                        continue
                    record = await self.add_download(
                        file_id, destination.name, chat_id, message_id, metadata={"original_name": name},
                        output_dir=directory, file_size=size, held=True
                    )
                    if record is None:
                        skipped += 1
                    else:
                        reserved[destination] = {file_id}
                        queued += 1
        matches = []
        if check_versions and batches:
            ids = [file_id for batch in batches.values() for file_id, _, _, _ in batch]
            matches = await self.review_archive_versions(directory, ids)
        return queued, skipped, matches

    @staticmethod
    def _original_queued_name(record):
        original = (record.metadata or {}).get("original_name")
        if original:
            return Path(original).name
        name = Path(record.file_name).name
        prefix = f"{record.file_id}_"
        if name.startswith(prefix):
            return name[len(prefix):]
        if record.chat_id and archive_selection_key(name):
            return re.sub(rf"^{re.escape(str(record.chat_id))}_(?:album-?[0-9]+_)?", "", name, count=1)
        return name

    async def move_queue_to_download_folder(self, output_dir):
        """Redirect existing queue entries while leaving active transfers and files on disk alone."""
        directory = Path(output_dir).expanduser().resolve()
        async with self.destination_lock:
            if not self.running:
                raise RuntimeError("Connect to Telegram before moving the queue.")
            directory.mkdir(parents=True, exist_ok=True)
            records = await self.db.get_all_downloads()
            movable = {"held", "pending", "paused", "possible_duplicate", "failed"}
            reserved = {}
            old_rows = []
            split_groups = set()
            for record in records:
                if not record.download_path:
                    continue
                path = Path(record.download_path)
                if path.parent == directory:
                    if record.status in movable or record.status == "downloading":
                        reserved.setdefault(path, set()).add(record.id)
                elif record.status in movable:
                    key, is_volume = self._archive_context(record)
                    if is_volume:
                        split_groups.add(key)
                    old_rows.append((record, path, key))

            if not old_rows:
                return 0
            batches = {}
            for record, path, key in reversed(old_rows):
                batches.setdefault(key if key in split_groups else record.id, []).append((record, path))

            destinations = []
            numbers = self._folder_ordinals(directory)
            for batch in batches.values():
                entries = [(record.id, path.name, record.file_size) for record, path in batch]
                partials = {}
                for record, old_path in batch:
                    alternatives = (directory / self._numbered_filename(old_path.name, number) for number in numbers)
                    available = [path for path in alternatives if not (reserved.get(path, set()) - {record.id})]
                    checked = await self._find_partial_copies(record.chat_id, record.message_id, available, record.file_size)
                    partials.update({(record.id, path): length for path, length in checked.items()})
                paths = self._choose_destinations(directory, entries, reserved, partials=partials, numbers=numbers)
                for (record, _), target in zip(batch, paths):
                    reserved.setdefault(target, set()).add(record.id)
                    length = partials.get((record.id, target), 0)
                    progress = 100 * length / record.file_size if length else 0
                    destinations.append((target.name, str(target), progress, length, record.id, record.download_path))
            return await self.db.move_queued_destinations(destinations)

    async def check_download_folder(self, output_dir, *, file_ids=None, use_original_names=False):
        if not self.running:
            raise RuntimeError("Connect to Telegram before checking the queue.")
        directory = Path(output_dir).expanduser().resolve()
        if not directory.is_dir():
            raise ValueError(f"Download folder does not exist: {directory}")

        library = self._library_directory(directory)
        queued_status = {"held", "pending", "paused", "possible_duplicate"}
        selected = None if file_ids is None else set(file_ids)
        known_info = {}
        snapshot = await self.db.get_all_downloads()
        for record in snapshot:
            if record.status not in queued_status or not record.chat_id or not record.message_id:
                continue
            if selected is not None and record.file_id not in selected:
                continue
            original = self._original_queued_name(record)
            split = ZIP_VOLUME_NAME.fullmatch(original) or OTHER_ARCHIVE_VOLUME_NAME.fullmatch(original)
            stem = split[1] if split else Path(original).stem
            may_be_truncated = not (record.metadata or {}).get("original_name") and len(stem) in (100, 120)
            if record.file_size is not None and (
                not may_be_truncated or self._matches_existing_file(directory / original, record.file_size)
                or self._matches_existing_file(directory / Path(record.file_name).name, record.file_size)
            ):
                continue
            try:
                chat_id = int(record.chat_id)
            except ValueError:
                continue
            info = await self.telegram.get_file_info(chat_id, record.message_id)
            if info:
                size = info["file_size"] if info["file_size"] is not None else record.file_size
                name = self._safe_attachment_name(info["file_name"]) if info["file_name"] else original
                known_info[record.id] = (name, size)

        numbers = self._folder_ordinals(directory)
        try:
            library_numbers = sorted(self._folder_ordinals(library)) if library is not None and library.is_dir() else (1,)
        except OSError as exc:
            self.logger.warning("Could not list the library folder: %s", exc)
            library_numbers = (1,)
        partials = {}
        library_partials = {}
        library_names = {}
        reuse_output = set()
        reserved_now = {Path(path).resolve(): owner for path, owner in (await self.db.get_reserved_paths()).items()}
        for record in snapshot:
            if record.status not in queued_status or (selected is not None and record.file_id not in selected):
                continue
            name, size = known_info.get(record.id, (self._original_queued_name(record), record.file_size))
            saved_name = Path(record.file_name).name
            names = tuple(dict.fromkeys((saved_name, *(self._numbered_filename(name, number) for number in library_numbers))))
            library_names[record.id] = names
            if not record.chat_id or not record.message_id or not size:
                continue
            alternatives = {directory / self._numbered_filename(name, number) for number in numbers}
            alternatives.add(directory / saved_name)
            available = [path for path in alternatives if reserved_now.get(path, record.file_id) == record.file_id]
            library_paths = [library / filename for filename in names] if library is not None else []
            library_paths = [path for path in library_paths if path not in reserved_now]
            if any(self._matches_existing_file(path, size) for path in available):
                reuse_output.add(record.id)
                continue
            if any(self._matches_existing_file(path, size) for path in library_paths):
                continue
            checked = await self._find_partial_copies(record.chat_id, record.message_id, (*available, *library_paths), size)
            for path, length in checked.items():
                if path.parent == library:
                    if length > library_partials.get(record.id, (None, 0))[1]:
                        library_partials[record.id] = path, length
                else:
                    partials[record.id, path] = length
                    reuse_output.add(record.id)

        async with self.destination_lock:
            if not self.running:
                raise RuntimeError("The download manager stopped while checking files.")
            records = await self.db.get_all_downloads()
            candidates = {}
            groups = {}
            has_volume = set()
            reserved = {}
            for record in records:
                if record.status in ("held", "pending", "paused", "possible_duplicate", "downloading") and record.download_path:
                    reserved.setdefault(Path(record.download_path).resolve(), set()).add(record.id)
                if record.status not in ("held", "pending", "paused", "possible_duplicate", "downloading", "completed"):
                    continue

                name, size = known_info.get(record.id, (self._original_queued_name(record), record.file_size))
                saved_name = Path(record.file_name).name
                saved = directory / saved_name
                original = directory / name
                archive_name = saved_name
                prefix = f"{record.file_id}_"
                if archive_name.startswith(prefix):
                    archive_name = archive_name[len(prefix):]
                archive = archive_selection_key(archive_name)
                if archive:
                    series, layout, is_volume = archive
                    key = (record.chat_id, str(Path(record.download_path or "").parent).casefold(), series, layout)
                    groups.setdefault(key, []).append((record, saved, original, size))
                    if is_volume:
                        has_volume.add(key)
                if record.status in queued_status and (selected is None or record.file_id in selected):
                    candidates[record.id] = (record, saved, original, size)

            # A split archive can move to its original names as a set when the local
            # volumes already use those names and the other destinations are free.
            use_original = set()
            strict_split = set()
            claimed = set()
            planned = {}
            for key, group in groups.items():
                if key not in has_volume:
                    continue
                ids = {record.id for record, _, _, _ in group}
                strict_split.update(ids)
                matched_original = any(saved != original and self._matches_existing_file(original, size)
                                       for _, saved, original, size in group)
                targets = {original for _, _, original, _ in group}
                compatible = len(targets) == len(group) and not (targets & claimed)
                compatible = compatible and all(not (reserved.get(target, set()) - ids) for target in targets)
                for record, saved, original, size in group:
                    if record.status in queued_status and record.id not in candidates and Path(record.download_path or "") != original:
                        compatible = False
                    if record.status == "downloading" and saved != original:
                        compatible = False
                    if record.status == "completed" and saved != original and not self._matches_existing_file(original, size):
                        compatible = False
                    if saved != original and original.exists() and not self._matches_existing_file(original, size):
                        verified = partials.get((record.id, original))
                        if not verified or not self._matches_existing_file(original, verified):
                            compatible = False
                    if saved != original and self._matches_existing_file(saved, size) and not self._matches_existing_file(original, size):
                        compatible = False
                if matched_original and compatible:
                    use_original.update(ids)
                    claimed.update(targets)
                    for record, _, original, _ in group:
                        reserved.setdefault(original, set()).add(record.id)
                elif (use_original_names or ids & reuse_output) and ids <= candidates.keys() and len(targets) == len(group):
                    # Keep any already downloaded volume with the rest of its set.
                    existing_saved = any(
                        saved != original and (self._matches_existing_file(saved, size) or partials.get((record.id, saved)))
                        for record, saved, original, size in group
                    )
                    if not existing_saved:
                        entries = [(record.id, original.name, size) for record, _, original, size in group]
                        destinations = self._choose_destinations(directory, entries, reserved, partials=partials, numbers=numbers)
                        for (record_id, _, _), destination in zip(entries, destinations):
                            planned[record_id] = destination
                            reserved.setdefault(destination, set()).add(record_id)

            found = []
            retargeted = []
            partial_progress = []
            unknown = 0
            resumed = 0
            for record, saved, original, size in candidates.values():
                if size is None:
                    unknown += 1
                names = library_names.get(record.id, (original.name, saved.name))
                library_copy = self._library_copy(library, names, size, reserved)
                if library_copy is not None:
                    found.append((library_copy.name, str(library_copy), size, size, record.id))
                    continue
                destination = planned.get(record.id)
                if (use_original_names or record.id in reuse_output) and record.id not in strict_split:
                    if not (reserved.get(saved, set()) - {record.id}) and self._matches_existing_file(saved, size):
                        destination = saved
                    else:
                        entries = [(record.id, original.name, size)]
                        destination, = self._choose_destinations(directory, entries, reserved, partials=partials, numbers=numbers)
                        saved_partial = partials.get((record.id, saved), 0)
                        choice_partial = partials.get((record.id, destination), 0)
                        if (saved_partial > choice_partial and not self._matches_existing_file(destination, size)
                                and not (reserved.get(saved, set()) - {record.id}) and self._matches_existing_file(saved, saved_partial)):
                            destination = saved
                        reserved.setdefault(destination, set()).add(record.id)
                if destination is None:
                    if record.id in use_original:
                        destination = original
                    elif not (reserved.get(saved, set()) - {record.id}) and (
                        Path(record.download_path or "") == saved or self._matches_existing_file(saved, size)
                    ):
                        destination = saved
                    if (destination is None or not self._matches_existing_file(destination, size)) and record.id not in strict_split:
                        if not (reserved.get(original, set()) - {record.id}) and self._matches_existing_file(original, size):
                            destination = original
                if destination is None:
                    continue
                if self._matches_existing_file(destination, size):
                    found.append((destination.name, str(destination), size, size, record.id))
                    continue

                length = partials.get((record.id, destination), 0)
                if length and not self._matches_existing_file(destination, length):
                    length = 0
                source, source_length = library_partials.get(record.id, (None, 0))
                if source is not None and source not in reserved and not destination.exists():
                    try:
                        if await asyncio.to_thread(self._copy_library_partial, source, destination, source_length):
                            length = source_length
                    except OSError as exc:
                        self.logger.warning("Could not reuse the library partial for %s: %s", destination.name, exc)

                stored_path = record.download_path
                if Path(stored_path or "") != destination:
                    stored_path = str(destination)
                    retargeted.append((destination.name, stored_path, record.id))
                progress = 100 * length / size if length else 0
                partial_progress.append((length, progress, record.id, stored_path))
                resumed += bool(length)

            sizes = [(size, record_id) for record_id, (_, size) in known_info.items() if size is not None]
            completed, moved = await self.db.reconcile_queued_files(found, retargeted, sizes, partial_progress)
            return len(candidates), completed, moved, unknown, resumed

    @staticmethod
    def _archive_context(record):
        name = Path(record.file_name).name
        prefix = f"{record.file_id}_"
        group_name = name[len(prefix):] if name.startswith(prefix) else name
        key = archive_selection_key(group_name)
        context = (record.chat_id, str(Path(record.download_path or "").parent).casefold(), key[:2] if key else None)
        return context, bool(key and key[2])

    async def _find_archive_versions(self, output_directory, rows, file_ids, statuses):
        directory = self._library_directory(output_directory) or output_directory
        if not directory.is_dir():
            return []
        selected = None if file_ids is None else set(file_ids)
        requests = []
        active_paths = set()
        source_volumes = set()
        approved_archives = set()

        for record in rows:
            context, is_volume = self._archive_context(record)
            if is_volume:
                source_volumes.add(context)
            if context[2] and (record.metadata or {}).get("duplicate_approved"):
                approved_archives.add(context)
        for record in rows:
            if record.status == "downloading" and record.download_path:
                active_paths.add(Path(record.download_path).resolve())
            if record.status not in statuses or (selected is not None and record.file_id not in selected):
                continue
            name = self._original_queued_name(record)
            saved_name = Path(record.file_name).name
            context, _ = self._archive_context(record)
            if context in approved_archives or (record.metadata or {}).get("duplicate_approved"):
                continue
            present = any(self._matches_existing_file(folder / filename, record.file_size)
                          for folder in (directory, output_directory) for filename in (name, saved_name))
            requests.append((record.file_id, name, context, present, context in source_volumes))

        return await asyncio.get_running_loop().run_in_executor(None, find_archive_matches, directory, requests, active_paths)

    async def review_archive_versions(self, output_dir, file_ids=None):
        directory = Path(output_dir).expanduser().resolve()
        rows = await self.db.get_all_downloads()
        matches = await self._find_archive_versions(directory, rows, file_ids, ("held", "possible_duplicate"))
        changes = []
        for match in matches:
            status = "skipped" if match.automatic else "possible_duplicate"
            reason = f"{match.local_paths[0].name}: {match.reason}"
            changes.extend((status, reason, file_id) for file_id in match.file_ids)
        async with self.destination_lock:
            changed = await self.db.mark_archive_matches(changes)
        updated = []
        for match in matches:
            accepted = [(file_id, name) for file_id, name in zip(match.file_ids, match.requested_names) if file_id in changed]
            if accepted:
                ids, names = zip(*accepted)
                updated.append(replace(match, file_ids=ids, requested_names=names))
        return updated

    @asynccontextmanager
    async def _review_database(self):
        if self.running:
            yield self.db
            return
        database = Database(self.db.db_path, register_cleanup=False)
        try:
            await database.connect()
            yield database
        finally:
            await database.close()

    async def get_downloads(self):
        async with self._review_database() as database:
            return await database.get_all_downloads()

    async def possible_duplicate_matches(self, output_dir):
        rows = await self.get_downloads()
        directory = Path(output_dir).expanduser().resolve()
        matches = await self._find_archive_versions(directory, rows, None, ("possible_duplicate",))
        shown = {file_id for match in matches for file_id in match.file_ids}
        unmatched = {}
        for record in rows:
            if record.status != "possible_duplicate" or record.file_id in shown:
                continue
            context, _ = self._archive_context(record)
            grouping = context if context[2] else record.file_id
            unmatched.setdefault(grouping, []).append(record)
        for records in unmatched.values():
            reason = "No current newer-archive match is available in the duplicate-check folder."
            previous = next((record.error_message for record in records if record.error_message), None)
            if previous:
                reason += f" Previous match: {previous}"
            matches.append(ArchiveMatch(
                tuple(record.file_id for record in records), tuple(record.file_name for record in records), (),
                "", False, reason, False,
            ))
        return matches

    async def get_archive_test_results(self, matches):
        def identify_matches():
            return {index: identity for index, match in enumerate(matches) if (identity := archive_test_identity(match)) is not None}

        identities = await asyncio.to_thread(identify_matches)
        if not identities:
            return {}
        async with self._review_database() as database:
            return await database.get_archive_test_results(identities)

    async def save_archive_test_results(self, results):
        async with self._review_database() as database:
            await database.save_archive_test_results(results)

    async def skip_possible_duplicates(self, matches):
        reasons = {}
        for match in matches:
            reason = "Skipped during duplicate review."
            if match.local_paths:
                reason = f"Newer local archive: {match.local_paths[0].name}"
            for file_id in match.file_ids:
                reasons[file_id] = reason
        async with self._review_database() as database:
            changed = await database.mark_archive_matches(
                [("skipped", reason, file_id) for file_id, reason in reasons.items()], review_only=True
            )
        return len(changed)

    async def approve_possible_duplicates(self, matches):
        file_ids = [file_id for match in matches for file_id in match.file_ids]
        async with self._review_database() as database:
            return await database.approve_possible_duplicates(file_ids)

    async def start_selected_downloads(self, file_ids, output_dir, *, skipped=()):
        directory = Path(output_dir).expanduser().resolve()
        directory.mkdir(parents=True, exist_ok=True)
        selected = set(file_ids)
        skip_ids = {file_id for match in skipped for file_id in match.file_ids} & selected
        remaining = [file_id for file_id in file_ids if file_id not in skip_ids]
        async with self.destination_lock:
            changes = [
                ("skipped", f"Newer local archive: {match.local_paths[0].name}", file_id)
                for match in skipped for file_id in match.file_ids if file_id in skip_ids
            ]
            await self.db.mark_archive_matches(changes)
            await self.db.transition_downloads(remaining, ("possible_duplicate", "skipped"), "held")

        if not remaining:
            return 0, 0, 0, len(skip_ids)
        _, completed, _, _, resumed = await self.check_download_folder(directory, file_ids=remaining, use_original_names=True)
        started = await self.start_held_downloads(remaining)
        return started, completed, resumed, len(skip_ids)

    async def start_held_downloads(self, file_ids):
        started = 0
        for file_id in file_ids:
            if not self.running:
                raise RuntimeError("Connect to Telegram before starting downloads.")
            record = await self.db.release_held_download(file_id)
            if record is not None:
                self._enqueue_record(record)
                started += 1
        return started

    def _queue_item(self, item):
        record_id = item["id"]
        if record_id not in self.queued_items:
            self.queued_items[record_id] = item
            self.queue.put_nowait(item)

    def _enqueue_record(self, record: DownloadRecord):
        self._queue_item({
            "id": record.id,
            "file_id": record.file_id,
            "file_name": record.file_name,
            "download_path": record.download_path,
            "chat_id": record.chat_id,
            "message_id": record.message_id,
            "retry_count": record.retry_count,
        })

    async def _interrupt_transfers(self, items):
        if not items:
            return
        for item in items:
            item["interrupted"] = True
            item["transfer"].cancel()
        await asyncio.gather(*(item["transfer"] for item in items), return_exceptions=True)
        for item in items:
            self._cleanup(item["file_id"])

    async def set_queue_paused(self, paused):
        async with self.destination_lock:
            self.queue_paused = paused
            if not paused:
                self.queue_ready.set()
                return

            self.queue_ready.clear()
            active = {file_id: item for file_id, item in self.active.items() if not item["transfer"].done()}
            records = await self.db.transition_downloads(active, ("downloading",), "pending")
            await self._interrupt_transfers([active[record.file_id] for record in records])
            for record in records:
                self._enqueue_record(record)

    async def _stop_downloads(self, file_ids, status, current_statuses):
        async with self.destination_lock:
            records = await self.db.transition_downloads(file_ids, current_statuses, status)
            items = []
            for record in records:
                self.queued_items.pop(record.id, None)
                item = self.active.get(record.file_id)
                if item is not None:
                    items.append(item)
            await self._interrupt_transfers(items)
            return len(records)

    async def pause_downloads(self, file_ids):
        return await self._stop_downloads(file_ids, "paused", ("pending", "downloading"))

    async def resume_downloads(self, file_ids):
        async with self.destination_lock:
            records = await self.db.transition_downloads(file_ids, ("paused",), "pending")
            for record in records:
                self._enqueue_record(record)
            return len(records)

    async def pause_download(self, file_id):
        return bool(await self.pause_downloads([file_id]))

    async def resume_download(self, file_id):
        return bool(await self.resume_downloads([file_id]))

    async def cancel_download(self, file_id):
        return bool(await self._stop_downloads([file_id], "cancelled", ("pending", "downloading", "paused")))

    async def retry_download(self, file_id):
        async with self.destination_lock:
            record = await self.db.transition_download(file_id, ("failed",), "pending")
            if record is not None:
                self._enqueue_record(record)
                self.logger.info(f"Retry queued: {record.file_name}")

    async def clear_queue(self):
        return await self.db.delete_queued()

    async def clear_completed(self):
        return await self.db.delete_completed()

    # -------------------------------------------------------------------------
    # WORKER LOOP
    # -------------------------------------------------------------------------

    async def _worker(self):
        """Async worker that processes downloads."""
        worker = asyncio.current_task()
        while self.running and worker in self.workers:
            await self.queue_ready.wait()
            item = await self.queue.get()
            self.busy_workers.add(worker)
            try:
                await self.queue_ready.wait()
                if self.queued_items.get(item["id"]) is not item:
                    continue
                self.queued_items.pop(item["id"])
                await self._process(item)
            except Exception as e:
                self.logger.error(f"Worker error: {e}")
            finally:
                self.busy_workers.discard(worker)
                self.queue.task_done()
                if len(self.workers) > self.max_concurrent:
                    self._resize_workers()

    # -------------------------------------------------------------------------
    # DOWNLOAD PIPELINE
    # -------------------------------------------------------------------------

    async def _process(self, item):
        file_id = item["file_id"]
        loop = asyncio.get_running_loop()

        def progress(downloaded, total):
            pct = (downloaded / total) * 100 if total else 0
            self._update_speed(file_id, downloaded)
            asyncio.run_coroutine_threadsafe(
                self.db.update_progress(file_id, progress=pct, downloaded_bytes=downloaded, file_size=total), loop
            )
            callback = self.progress_callbacks.get(file_id)
            if callback:
                try:
                    callback(downloaded, total, pct)
                except Exception:
                    pass

        async with self.destination_lock:
            if self.queue_paused or len(self.workers) > self.max_concurrent:
                self._queue_item(item)
                return
            record = await self.db.begin_download(item["id"])
            if record is None:
                return

            file_name, path = record.file_name, record.download_path
            item["file_name"], item["download_path"] = file_name, path
            try:
                chat_id = int(record.chat_id)
                message_id = int(record.message_id)
                if not chat_id or message_id < 1:
                    raise ValueError("Missing chat ID or message ID")
            except (ValueError, TypeError) as exc:
                await self.db.update_status(file_id, "failed", str(exc))
                self._notify("download_failed", item)
                return

            if path and self._matches_existing_file(Path(path), record.file_size):
                await self.db.update_progress(file_id, progress=100, downloaded_bytes=record.file_size)
                await self.db.update_status(file_id, "completed")
                self._notify("download_completed", item)
                return

            method = self.single_download_method if self.max_concurrent == 1 else "standard"
            transfer = asyncio.create_task(self.telegram.download_file(
                chat_id, message_id, path, progress, parallel=method != "standard", multiple_connections=method == "multiple_connections",
            ))
            item["transfer"] = transfer
            self.active[file_id] = item
            self._notify("download_started", item)

        try:
            success = await transfer
            if not success:
                raise RuntimeError("Telegram download failed")
            async with self.destination_lock:
                if item.get("interrupted"):
                    return
                await self.db.update_status(file_id, "completed")
                self._cleanup(file_id)
                self._notify("download_completed", item)
        except asyncio.CancelledError:
            if not self.running or not item.get("interrupted"):
                raise
        except Exception as exc:
            async with self.destination_lock:
                if item.get("interrupted"):
                    return
                if item["retry_count"] >= self.retry_attempts:
                    self.logger.error(f"Failed permanently: {file_name}")
                    await self.db.update_status(file_id, "failed", str(exc))
                    self._cleanup(file_id)
                    self._notify("download_failed", item)
                    return
                if not await self.db.queue_retry(item["id"]):
                    return
                item["retry_count"] += 1
                self.logger.info(f"Retrying {file_name} ({item['retry_count']}/{self.retry_attempts})")

            await asyncio.sleep(self.retry_delay)
            async with self.destination_lock:
                if not item.get("interrupted"):
                    self._queue_item(item)
        finally:
            if self.active.get(file_id) is item:
                self.active.pop(file_id)

    # -------------------------------------------------------------------------
    # UTILS
    # -------------------------------------------------------------------------

    async def _load_pending_downloads(self, output_dir=None):
        pending = await self.db.recover_pending_downloads()
        if output_dir:
            moved = await self.move_queue_to_download_folder(output_dir)
            await self.check_download_folder(output_dir)
            pending = await self.db.recover_pending_downloads()
            if moved:
                self.logger.info("Updated the download folder for %s queued files.", moved)
        for rec in pending:
            self._enqueue_record(rec)
        self.logger.info(f"{len(pending)} pending downloads loaded")

    def _update_speed(self, file_id, downloaded):
        now = time.time()

        if file_id not in self.start_times:
            self.start_times[file_id] = now
            self.last_update[file_id] = (now, downloaded)
            self.speed[file_id] = 0
            return

        last_time, last_bytes = self.last_update[file_id]
        diff = now - last_time

        if diff >= 0.5:
            rate = (downloaded - last_bytes) / diff
            prev = self.speed.get(file_id, 0)
            self.speed[file_id] = prev * 0.7 + rate * 0.3
            self.last_update[file_id] = (now, downloaded)

    def _cleanup(self, file_id):
        self.start_times.pop(file_id, None)
        self.last_update.pop(file_id, None)
        self.speed.pop(file_id, None)

    def _notify(self, event, item):
        for cb in self.status_callbacks:
            try:
                cb(event, item)
            except Exception:
                pass
