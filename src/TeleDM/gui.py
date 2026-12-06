"""
gui.py — Tkinter GUI for TeleDM (Telegram Download Manager)

Features:
- Modern async/await integration with Tkinter
- Clean UI for managing Telegram downloads
- Real-time progress tracking and speed monitoring
- Supports chat_id + message_id based downloads (Telethon)
"""

from __future__ import annotations

import asyncio
import json
import threading
import tkinter as tk
from collections import Counter
from tkinter.font import nametofont
from tkinter import ttk, filedialog, messagebox, scrolledtext, simpledialog
from typing import Optional
from pathlib import Path

from .archiveVersions import archive_test_identity, test_local_archive
from .utils import LogManager, ConfigManager, SINGLE_DOWNLOAD_METHODS, ZIP_VOLUME_NAME, OTHER_ARCHIVE_VOLUME_NAME, archive_selection_key
from .telegramClient import TelegramClient
from .downloadManager import DownloadManager

ARCHIVE_TYPES = frozenset({".rar", ".zip", ".7z"})
ARCHIVE_FILTER = "Archives (.rar, .zip, .7z)"
DOWNLOAD_STATUS_LABELS = {
    "held": "Waiting",
    "pending": "Queued",
    "downloading": "Downloading",
    "paused": "Paused",
    "possible_duplicate": "Possible Duplicate",
    "skipped": "Skipped",
    "completed": "Completed",
    "failed": "Failed",
    "cancelled": "Cancelled",
}
DOWNLOAD_STATUS_FILTERS = ("All statuses", "Hide Skipped", *DOWNLOAD_STATUS_LABELS.values())
DOWNLOAD_HEADINGS = {
    "#0": "Progress",
    "file_name": "File Name",
    "status": "Status",
    "file_size": "Total Size",
    "downloaded": "Downloaded",
    "speed": "Speed",
    "telegram_ids": "Chat ID / Message ID",
}
DOWNLOAD_METRIC_COLUMNS = ("file_size", "downloaded", "#0")


class TeleDMGUI:
    """Main GUI application for Telegram Download Manager."""

    def __init__(self, config_manager: ConfigManager, telegram_client: TelegramClient, download_manager: DownloadManager):
        self.logger = LogManager.get("GUI")

        # Core components (all initialized in main.py)
        self.config_manager = config_manager
        self.telegram_client = telegram_client
        self.download_manager = download_manager

        # Async event loop (runs in background thread)
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.loop_thread: Optional[threading.Thread] = None

        # Create main window
        self.root = tk.Tk()
        self.root.title("TeleDM - Telegram Download Manager")
        height = max(700, min(900, self.root.winfo_screenheight() - 80))
        self.root.geometry(f"1080x{height}")
        self.root.minsize(700, 500)

        # Style
        self.style = ttk.Style()
        self.style.theme_use("clam")

        # Variables
        self.status_var = tk.StringVar(value="Not connected")
        self.download_path_var = tk.StringVar()
        self.skip_older_archives = tk.BooleanVar(value=True)

        # Tree item → file_id mapping
        self.tree_file_id_map = {}
        self.progress_images = {}
        self.downloads = []
        self.download_sort = None
        self.waiting_rows = set()
        self.review_rows = set()
        self.skipped_rows = set()
        self.archive_parts = {}
        self.starting_downloads = False
        self.reviewing_duplicates = False
        self.checking_folder = False

        # Auto-refresh job
        self.refresh_job = None
        self.downloads_refresh = None

        # Build UI
        self._create_ui()
        self._load_config()

    # -------------------------------------------------------------------------
    # UI CONSTRUCTION
    # -------------------------------------------------------------------------

    def _create_ui(self):
        """Build the entire GUI."""
        main_frame = ttk.Frame(self.root, padding=10)
        main_frame.grid(row=0, column=0, sticky="nsew")

        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        main_frame.columnconfigure(0, weight=1)
        main_frame.rowconfigure(4, weight=1)

        # --- Status Frame ---
        status_frame = ttk.LabelFrame(main_frame, text="Status", padding=10)
        status_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        ttk.Label(status_frame, text="Connection:").pack(side="left")
        ttk.Label(status_frame, textvariable=self.status_var).pack(side="left", padx=10)

        self.connect_btn = ttk.Button(status_frame, text="Connect", command=self._on_connect)
        self.connect_btn.pack(side="left", padx=10)

        ttk.Button(status_frame, text="Settings", command=self._show_settings).pack(side="right")
        ttk.Button(status_frame, text="Browse Chats and Topics", command=self._browse_chats).pack(side="right", padx=(0, 8))

        ttk.Button(status_frame, text="Add Download", command=self._show_add_download).pack(side="right", padx=(0, 8))

        # --- Download Path ---
        path_frame = ttk.LabelFrame(main_frame, text="Download Path", padding=10)
        path_frame.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        path_frame.columnconfigure(1, weight=1)

        ttk.Label(path_frame, text="Path:").grid(row=0, column=0, sticky="w")
        path_entry = ttk.Entry(path_frame, textvariable=self.download_path_var)
        path_entry.grid(row=0, column=1, sticky="ew", padx=10)
        path_entry.bind("<FocusOut>", self._save_download_path)
        path_entry.bind("<Return>", self._save_download_path)
        ttk.Button(path_frame, text="Browse", command=self._browse_path).grid(row=0, column=2)

        # --- Controls ---
        control_frame = ttk.Frame(main_frame)
        control_frame.grid(row=3, column=0, sticky="ew", pady=(0, 10))

        ttk.Button(control_frame, text="Refresh", command=self._refresh_downloads).pack(
            side="left", padx=5
        )
        self.check_folder_btn = ttk.Button(control_frame, text="Check Download Folder", command=self._check_download_folder)
        self.check_folder_btn.pack(side="left", padx=5)
        self.review_duplicates_btn = ttk.Button(control_frame, text="Review Duplicates", command=self._review_duplicates)
        self.review_duplicates_btn.pack(side="left", padx=5)
        self.pause_queue_btn = ttk.Button(control_frame, text="Pause Queue", command=self._toggle_queue_pause)
        self.pause_queue_btn.pack(side="left", padx=5)
        ttk.Button(control_frame, text="Clear Queue", command=self._clear_queue).pack(side="left", padx=5)
        ttk.Button(control_frame, text="Clear Completed", command=self._clear_completed).pack(
            side="left", padx=5
        )

        # --- Downloads List ---
        list_frame = ttk.LabelFrame(main_frame, text="Downloads", padding=10)
        list_frame.grid(row=4, column=0, sticky="nsew", pady=(0, 10))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(3, weight=1)

        self.queue_stats = tk.StringVar(value="Waiting 0   ·   Queued 0   ·   Downloading 0   ·   Completed 0   ·   Failed 0")
        self.queue_size = tk.StringVar(value="Remaining known size: 0 B")
        ttk.Label(list_frame, textvariable=self.queue_stats, wraplength=640).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(list_frame, textvariable=self.queue_size).grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 8))
        ttk.Checkbutton(
            list_frame, text="Skip older archives", variable=self.skip_older_archives, command=self._save_archive_skip_setting
        ).grid(row=1, column=0, columnspan=2, sticky="e", pady=(3, 8))

        downloads_controls = ttk.Frame(list_frame)
        downloads_controls.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Label(downloads_controls, text="File type").pack(side="left")
        self.type_filter = ttk.Combobox(downloads_controls, values=("All types", ARCHIVE_FILTER), state="readonly", width=20)
        self.type_filter.set("All types")
        self.type_filter.pack(side="left", padx=(6, 12))
        self.type_filter.bind("<<ComboboxSelected>>", self._save_download_filter)
        ttk.Label(downloads_controls, text="Status").pack(side="left")
        self.status_filter = ttk.Combobox(downloads_controls, values=DOWNLOAD_STATUS_FILTERS, state="readonly", width=17)
        self.status_filter.set("All statuses")
        self.status_filter.pack(side="left", padx=(6, 12))
        self.status_filter.bind("<<ComboboxSelected>>", self._save_status_filter)
        self.select_waiting_btn = ttk.Button(downloads_controls, text="Select Waiting", command=self._select_waiting, state="disabled")
        self.select_waiting_btn.pack(side="left")
        self.start_selected_btn = ttk.Button(downloads_controls, text="Download Selected", command=self._start_selected_downloads, state="disabled")
        self.start_selected_btn.pack(side="right")

        columns = tuple(column for column in DOWNLOAD_HEADINGS if column != "#0")
        self.style.configure("Downloads.Treeview", rowheight=nametofont("TkDefaultFont").metrics("linespace") + 15)
        self.style.layout("Downloads.Treeview.Item", [
            ("Treeitem.padding", {"sticky": "nswe", "children": [
                ("Treeitem.text", {"side": "top", "sticky": ""}),
                ("Treeitem.image", {"sticky": ""}),
            ]}),
        ])
        self.tree = ttk.Treeview(list_frame, columns=columns, show="tree headings", height=10, style="Downloads.Treeview")
        for column, label in DOWNLOAD_HEADINGS.items():
            anchor = "e" if column in ("file_size", "downloaded") else "center"
            self.tree.heading(column, text=label, anchor=anchor, command=lambda column=column: self._sort_downloads_by(column))

        # Treeview displays row images in its first column.
        self.tree.column("#0", width=157, minwidth=145, stretch=False, anchor="center")
        self.tree.column("file_name", width=290, minwidth=155)
        self.tree.column("status", width=136, minwidth=110)
        self.tree.column("file_size", width=96, minwidth=82, anchor="e")
        self.tree.column("downloaded", width=106, minwidth=90, anchor="e")
        self.tree.column("speed", width=90, minwidth=75)
        self.tree.column("telegram_ids", width=185, minwidth=155)

        v_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.tree.yview)
        h_scroll = ttk.Scrollbar(list_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=v_scroll.set, xscrollcommand=h_scroll.set)

        self.tree.grid(row=3, column=0, sticky="nsew")
        v_scroll.grid(row=3, column=1, sticky="ns")
        h_scroll.grid(row=4, column=0, sticky="ew")
        self.tree.bind("<<TreeviewSelect>>", self._expand_archive_selection)
        self.tree.bind("<Control-Button-1>", self._deselect_archive)

        # Context menu
        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(label="Pause Selected", command=lambda: self._set_selected_pause(True))
        self.context_menu.add_command(label="Resume Selected", command=lambda: self._set_selected_pause(False))
        self.context_menu.add_command(label="Cancel", command=self._cancel_selected)
        self.context_menu.add_command(label="Retry", command=self._retry_selected)
        self.context_menu.add_command(label="Remove", command=self._remove_selected)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="Open Folder", command=self._open_folder)

        self.tree.bind("<Button-3>", self._show_context_menu)

        # --- Log ---
        log_frame = ttk.LabelFrame(main_frame, text="Log", padding=10)
        log_frame.grid(row=5, column=0, sticky="ew")
        log_frame.columnconfigure(0, weight=1)

        self.log_text = scrolledtext.ScrolledText(log_frame, height=4, state="disabled")
        self.log_text.grid(row=0, column=0, sticky="ew")

    def _load_config(self):
        """Load config and populate UI."""
        try:
            dconf = self.config_manager.get_download_config()
            self.download_path_var.set(dconf.download_path)
            settings = self.config_manager.get_raw()
            saved_filter = settings.get("ui", "downloads_filter", raw=True, fallback="All types")
            if saved_filter in ("All types", ARCHIVE_FILTER, "No extension") or saved_filter.startswith("."):
                self.type_filter.set(saved_filter)
                if saved_filter not in ("All types", ARCHIVE_FILTER):
                    self.type_filter.configure(values=("All types", ARCHIVE_FILTER, saved_filter))
            saved_status = settings.get("ui", "downloads_status_filter", raw=True, fallback="All statuses")
            if saved_status in DOWNLOAD_STATUS_FILTERS:
                self.status_filter.set(saved_status)
            old_setting = settings.get("ui", "skip_older_zips", raw=True, fallback="true")
            self.skip_older_archives.set(settings.get("ui", "skip_older_archives", raw=True, fallback=old_setting).casefold() == "true")
            self.download_manager.queue_paused = settings.get("ui", "queue_paused", raw=True, fallback="false").casefold() == "true"
            self._update_queue_pause_button()
            saved_sort = settings.get("ui", "downloads_sort", raw=True, fallback="").split()
            if len(saved_sort) == 2:
                column, direction = saved_sort
                column = "#0" if column == "progress" else column
                if column in DOWNLOAD_HEADINGS and direction in ("ascending", "descending"):
                    self.download_sort = column, direction == "descending"
                    self._update_download_headings()
            self._log("Configuration loaded successfully.")
        except Exception as e:
            self._log(f"Error loading configuration: {e}")

    # -------------------------------------------------------------------------
    # ASYNC LOOP MANAGEMENT
    # -------------------------------------------------------------------------

    def _start_loop(self):
        """Start background asyncio event loop."""
        if self.loop_thread and self.loop_thread.is_alive():
            return

        def run_loop():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            self.loop.run_forever()

        self.loop_thread = threading.Thread(target=run_loop, daemon=True)
        self.loop_thread.start()
        self.logger.info("Async event loop started in background thread")

    def _stop_loop(self):
        """Stop background event loop."""
        if self.loop and self.loop.is_running():
            refresh = self.downloads_refresh
            self.downloads_refresh = None
            if refresh is not None:
                try:
                    refresh.result(timeout=5)
                except Exception as exc:
                    self.logger.debug("Download refresh ended during shutdown: %s", exc)
            self.loop.call_soon_threadsafe(self.loop.stop)
            if self.loop_thread:
                self.loop_thread.join(timeout=2)
            self.loop = None
            self.logger.info("Async event loop stopped")

    def _run_async(self, coro):
        """Schedule a coroutine in the background loop."""
        if not self.loop or not self.loop.is_running():
            raise RuntimeError("Event loop not running")
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    # -------------------------------------------------------------------------
    # TELEGRAM CONNECTION
    # -------------------------------------------------------------------------

    def _on_connect(self):
        """Handle connect/disconnect button."""
        self.pause_queue_btn.configure(state="disabled")
        if self.telegram_client and self.telegram_client.initialized:
            self._disconnect()
        else:
            self._connect()

    def _connect(self):
        """Connect to Telegram and start download manager."""
        output_dir = self.download_path_var.get().strip()
        def connect_thread():
            error_message = None
            try:
                self.root.after(0, lambda: self.status_var.set("Connecting..."))
                self.root.after(0, lambda: self.connect_btn.configure(state="disabled"))

                # Verify credentials are configured
                tconf = self.config_manager.get_telegram_config()
                if not tconf.api_id or not tconf.api_hash or not tconf.phone:
                    raise ValueError(
                        "Telegram credentials not configured. "
                        "Please run 'teledm config' to set up your credentials."
                    )

                # Start async loop
                self._start_loop()
                
                # Wait for event loop to be fully ready
                import time
                time.sleep(0.5)

                # Initialize telegram client
                future = self._run_async(self.telegram_client.initialize())
                success = future.result(timeout=60)

                if not success:
                    raise Exception("Telegram client initialization failed")

                # Register callbacks and start download manager
                self.download_manager.status_callbacks.append(self._on_download_event)

                future = self._run_async(self.download_manager.start(output_dir=output_dir))
                future.result()

                self.root.after(0, lambda: self.status_var.set("Connected"))
                self.root.after(0, lambda: self.connect_btn.configure(text="Disconnect", state="normal"))
                self.root.after(0, lambda: self._log("Connected to Telegram successfully"))
                self.root.after(0, lambda: self.pause_queue_btn.configure(state="normal"))
                self.root.after(0, self._refresh_downloads)
                self.root.after(0, self._start_auto_refresh)

            except Exception as e:
                self.logger.exception("Connection error")
                error_message = str(e)
                self.root.after(0, lambda msg=error_message: self.status_var.set("Connection failed"))
                self.root.after(0, lambda: self.connect_btn.configure(state="normal"))
                self.root.after(0, lambda msg=error_message: self._log(f"Connection error: {msg}"))
                self.root.after(0, lambda: self.pause_queue_btn.configure(state="normal"))
                self.root.after(
                    0, lambda msg=error_message: messagebox.showerror("Connection Error", f"Failed to connect:\n{msg}", parent=self.root)
                )

        threading.Thread(target=connect_thread, daemon=True).start()

    def _disconnect(self):
        """Disconnect from Telegram."""
        def disconnect_thread():
            try:
                self._stop_auto_refresh()

                if self.download_manager:
                    future = self._run_async(self.download_manager.stop())
                    future.result(timeout=5)

                if self.telegram_client:
                    future = self._run_async(self.telegram_client.close())
                    future.result(timeout=5)

                self._stop_loop()

                self.root.after(0, lambda: self.status_var.set("Disconnected"))
                self.root.after(0, lambda: self.connect_btn.configure(text="Connect"))
                self.root.after(0, lambda: self._log("Disconnected from Telegram"))

            except Exception as e:
                self.logger.exception("Disconnect error")
                self.root.after(0, lambda: self._log(f"Error disconnecting: {e}"))
            finally:
                self.root.after(0, lambda: self.pause_queue_btn.configure(state="normal"))

        threading.Thread(target=disconnect_thread, daemon=True).start()

    # -------------------------------------------------------------------------
    # DOWNLOAD OPERATIONS
    # -------------------------------------------------------------------------

    def _browse_chats(self):
        if not self.telegram_client.initialized or not self.download_manager.running:
            messagebox.showwarning("Not Connected", "Connect to Telegram before browsing chats.", parent=self.root)
            return

        window = self._new_dialog("Browse Telegram Chats and Topics")
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Chat").grid(row=0, column=0, sticky="w", padx=(0, 12), pady=4)
        chat_box = ttk.Combobox(frame, state="disabled", width=58)
        chat_box.grid(row=0, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="Topic").grid(row=1, column=0, sticky="w", padx=(0, 12), pady=4)
        topic_box = ttk.Combobox(frame, state="disabled")
        topic_box.grid(row=1, column=1, sticky="ew", pady=4)

        ttk.Label(frame, text="Images and videos are excluded").grid(row=2, column=1, sticky="w", pady=4)
        status = tk.StringVar(window)
        ttk.Label(frame, textvariable=status, wraplength=500).grid(row=3, column=0, columnspan=2, sticky="w", pady=8)

        chats = []
        topics = []
        busy = False

        def set_controls():
            chat_box.configure(state="readonly" if chats and not busy else "disabled")
            topic_box.configure(state="readonly" if topics and not busy else "disabled")
            queue_btn.configure(state="normal" if topic_box.current() >= 0 and not busy else "disabled")
            close_btn.configure(state="disabled" if busy else "normal")
            link_btn.configure(state="disabled" if busy else "normal")

        def run_job(coroutine, working, completed):
            nonlocal busy
            busy = True
            status.set(working)
            set_controls()
            future = self._run_async(coroutine)

            def poll():
                nonlocal busy
                if not future.done():
                    window.after(80, poll)
                    return
                busy = False
                try:
                    completed(future.result())
                except Exception as exc:
                    self.logger.exception("Telegram browser operation failed")
                    status.set(str(exc) or type(exc).__name__)
                finally:
                    set_controls()

            window.after(80, poll)

        def show_topics(result):
            topics[:] = result
            topic_box.configure(values=[title for _, title in topics])
            status.set("Choose a topic to queue its files." if topics else "Telegram returned no topics.")

        def load_topics(_event):
            chat_id, _, is_forum = chats[chat_box.current()]
            topics.clear()
            topic_box.configure(values=())
            topic_box.set("")
            if is_forum:
                run_job(self.telegram_client.list_topics(chat_id), "Loading topics…", show_topics)
            else:
                show_topics([(None, "Entire chat")])
                topic_box.current(0)
                status.set("Queue files from the selected chat.")
                set_controls()

        def show_chats(result):
            chats[:] = result
            chat_box.configure(values=[f"{title}  ({chat_id})" for chat_id, title, _ in chats])
            status.set("Choose a joined chat or open a Files link." if chats else "No joined chats. You can still open a Files link.")

        def open_files_link():
            link = simpledialog.askstring(
                "Open Files Link", "Paste the Download link or a message link from the Files channel.", parent=self.root
            )
            window.grab_set()
            if not link or not link.strip():
                return

            def select_linked_chat(chat):
                chat_id, _, _ = chat
                updated = [row for row in chats if row[0] != chat_id] + [chat]
                show_chats(sorted(updated, key=lambda row: row[1].casefold()))
                chat_box.current(next(i for i, row in enumerate(chats) if row[0] == chat_id))
                load_topics(None)

            run_job(self.telegram_client.open_files_link(link), "Opening linked chat…", select_linked_chat)

        def show_queued(result):
            queued, skipped, matches = result
            summary = f"Added {queued:,} files. Found {skipped:,} already queued or downloaded."
            summary += self._archive_match_summary(matches)
            status.set(f"{summary} Select files in Downloads to start.")
            self._log(summary)
            self._refresh_downloads()

        def queue_files():
            output_dir = self.download_path_var.get().strip()
            if not output_dir:
                status.set("Set a Download Path in the main window first.")
                return
            chat_id = chats[chat_box.current()][0]
            topic_id = topics[topic_box.current()][0]
            job = self.download_manager.queue_attachments(chat_id, topic_id, output_dir, check_versions=self.skip_older_archives.get())
            run_job(job, "Scanning Telegram and adding files to Downloads…", show_queued)

        def close_window():
            if not busy:
                window.destroy()

        chat_box.bind("<<ComboboxSelected>>", load_topics)
        topic_box.bind("<<ComboboxSelected>>", lambda _event: set_controls())
        link_btn = ttk.Button(frame, text="Open Files Link", command=open_files_link)
        link_btn.grid(row=2, column=0, sticky="w", padx=(0, 12), pady=4)
        queue_btn = ttk.Button(frame, text="Queue All Files", command=queue_files)
        queue_btn.grid(row=4, column=1, sticky="e", pady=(6, 0))
        close_btn = ttk.Button(frame, text="Close", command=close_window)
        close_btn.grid(row=4, column=0, sticky="w", pady=(6, 0))
        window.protocol("WM_DELETE_WINDOW", close_window)
        self._present_dialog(window)
        run_job(self.telegram_client.list_joined_chats(), "Loading joined chats…", show_chats)

    def _show_add_download(self):
        window = self._new_dialog("Add Download")
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        entries = []
        for row, label in enumerate(("Chat ID", "Message ID", "File name (optional)")):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=4)
            entry = ttk.Entry(frame, width=40)
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            entries.append(entry)

        message = tk.StringVar(window)
        ttk.Label(frame, textvariable=message, wraplength=420).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

        def submit(_event=None):
            if submit_btn.instate(("disabled",)):
                return
            if not self.download_manager.running:
                message.set("Connect to Telegram before adding a download.")
                return
            try:
                chat_id, message_id = (int(entry.get().strip()) for entry in entries[:2])
                if not chat_id or message_id < 1:
                    raise ValueError
            except ValueError:
                message.set("Enter a numeric Chat ID and a positive Message ID.")
                return

            output_dir = self.download_path_var.get().strip()
            if not output_dir:
                message.set("Set a Download Path first.")
                return
            file_name = entries[2].get().strip()
            submit_btn.state(("disabled",))
            message.set(f"Checking Telegram message {message_id}…")
            future = self._run_async(self.download_manager.add_manual_download(chat_id, message_id, output_dir, file_name))

            def poll():
                if not future.done():
                    self.root.after(80, poll)
                    return
                try:
                    status, name = future.result()
                except Exception as exc:
                    error = f"Could not add download: {exc}"
                    self._log(error)
                    if window.winfo_exists():
                        message.set(error)
                        submit_btn.state(("!disabled",))
                    return
                if status == "queued":
                    self._log(f"Added download: {name}")
                    self._refresh_downloads()
                elif status == "existing":
                    self._log(f"Already on disk: {name}")
                else:
                    self._log(f"Already in Downloads: {name}")
                if window.winfo_exists():
                    window.destroy()

            self.root.after(80, poll)

        actions = ttk.Frame(frame)
        actions.grid(row=4, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=window.destroy).pack(side="right")
        submit_btn = ttk.Button(actions, text="Add Download", command=submit)
        submit_btn.pack(side="right", padx=(0, 8))
        window.bind("<Return>", submit)
        window.bind("<Escape>", lambda _event: window.destroy())
        self._present_dialog(window)
        entries[0].focus_set()

    def _expanded_archive_rows(self):
        selected = set(self.tree.selection())
        for item in tuple(selected):
            selected.update(self.archive_parts.get(item, ()))
        return selected

    def _expand_archive_selection(self, _event=None):
        selected = set(self.tree.selection())
        expanded = self._expanded_archive_rows()
        if expanded != selected:
            self.tree.selection_add(tuple(expanded - selected))
        self._update_selection_controls()

    def _deselect_archive(self, event):
        item = self.tree.identify_row(event.y)
        parts = self.archive_parts.get(item)
        if parts and item in self.tree.selection():
            self.tree.selection_remove(tuple(parts))
            return "break"
        return None

    def _save_archive_skip_setting(self):
        self.config_manager.set_option("ui", "skip_older_archives", str(self.skip_older_archives.get()).lower())
        self._update_selection_controls()

    def _selectable_downloads(self):
        selectable = self.waiting_rows | self.review_rows
        if not self.skip_older_archives.get():
            selectable |= self.skipped_rows
        return selectable

    def _update_selection_controls(self):
        self.select_waiting_btn.configure(state="normal" if self.waiting_rows else "disabled")
        selected = self._selectable_downloads().intersection(self.tree.selection())
        busy = self.starting_downloads or self.reviewing_duplicates
        enabled = self.download_manager.running and not busy and bool(selected)
        self.start_selected_btn.configure(state="normal" if enabled else "disabled")
        self.review_duplicates_btn.configure(state="disabled" if busy else "normal")

    def _select_waiting(self):
        self.tree.selection_set([item for item in self.tree.get_children() if item in self.waiting_rows])

    def _start_selected_downloads(self):
        selected = self._expanded_archive_rows() & self._selectable_downloads()
        file_ids = [self.tree_file_id_map[item] for item in self.tree.get_children() if item in selected]
        if not file_ids or self.starting_downloads or self.reviewing_duplicates or not self.download_manager.running:
            return
        output_dir = self.download_path_var.get().strip()
        if not output_dir:
            messagebox.showwarning("Missing Download Path", "Set a Download Path first.", parent=self.root)
            return
        self._save_download_path()
        self.starting_downloads = True
        self._update_selection_controls()
        self._log(f"Checking {len(file_ids):,} selected files against the download folder…")

        def finish():
            self.starting_downloads = False
            self._refresh_downloads()
            self._update_selection_controls()

        def watch(future, completed):
            if not future.done():
                self.root.after(80, lambda: watch(future, completed))
                return
            try:
                completed(future.result())
            except Exception as exc:
                self._log(f"Could not start selected downloads: {exc}")
                finish()

        def log_result(result):
            started, existing, resumed, skipped_count = result
            summary = f"Queued {started:,} files. Found {existing:,} already complete."
            if resumed:
                summary += f" Resuming {resumed:,} partial files."
            if skipped_count:
                summary += f" Skipped {skipped_count:,} files with newer archive matches."
            self._log(summary)
            finish()

        def start_downloads(skipped):
            for match in skipped:
                self._log(f"Skipped {match.requested_names[0]} in favor of {match.local_paths[0].name}.")
            future = self._run_async(self.download_manager.start_selected_downloads(file_ids, output_dir, skipped=skipped))
            watch(future, log_result)

        def show_matches(matches):
            automatic = [match for match in matches if match.automatic]
            review = [match for match in matches if not match.automatic]
            if review:
                self._refresh_downloads()
                self._show_archive_review(review, lambda skipped: start_downloads(automatic + skipped), finish)
            else:
                start_downloads(automatic)

        if self.skip_older_archives.get():
            future = self._run_async(self.download_manager.review_archive_versions(output_dir, file_ids))
            watch(future, show_matches)
        else:
            start_downloads([])

    def _review_duplicates(self):
        if self.reviewing_duplicates or self.starting_downloads:
            return
        output_dir = self.download_path_var.get().strip()
        if not output_dir:
            messagebox.showwarning("Missing Download Path", "Set a Download Path first.", parent=self.root)
            return
        self._save_download_path()
        self.reviewing_duplicates = True
        self._update_selection_controls()
        self._start_loop()

        def finish():
            self.reviewing_duplicates = False
            self._update_selection_controls()

        def watch(future, completed):
            if not future.done():
                self.root.after(80, lambda: watch(future, completed))
                return
            try:
                completed(future.result())
            except Exception as exc:
                self._log(f"Could not review duplicates: {exc}")
                finish()

        def loaded(result):
            matches, saved_tests = result
            if matches:
                self._show_archive_review(
                    matches, self.download_manager.skip_possible_duplicates, finish,
                    approve=self.download_manager.approve_possible_duplicates, saved_tests=saved_tests,
                )
            else:
                messagebox.showinfo("Review Duplicates", "There are no Possible Duplicate files.", parent=self.root)
                finish()

        async def load_review():
            matches = await self.download_manager.possible_duplicate_matches(output_dir)
            try:
                saved_tests = await self.download_manager.get_archive_test_results(matches)
            except Exception as exc:
                self.logger.warning("Could not load archive test results: %s", exc)
                saved_tests = {}
            return matches, saved_tests

        def load_matches():
            if not self.loop or not self.loop.is_running():
                self.root.after(50, load_matches)
                return
            watch(self._run_async(load_review()), loaded)

        load_matches()

    def _show_archive_review(self, matches, proceed, cancel, *, approve=None, saved_tests=None):
        review_only = approve is not None
        window = self._new_dialog("Review Possible Duplicates")
        frame = ttk.Frame(window, padding=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)

        instructions = (
            "Use ↑/↓ to move, Shift+↑/↓ to select a range, W for Waiting, S for Skipped, T to test, or Esc to close. Drag headers to reorder."
            if review_only else "Highlight archives to skip, or test their local copies first. Other reviewed files will download."
        )
        toolbar = ttk.Frame(frame)
        toolbar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        ttk.Label(toolbar, text=instructions, wraplength=630).pack(side="left", fill="x", expand=True)
        result_filter = tk.StringVar(window, value="All results")
        filter_combo = None
        result_sort_descending = None
        saved_file_id = ""
        selected_file_id = ""
        saved_geometry = ""
        review_geometry = ""
        saved_widths = ""
        review_widths = ""
        saved_column_order = ()
        if review_only:
            filter_options = ("All results", "Failed", "Passed", "Not tested", "Unavailable", "Test error")
            settings = self.config_manager.get_raw()
            saved_file_id = settings.get("ui", "duplicate_selected_file_id", raw=True, fallback="")
            saved_geometry = settings.get("ui", "duplicate_window_geometry", raw=True, fallback="")
            saved_widths = settings.get("ui", "duplicate_column_widths", raw=True, fallback="")
            saved_column_order = tuple(settings.get("ui", "duplicate_column_order", raw=True, fallback="").split())
            saved_sort = settings.get("ui", "duplicate_test_sort", raw=True, fallback="")
            if saved_sort in ("failed_first", "passed_first"):
                result_sort_descending = saved_sort == "passed_first"
            saved_filter = settings.get("ui", "duplicate_test_filter", raw=True, fallback="All results")
            if saved_filter in filter_options:
                result_filter.set(saved_filter)
            filter_combo = ttk.Combobox(toolbar, textvariable=result_filter, state="readonly", width=13, values=filter_options)
            filter_combo.pack(side="right")
            ttk.Label(toolbar, text="Test Result").pack(side="right", padx=(12, 6))

        column_specs = (("requested", "Requested", 230), ("local", "Newer local archive", 230),
                        ("test_result", "Test Result", 105), ("reason", "Why it was flagged", 285))
        columns = tuple(column for column, _, _ in column_specs)
        table = ttk.Treeview(frame, columns=columns, show="headings", height=8)
        for column, label, width in column_specs:
            table.heading(column, text=label)
            table.column(column, width=width)
        table.column("test_result", minwidth=105, anchor="center", stretch=False)
        if len(saved_column_order) != len(columns) or set(saved_column_order) != set(columns):
            saved_column_order = columns
        display_columns = saved_column_order
        if review_only:
            table.configure(displaycolumns=display_columns)
        if saved_widths:
            try:
                widths = json.loads(saved_widths)
            except ValueError:
                widths = {}
            if isinstance(widths, dict):
                for column in columns:
                    width = widths.get(column)
                    if type(width) is int and 1 <= width <= 32767:
                        table.column(column, width=max(width, table.column(column, "minwidth")))
        table.grid(row=1, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
        vertical.grid(row=1, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=table.xview)
        horizontal.grid(row=2, column=0, sticky="ew")
        table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        details = tk.StringVar(window, value="Highlight a row to read why it was flagged.")
        ttk.Label(frame, textvariable=details, wraplength=830, justify="left").grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        status = tk.StringVar(window)
        ttk.Label(frame, textvariable=status).grid(row=4, column=0, sticky="w", pady=(5, 0))
        test_details = {}
        unreviewed_rows = dict.fromkeys(str(index) for index in range(len(matches)))
        busy = None
        result_order = {"Failed": 0, "Test error": 1, "Passed": 2, "Testing…": 3, "Not tested": 4, "Unavailable": 5}

        def refresh_result_order():
            if result_sort_descending is None:
                return
            direction = "▼" if result_sort_descending else "▲"
            table.heading("test_result", text=f"Test Result {direction}")

            def sort_key(row):
                rank = result_order[table.set(row, "test_result")]
                if result_sort_descending and rank < 3:
                    rank = 2 - rank
                return rank, int(row)

            for position, row in enumerate(sorted(table.get_children(), key=sort_key)):
                table.move(row, "", position)

        def refresh_result_filter(preferred_row=None):
            selected_result = result_filter.get()
            visible = tuple(row for row in unreviewed_rows
                            if selected_result == "All results" or table.set(row, "test_result") == selected_result)
            visible_set = set(visible)
            hidden_selection = [row for row in table.selection() if row not in visible_set]
            if hidden_selection:
                table.selection_remove(*hidden_selection)

            focused = table.focus()
            old_position = table.index(focused) if focused else 0
            table.set_children("", *visible)
            refresh_result_order()
            selection = table.selection()
            ordered = table.get_children()
            if preferred_row in visible_set:
                focused = preferred_row
                table.focus(focused)
                table.selection_set(focused)
            elif focused not in visible_set:
                focused = selection[0] if selection else ""
                if not focused and ordered:
                    focused = ordered[min(old_position, len(ordered) - 1)]
                table.focus(focused)
            if focused:
                if not selection:
                    table.selection_set(focused)
                table.see(focused)
            show_selection()

        def change_result_filter(_event):
            self.config_manager.set_option("ui", "duplicate_test_filter", result_filter.get())
            refresh_result_filter()
            table.focus_set()

        def sort_results():
            nonlocal result_sort_descending
            result_sort_descending = False if result_sort_descending is None else not result_sort_descending
            if review_only:
                saved_sort = "passed_first" if result_sort_descending else "failed_first"
                self.config_manager.set_option("ui", "duplicate_test_sort", saved_sort)
            refresh_result_order()
            table.yview_moveto(0)

        heading_press = None
        heading_dragged = False

        def press_heading(event):
            nonlocal heading_press, heading_dragged
            if table.identify_region(event.x, event.y) != "heading":
                return
            column = table.column(table.identify_column(event.x), "id")
            heading_press = column, event.x
            heading_dragged = False
            table.focus_set()
            return "break"

        def drag_heading(event):
            nonlocal heading_dragged
            if heading_press is None:
                return
            if not heading_dragged and abs(event.x - heading_press[1]) >= 6:
                heading_dragged = True
                table.configure(cursor="fleur")
            return "break"

        def release_heading(event):
            nonlocal heading_press, display_columns
            if heading_press is None:
                remember_column_widths()
                return

            column, start_x = heading_press
            heading_press = None
            if heading_dragged:
                table.configure(cursor="")
            region = table.identify_region(event.x, event.y)
            if region in ("heading", "separator"):
                target = table.column(table.identify_column(event.x), "id")
                if heading_dragged or abs(event.x - start_x) >= 6:
                    if target != column:
                        order = list(display_columns)
                        position = order.index(target)
                        order.remove(column)
                        order.insert(position, column)
                        display_columns = tuple(order)
                        table.configure(displaycolumns=display_columns)
                        remember_column_widths()
                elif region == "heading" and column == target == "test_result":
                    sort_results()
            return "break"

        table.heading("test_result", text="Test Result", command=sort_results)
        saved_tests = saved_tests or {}
        for index, match in enumerate(matches):
            requested = match.requested_names[0]
            local = match.local_paths[0].name if match.local_paths else "—"
            if len(match.requested_names) > 1:
                requested += f" (+{len(match.requested_names) - 1} parts)"
            if len(match.local_paths) > 1:
                local += f" (+{len(match.local_paths) - 1} parts)"
            test_result = "Not tested" if match.can_test else "Unavailable"
            if index in saved_tests:
                test_result, test_details[index] = saved_tests[index]
            table.insert("", "end", iid=str(index), values=(requested, local, test_result, match.reason))

        def complete(operation, selected):
            window.destroy()
            operation(selected)

        def close():
            if busy == "saving":
                return
            if review_only:
                show_selection()
                remember_column_widths()
            window.destroy()
            cancel()

        def remember_column_widths(_event=None):
            nonlocal review_widths
            if table.winfo_exists():
                review_widths = json.dumps({column: table.column(column, "width") for column in columns})

        def reset_layout():
            nonlocal display_columns
            if not messagebox.askyesno(
                "Reset Layout", "Restore the default column order and widths?",
                parent=window, icon=messagebox.WARNING, default=messagebox.NO,
            ):
                return
            display_columns = columns
            table.configure(displaycolumns=display_columns)
            for column, _, width in column_specs:
                table.column(column, width=width)
            table.xview_moveto(0)
            remember_column_widths()
            table.focus_set()

        def remember_geometry(event):
            nonlocal review_geometry
            if event.widget is window and window.state() == "normal":
                review_geometry = f"{event.width} {event.height} {event.x} {event.y}"

        def save_review_state(event):
            if event.widget is not window:
                return
            changes = {}
            if selected_file_id != saved_file_id:
                changes["duplicate_selected_file_id"] = selected_file_id
            if review_geometry and review_geometry != saved_geometry:
                changes["duplicate_window_geometry"] = review_geometry
            if review_widths and review_widths != saved_widths:
                changes["duplicate_column_widths"] = review_widths
            if display_columns != saved_column_order:
                changes["duplicate_column_order"] = " ".join(display_columns)
            if changes:
                try:
                    self.config_manager.set_options({"ui": changes})
                except OSError as exc:
                    self.logger.warning("Could not save duplicate review settings: %s", exc)

        def apply_review(operation, label):
            nonlocal busy
            rows = table.selection()
            if busy or not rows:
                return
            busy = "saving"
            show_selection()
            status.set(f"Saving {label} status…")
            future = self._run_async(operation([matches[int(row)] for row in rows]))

            def poll():
                nonlocal busy
                if not window.winfo_exists():
                    return
                if not future.done():
                    self.root.after(80, poll)
                    return
                busy = None
                try:
                    count = future.result()
                    first_position = min(table.index(row) for row in rows)
                    table.delete(*rows)
                    for row in rows:
                        del unreviewed_rows[row]
                    remaining_rows = table.get_children()
                    if remaining_rows:
                        next_row = remaining_rows[min(first_position, len(remaining_rows) - 1)]
                        table.selection_set(next_row)
                        table.focus(next_row)
                        table.see(next_row)
                        table.focus_set()
                    summary = f"Marked {count:,} possible duplicate files as {label}."
                    remaining = len(unreviewed_rows)
                    status.set(f"{summary} {remaining:,} matches remain." if remaining else f"{summary} Review complete.")
                    self._log(summary)
                    self._refresh_downloads()
                except Exception as exc:
                    status.set(f"Could not save review changes: {exc}")
                show_selection()

            self.root.after(80, poll)

        def test_selected():
            nonlocal busy
            items = [int(row) for row in table.selection()]
            if busy or not items:
                return
            busy = "testing"
            show_selection()
            for index in items:
                if matches[index].can_test:
                    table.set(str(index), "test_result", "Testing…")
            refresh_result_order()
            status.set(f"Checking {len(items):,} selected archives…")

            async def test_archives():
                loop = asyncio.get_running_loop()
                results = []
                cached = []
                for index in items:
                    match = matches[index]
                    if not match.can_test:
                        results.append((index, "Unavailable", match.reason))
                        continue
                    identity = await asyncio.to_thread(archive_test_identity, match) if review_only else None
                    try:
                        passed, detail = await loop.run_in_executor(None, test_local_archive, match)
                        verdict = "Passed" if passed else "Failed"
                    except Exception as exc:
                        verdict, detail = "Test error", str(exc)
                    if identity is not None:
                        if identity == await asyncio.to_thread(archive_test_identity, match):
                            cached.append((*identity, verdict, detail))
                        else:
                            verdict, detail = "Test error", "The local archive changed during the test. Test it again."
                    results.append((index, verdict, detail))
                if cached:
                    try:
                        await self.download_manager.save_archive_test_results(cached)
                    except Exception as exc:
                        self.logger.warning("Could not save archive test results: %s", exc)
                return results

            future = self._run_async(test_archives())

            def poll():
                nonlocal busy
                if not window.winfo_exists():
                    return
                if not future.done():
                    self.root.after(100, poll)
                    return
                busy = None
                try:
                    result = future.result()
                    counts = Counter()
                    for index, verdict, detail in result:
                        table.set(str(index), "test_result", verdict)
                        test_details[index] = detail
                        counts[verdict] += 1
                    summary = ", ".join(f"{counts[label]:,} {label.lower()}" for label in ("Passed", "Failed", "Unavailable", "Test error") if counts[label])
                    status.set(f"Integrity test results: {summary}.")
                except Exception as exc:
                    for index in items:
                        if table.set(str(index), "test_result") == "Testing…":
                            table.set(str(index), "test_result", "Test error")
                            test_details[index] = str(exc)
                    status.set(f"Could not test archives: {exc}")
                if filter_combo is not None:
                    refresh_result_filter()
                else:
                    refresh_result_order()
                    show_selection()

            self.root.after(100, poll)

        actions = ttk.Frame(frame)
        actions.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        test_btn = ttk.Button(actions, text="Test Highlighted", state="disabled", command=test_selected)
        test_btn.pack(side="left")
        if review_only:
            ttk.Button(actions, text="Reset Layout", command=reset_layout).pack(side="left", padx=(6, 0))
        close_btn = ttk.Button(actions, text="Close" if review_only else "Cancel", command=close)
        close_btn.pack(side="right")
        def highlighted():
            return [matches[int(row)] for row in table.selection()]

        if not review_only:
            ttk.Button(actions, text="Download Reviewed Files", command=lambda: complete(proceed, [])).pack(side="right", padx=6)
        skip_label = "Mark Highlighted Skipped" if review_only else "Skip Highlighted and Continue"
        skip_action = (lambda: apply_review(proceed, "skipped")) if review_only else (lambda: complete(proceed, highlighted()))
        skip_btn = ttk.Button(actions, text=skip_label, state="disabled", command=skip_action)
        skip_btn.pack(side="right", padx=6)
        waiting_btn = None
        if review_only:
            waiting_btn = ttk.Button(actions, text="Mark Highlighted Waiting", state="disabled",
                                     command=lambda: apply_review(approve, "waiting"))
            waiting_btn.pack(side="right", padx=6)

        def show_selection(_event=None):
            nonlocal selected_file_id
            selection = table.selection()
            state = "normal" if selection and not busy else "disabled"
            skip_btn.configure(state=state)
            test_btn.configure(state=state)
            close_btn.configure(state="disabled" if busy == "saving" else "normal")
            if waiting_btn:
                waiting_btn.configure(state=state)
            if filter_combo is not None:
                filter_combo.configure(state="disabled" if busy else "readonly")
            if not selection:
                selected_file_id = ""
                if table.get_children():
                    details.set("Highlight a row to read why it was flagged.")
                else:
                    details.set("No archives match this test result." if unreviewed_rows else "")
                return
            focused = table.focus()
            index = int(focused if focused in selection else selection[0])
            match = matches[index]
            if review_only:
                selected_file_id = match.file_ids[0]
            detail = f"{match.requested_names[0]}\n{match.reason}"
            if index in test_details:
                detail += f"\nIntegrity test: {test_details[index]}"
            details.set(detail)

        table.bind("<<TreeviewSelect>>", show_selection)
        window.protocol("WM_DELETE_WINDOW", close)

        if review_only:
            table.bind("<Configure>", lambda _event: self.root.after_idle(remember_column_widths))
            table.bind("<Button-1>", press_heading)
            table.bind("<Double-Button-1>", press_heading)
            table.bind("<B1-Motion>", drag_heading)
            table.bind("<ButtonRelease-1>", release_heading)
            window.bind("<Configure>", remember_geometry)
            window.bind("<Destroy>", save_review_state)
            filter_combo.bind("<<ComboboxSelected>>", change_result_filter)

            def extend_selection(neighbor):
                focused = table.focus()
                if not focused:
                    return "break"
                target = neighbor(focused)
                if not target:
                    return "break"
                selection = table.selection()
                anchor = focused
                if selection and focused == selection[0]:
                    anchor = selection[-1]
                elif selection and focused == selection[-1]:
                    anchor = selection[0]
                start, end = sorted((table.index(anchor), table.index(target)))
                table.focus(target)
                table.selection_set(table.get_children()[start:end + 1])
                table.see(target)
                return "break"

            table.bind("<Shift-Up>", lambda _event: extend_selection(table.prev))
            table.bind("<Shift-Down>", lambda _event: extend_selection(table.next))

            def invoke_on_key_release(event, button):
                # Ignore Control and Alt combinations, including Windows' extended Alt flag.
                if event.state & 0x2000C or (event.widget is filter_combo and button is not close_btn):
                    return
                button.invoke()
                return "break"

            shortcuts = (("w", waiting_btn), ("W", waiting_btn), ("s", skip_btn), ("S", skip_btn),
                         ("t", test_btn), ("T", test_btn), ("Escape", close_btn))
            for key, button in shortcuts:
                window.bind(f"<KeyRelease-{key}>", lambda event, action=button: invoke_on_key_release(event, action))

            saved_row = next((str(index) for index, match in enumerate(matches) if saved_file_id in match.file_ids), None)
            refresh_result_filter(saved_row)
        self._present_dialog(window, saved_geometry=saved_geometry)
        if review_only:
            table.focus_set()
            if table.focus():
                table.see(table.focus())

    def _new_dialog(self, title):
        window = tk.Toplevel(self.root)
        window.withdraw()
        window.title(title)
        window.transient(self.root)
        return window

    def _present_dialog(self, window, *, saved_geometry=""):
        window.update_idletasks()
        if not self._restore_review_geometry(window, saved_geometry):
            width, height = window.winfo_reqwidth(), window.winfo_reqheight()
            x = self.root.winfo_x() + (self.root.winfo_width() - width) // 2
            y = self.root.winfo_y() + (self.root.winfo_height() - height) // 2
            self._place_dialog(window, width, height, x, y)
        window.deiconify()
        window.grab_set()

    @staticmethod
    def _restore_review_geometry(window, saved_geometry):
        try:
            width, height, x, y = map(int, saved_geometry.split())
        except ValueError:
            return False
        if width <= 0 or height <= 0 or max(width, height, abs(x), abs(y)) >= 2**30:
            return False
        TeleDMGUI._place_dialog(window, width, height, x, y, restore_size=True)
        return True

    @staticmethod
    def _place_dialog(window, width, height, x, y, *, restore_size=False):
        left, top = window.winfo_vrootx(), window.winfo_vrooty()
        right, bottom = left + window.winfo_vrootwidth(), top + window.winfo_vrootheight()
        if window.tk.call("tk", "windowingsystem") == "win32":
            from ctypes import Structure, WinDLL, byref, sizeof
            from ctypes.wintypes import DWORD, HMONITOR, RECT

            class MonitorInfo(Structure):
                _fields_ = [("size", DWORD), ("monitor", RECT), ("work", RECT), ("flags", DWORD)]

            user32 = WinDLL("user32")
            user32.MonitorFromRect.restype = HMONITOR
            monitor = user32.MonitorFromRect(byref(RECT(x, y, x + width, y + height)), 2)  # MONITOR_DEFAULTTONEAREST
            info = MonitorInfo(size=sizeof(MonitorInfo))
            if monitor and user32.GetMonitorInfoW(HMONITOR(monitor), byref(info)):
                left, top, right, bottom = info.work.left, info.work.top, info.work.right, info.work.bottom

        clamped_width = min(width, max(1, right - left))
        clamped_height = min(height, max(1, bottom - top - 48))
        if restore_size:
            # Preserve a saved position as long as the title bar remains reachable.
            visible_width = min(clamped_width, 96)
            x = min(max(x, left - clamped_width + visible_width), right - visible_width)
            y = min(max(y, top), max(top, bottom - 48))
        else:
            x = min(max(x, left), right - clamped_width)
            y = min(max(y, top), max(top, bottom - 48 - clamped_height))

        size = f"{clamped_width}x{clamped_height}" if restore_size or (width, height) != (clamped_width, clamped_height) else ""
        window.geometry(f"{size}+{x}+{y}")

    def _update_queue_pause_button(self):
        text = "Resume Queue" if self.download_manager.queue_paused else "Pause Queue"
        self.pause_queue_btn.configure(text=text)

    def _toggle_queue_pause(self):
        paused = not self.download_manager.queue_paused
        if not self.download_manager.running:
            self.download_manager.queue_paused = paused
            self._update_queue_pause_button()
            self.config_manager.set_option("ui", "queue_paused", str(paused).lower())
            return

        self.pause_queue_btn.configure(state="disabled")
        self.connect_btn.configure(state="disabled")
        future = self._run_async(self.download_manager.set_queue_paused(paused))

        def poll():
            if not future.done():
                self.root.after(80, poll)
                return
            self.pause_queue_btn.configure(state="normal")
            self.connect_btn.configure(state="normal")
            self._update_queue_pause_button()
            try:
                future.result()
                self.config_manager.set_option("ui", "queue_paused", str(paused).lower())
                self._log("Queue paused." if paused else "Queue resumed.")
            except Exception as exc:
                self._log(f"Could not change queue pause: {exc}")
            self._refresh_downloads()

        self.root.after(80, poll)

    def _set_selected_pause(self, paused):
        file_ids = [self.tree_file_id_map[item] for item in self.tree.selection() if item in self.tree_file_id_map]
        if not file_ids or not self.download_manager.running:
            return
        operation = self.download_manager.pause_downloads if paused else self.download_manager.resume_downloads
        future = self._run_async(operation(file_ids))

        def poll():
            if not future.done():
                self.root.after(80, poll)
                return
            try:
                changed = future.result()
                if changed:
                    self._log(f"Paused {changed:,} downloads." if paused else f"Returned {changed:,} downloads to the queue.")
            except Exception as exc:
                self._log(f"Could not change download pause: {exc}")
            self._refresh_downloads()

        self.root.after(80, poll)

    def _cancel_selected(self):
        """Cancel the selected download."""
        file_id = self._get_selected_file_id()
        if not file_id:
            messagebox.showwarning("No Selection", "Please select a download to cancel", parent=self.root)
            return

        if not self.download_manager:
            return

        def cancel_task():
            try:
                future = self._run_async(self.download_manager.cancel_download(file_id))
                future.result(timeout=5)
                self.root.after(0, lambda: self._log(f"Cancelled download: {file_id}"))
                self.root.after(0, self._refresh_downloads)
            except Exception as e:
                self.logger.exception("Error cancelling download")
                self.root.after(0, lambda: self._log(f"Error cancelling: {e}"))

        threading.Thread(target=cancel_task, daemon=True).start()

    def _retry_selected(self):
        """Retry the selected download."""
        file_id = self._get_selected_file_id()
        if not file_id:
            messagebox.showwarning("No Selection", "Please select a download to retry", parent=self.root)
            return

        if not self.download_manager:
            return

        def retry_task():
            try:
                future = self._run_async(self.download_manager.retry_download(file_id))
                future.result(timeout=5)
                self.root.after(0, lambda: self._log(f"Retrying download: {file_id}"))
                self.root.after(0, self._refresh_downloads)
            except Exception as e:
                self.logger.exception("Error retrying download")
                self.root.after(0, lambda: self._log(f"Error retrying: {e}"))

        threading.Thread(target=retry_task, daemon=True).start()

    def _remove_selected(self):
        """Remove the selected download from the database."""
        file_id = self._get_selected_file_id()
        if not file_id:
            messagebox.showwarning("No Selection", "Please select a download to remove", parent=self.root)
            return

        if not self.download_manager:
            return

        result = messagebox.askyesno(
            "Confirm Remove", f"Remove download {file_id} from database?", parent=self.root
        )
        if not result:
            return

        def remove_task():
            try:
                # Cancel first if active
                future = self._run_async(self.download_manager.cancel_download(file_id))
                future.result(timeout=5)

                # Delete from DB
                future = self._run_async(self.download_manager.db.delete_download(file_id))
                future.result(timeout=5)

                self.root.after(0, lambda: self._log(f"Removed download: {file_id}"))
                self.root.after(0, self._refresh_downloads)
            except Exception as e:
                self.logger.exception("Error removing download")
                self.root.after(0, lambda: self._log(f"Error removing: {e}"))

        threading.Thread(target=remove_task, daemon=True).start()

    def _check_download_folder(self):
        if self.checking_folder:
            return
        if not self.download_manager.running:
            messagebox.showwarning("Not Connected", "Connect to Telegram to open the download queue.", parent=self.root)
            return
        output_dir = self.download_path_var.get().strip()
        if not output_dir:
            messagebox.showwarning("Missing Download Path", "Set a Download Path first.", parent=self.root)
            return

        self.checking_folder = True
        self.check_folder_btn.configure(state="disabled")
        self._log("Checking queued files against the download folder…")
        check_versions = self.skip_older_archives.get()

        async def check():
            redirected = await self.download_manager.move_queue_to_download_folder(output_dir)
            result = await self.download_manager.check_download_folder(output_dir)
            matches = await self.download_manager.review_archive_versions(output_dir) if check_versions else []
            return result, matches, redirected

        future = self._run_async(check())

        def poll():
            if not future.done():
                self.root.after(80, poll)
                return
            self.checking_folder = False
            self.check_folder_btn.configure(state="normal")
            try:
                result, matches, redirected = future.result()
                checked, found, moved, unknown, partials = result
                summary = f"Checked {checked:,} queued files. Marked {found:,} complete."
                if partials:
                    summary += f" Found {partials:,} verified partial downloads."
                if redirected:
                    summary += f" Updated the download folder for {redirected:,} queued files."
                if moved:
                    summary += f" Matched the filenames of {moved:,} remaining archive parts."
                if unknown:
                    summary += f" {unknown:,} files had no size to verify."
                self._log(summary + self._archive_match_summary(matches))
            except Exception as exc:
                self._log(f"Could not check the download folder: {exc}")
            self._refresh_downloads()

        self.root.after(80, poll)

    def _clear_queue(self):
        self._clear_downloads(
            "Clear Queue",
            "Remove all waiting, queued, paused, possible duplicate, and failed downloads from the list? Active transfers continue.",
            self.download_manager.clear_queue, "queued or failed",
        )

    def _clear_completed(self):
        self._clear_downloads(
            "Clear Completed", "Remove all completed, skipped, and cancelled downloads from the list?",
            self.download_manager.clear_completed, "completed or cancelled",
        )

    def _clear_downloads(self, title, prompt, remove, description):
        if not self.download_manager.running:
            messagebox.showwarning("Not Connected", "Connect to Telegram first.", parent=self.root)
            return
        if not messagebox.askyesno(title, prompt, parent=self.root):
            return

        future = self._run_async(remove())

        def poll():
            if not future.done():
                self.root.after(80, poll)
                return
            try:
                self._log(f"Cleared {future.result()} {description} downloads.")
            except Exception as exc:
                self._log(f"Could not clear downloads: {exc}")
            self._refresh_downloads()

        self.root.after(80, poll)

    # -------------------------------------------------------------------------
    # UI UPDATES
    # -------------------------------------------------------------------------

    def _refresh_downloads(self):
        """Refresh the downloads tree view."""
        if not self.loop or not self.loop.is_running():
            return
        future = self._run_async(self.download_manager.get_downloads())
        self.downloads_refresh = future

        def poll():
            if self.downloads_refresh is not future:
                return
            if not future.done():
                self.root.after(80, poll)
                return
            self.downloads_refresh = None
            try:
                self._show_downloads(future.result())
            except Exception:
                self.logger.exception("Error refreshing downloads")

        self.root.after(0, poll)

    @staticmethod
    def _file_type(file_name):
        if ZIP_VOLUME_NAME.fullmatch(file_name):
            return ".zip"
        volume = OTHER_ARCHIVE_VOLUME_NAME.fullmatch(file_name)
        if volume and volume[2].casefold().startswith(".r") and not volume[2].casefold().startswith(".rar."):
            return ".rar"
        suffixes = Path(file_name).suffixes
        if not suffixes:
            return "No extension"
        extension = suffixes[-1].casefold()
        if len(suffixes) > 1 and len(extension) >= 4 and extension[1:].isascii() and extension[1:].isdigit():
            archive_type = suffixes[-2].casefold()
            if archive_type in ARCHIVE_TYPES:
                return archive_type
        return extension

    @staticmethod
    def _archive_match_summary(matches):
        skipped = sum(len(match.file_ids) for match in matches if match.automatic)
        possible = sum(len(match.file_ids) for match in matches if not match.automatic)
        return f" Marked {skipped:,} skipped and {possible:,} possible duplicates." if skipped or possible else ""

    def _save_download_filter(self, _event=None):
        self.config_manager.set_option("ui", "downloads_filter", self.type_filter.get())
        self._render_downloads()

    def _save_status_filter(self, _event=None):
        self.config_manager.set_option("ui", "downloads_status_filter", self.status_filter.get())
        self._render_downloads()

    def _show_downloads(self, downloads):
        self.downloads = downloads
        counts = Counter(dl.status for dl in downloads)
        statuses = [("Waiting", "held"), ("Queued", "pending"), ("Downloading", "downloading"),
                    ("Completed", "completed"), ("Failed", "failed")]
        extra = (("Paused", "paused"), ("Cancelled", "cancelled"), ("Possible duplicates", "possible_duplicate"), ("Skipped", "skipped"))
        statuses.extend((label, status) for label, status in extra if counts[status])
        self.queue_stats.set("   ·   ".join(f"{label} {counts[status]:,}" for label, status in statuses))
        outstanding = [dl for dl in downloads if dl.status in ("held", "pending", "downloading", "paused")]
        remaining = sum(max(0, dl.file_size - dl.downloaded_bytes) for dl in outstanding if dl.file_size is not None)
        unknown = sum(dl.file_size is None for dl in outstanding)
        size_summary = f"Remaining known size: {self._format_size(remaining)}"
        if unknown:
            size_summary += f"   ·   Unknown size: {unknown:,}"
        self.queue_size.set(size_summary)
        types = sorted({self._file_type(dl.file_name) for dl in downloads})
        selected_type = self.type_filter.get()
        if selected_type not in ("All types", ARCHIVE_FILTER, *types):
            types = sorted([*types, selected_type])
        self.type_filter.configure(values=("All types", ARCHIVE_FILTER, *types))
        self._render_downloads()

    def _sort_downloads_by(self, column):
        if self.download_sort is not None and self.download_sort[0] == column:
            descending = not self.download_sort[1]
        else:
            descending = column in DOWNLOAD_METRIC_COLUMNS or column == "speed"
        self.download_sort = column, descending
        setting_column = "progress" if column == "#0" else column
        direction = "descending" if descending else "ascending"
        self.config_manager.set_option("ui", "downloads_sort", f"{setting_column} {direction}")
        self._update_download_headings()
        self._render_downloads()
        self.tree.yview_moveto(0)

    def _update_download_headings(self):
        column, descending = self.download_sort or (None, False)
        for identifier, label in DOWNLOAD_HEADINGS.items():
            if identifier == column:
                label += " ▼" if descending else " ▲"
            self.tree.heading(identifier, text=label)

    def _download_sort_value(self, column, download):
        if column in DOWNLOAD_METRIC_COLUMNS:
            return self._download_metrics(download)[DOWNLOAD_METRIC_COLUMNS.index(column)]
        if column == "file_name":
            return download.file_name.casefold()
        if column == "status":
            return DOWNLOAD_STATUS_LABELS.get(download.status, download.status).casefold()
        if column == "speed":
            return self.download_manager.speed.get(download.file_id, 0) if download.status == "downloading" else 0
        try:
            return int(download.chat_id), int(download.message_id)
        except (TypeError, ValueError):
            return None

    def _render_downloads(self):
        filter_type = self.type_filter.get()
        if filter_type == "All types":
            visible = self.downloads
        else:
            allowed = ARCHIVE_TYPES if filter_type == ARCHIVE_FILTER else {filter_type}
            visible = [dl for dl in self.downloads if self._file_type(dl.file_name) in allowed]
        status_filter = self.status_filter.get()
        if status_filter == "Hide Skipped":
            visible = [dl for dl in visible if dl.status != "skipped"]
        elif status_filter != "All statuses":
            visible = [dl for dl in visible if DOWNLOAD_STATUS_LABELS.get(dl.status, dl.status) == status_filter]
        if self.download_sort is not None:
            column, descending = self.download_sort
            known = []
            unknown = []
            for dl in visible:
                value = self._download_sort_value(column, dl)
                if value is None:
                    unknown.append(dl)
                else:
                    known.append((value, dl))
            known.sort(key=lambda item: item[0], reverse=descending)
            visible = [dl for _, dl in known] + unknown

        scroll_position = self.tree.yview()[0]
        expected = [str(dl.id) for dl in visible]
        expected_ids = set(expected)
        current = self.tree.get_children()
        for item in current:
            if item not in expected_ids:
                self.tree.delete(item)

        self.waiting_rows.clear()
        self.review_rows.clear()
        self.skipped_rows.clear()
        self.tree_file_id_map.clear()
        groups = {}
        has_volume = set()
        reorder = tuple(expected) != current
        for dl, item in zip(visible, expected):
            speed = self.download_manager.speed.get(dl.file_id, 0) if dl.status == "downloading" else 0
            status = DOWNLOAD_STATUS_LABELS.get(dl.status, dl.status)
            telegram_ids = f"{dl.chat_id or '—'} / {dl.message_id or '—'}"
            file_size, downloaded, percentage = self._download_metrics(dl)
            total = self._format_size(file_size) if file_size is not None else "—"
            values = (dl.file_name, status, total, self._format_size(downloaded),
                      self._format_speed(speed) if speed > 0 else "", telegram_ids)
            progress_text = f"{percentage:.1f}%" if percentage is not None else "—"
            image = self._progress_image(percentage)
            if self.tree.exists(item):
                self.tree.item(item, text=progress_text, image=image, values=values)
                if reorder:
                    self.tree.move(item, "", "end")
            else:
                self.tree.insert("", "end", iid=item, text=progress_text, image=image, values=values)
            self.tree_file_id_map[item] = dl.file_id
            if dl.status == "held":
                self.waiting_rows.add(item)
            elif dl.status == "possible_duplicate":
                self.review_rows.add(item)
            elif dl.status == "skipped":
                self.skipped_rows.add(item)
            if dl.status in ("held", "possible_duplicate", "skipped"):
                archive_name = dl.file_name
                old_prefix = f"{dl.file_id}_"
                if archive_name.startswith(old_prefix):
                    archive_name = archive_name[len(old_prefix):]
                archive = archive_selection_key(archive_name)
                if archive:
                    series, layout, is_volume = archive
                    key = (dl.chat_id, str(Path(dl.download_path or "").parent).casefold(), series, layout)
                    groups.setdefault(key, set()).add(item)
                    if is_volume:
                        has_volume.add(key)

        if reorder:
            self.tree.yview_moveto(scroll_position)
        self.archive_parts = {item: parts for key, parts in groups.items() if key in has_volume and len(parts) > 1 for item in parts}
        self._expand_archive_selection()

    def _start_auto_refresh(self):
        """Start auto-refresh timer."""
        if self.refresh_job is None:
            self._schedule_refresh()

    def _stop_auto_refresh(self):
        """Stop auto-refresh timer."""
        if self.refresh_job is not None:
            self.root.after_cancel(self.refresh_job)
            self.refresh_job = None

    def _schedule_refresh(self):
        """Schedule next refresh."""
        if self.download_manager:
            self._refresh_downloads()
        self.refresh_job = self.root.after(2000, self._schedule_refresh)

    def _on_download_event(self, event_type, item):
        """Handle download events from DownloadManager."""
        file_name = item.get("file_name", "Unknown")
        self.root.after(0, lambda: self._log(f"Download {event_type}: {file_name}"))

    # -------------------------------------------------------------------------
    # HELPERS
    # -------------------------------------------------------------------------

    def _show_settings(self):
        config = self.config_manager.get_download_config()
        window = self._new_dialog("TeleDM Settings")
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        folder = tk.StringVar(window, value=self.download_path_var.get().strip() or config.download_path)
        library = tk.StringVar(window, value=config.library_path)
        concurrent = tk.StringVar(window, value=str(config.max_concurrent_downloads))
        retries = tk.StringVar(window, value=str(config.retry_attempts))
        delay = tk.StringVar(window, value=str(config.retry_delay))
        skip_older = tk.BooleanVar(window, value=self.skip_older_archives.get())
        message = tk.StringVar(window)

        ttk.Label(frame, text="Download folder").grid(row=0, column=0, sticky="w", padx=(0, 12), pady=4)
        path_entry = ttk.Entry(frame, textvariable=folder, width=46)
        path_entry.grid(row=0, column=1, sticky="ew", pady=4)

        def browse(target):
            choice = filedialog.askdirectory(parent=window, initialdir=target.get() or folder.get())
            if choice:
                target.set(choice)

        ttk.Button(frame, text="Browse", command=lambda: browse(folder)).grid(row=0, column=2, padx=(8, 0))
        ttk.Label(frame, text="Library folder (optional)").grid(row=1, column=0, sticky="w", padx=(0, 12), pady=4)
        ttk.Entry(frame, textvariable=library, width=46).grid(row=1, column=1, sticky="ew", pady=4)
        ttk.Button(frame, text="Browse", command=lambda: browse(library)).grid(row=1, column=2, padx=(8, 0))
        ttk.Label(frame, text="Leave blank to check for duplicates in the download folder.").grid(row=2, column=1, sticky="w")
        fields = (("Concurrent downloads", concurrent), ("Retry attempts", retries), ("Retry delay (seconds)", delay))
        for row, (label, value) in enumerate(fields, start=3):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=4)
            ttk.Entry(frame, textvariable=value, width=10).grid(row=row, column=1, sticky="w", pady=4)

        ttk.Label(frame, text="Single-download method").grid(row=6, column=0, sticky="w", padx=(0, 12), pady=4)
        method_combo = ttk.Combobox(frame, values=tuple(SINGLE_DOWNLOAD_METHODS.values()), state="readonly", width=22)
        method_combo.set(SINGLE_DOWNLOAD_METHODS[config.single_download_method])
        method_combo.grid(row=6, column=1, sticky="w", pady=4)
        ttk.Label(frame, text="Used when Concurrent downloads is 1.").grid(row=7, column=1, sticky="w")
        ttk.Checkbutton(frame, text="Skip older archives", variable=skip_older).grid(row=8, column=1, sticky="w", pady=(6, 4))
        ttk.Label(frame, textvariable=message, wraplength=520).grid(row=9, column=0, columnspan=3, sticky="w", pady=(6, 0))

        def save(_event=None):
            try:
                entered = folder.get().strip()
                if not entered:
                    raise ValueError("Enter a download folder.")
                directory = Path(entered).expanduser()
                if directory.exists() and not directory.is_dir():
                    raise ValueError("Choose a folder for downloads.")
                library_path = library.get().strip()
                if library_path:
                    library_directory = Path(library_path).expanduser()
                    if not library_directory.is_dir():
                        raise ValueError("Choose an existing folder for the library.")
                    library_path = str(library_directory)
                try:
                    workers, attempts, seconds = (int(value.get()) for _, value in fields)
                except ValueError as exc:
                    raise ValueError("Enter whole numbers for concurrency, retry attempts, and retry delay.") from exc
                if workers < 1 or attempts < 0 or seconds < 0:
                    raise ValueError("Concurrency must be at least 1. Retry attempts and delay must be 0 or more.")
                method_index = method_combo.current()
                if method_index < 0:
                    raise ValueError("Choose a single-download method.")
                method = tuple(SINGLE_DOWNLOAD_METHODS)[method_index]
                directory.mkdir(parents=True, exist_ok=True)
                self.config_manager.set_options({
                    "downloads": {
                        "download_path": str(directory),
                        "max_concurrent_downloads": workers,
                        "retry_attempts": attempts,
                        "retry_delay": seconds,
                        "single_download_method": method,
                        "library_path": library_path,
                    },
                    "ui": {"skip_older_archives": str(skip_older.get()).lower()},
                })
            except (OSError, ValueError) as exc:
                message.set(str(exc))
                return

            self.download_manager.apply_settings(
                download_path=directory, max_concurrent=workers, retry_attempts=attempts, retry_delay=seconds,
                single_download_method=method, library_path=library_path,
            )
            self.download_path_var.set(str(directory))
            self.skip_older_archives.set(skip_older.get())
            self._update_selection_controls()
            self._log("Settings saved and applied.")
            window.destroy()

        actions = ttk.Frame(frame)
        actions.grid(row=10, column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(actions, text="Cancel", command=window.destroy).pack(side="right")
        ttk.Button(actions, text="Save", command=save).pack(side="right", padx=(0, 8))
        window.bind("<Return>", save)
        window.bind("<Escape>", lambda _event: window.destroy())
        self._present_dialog(window)
        path_entry.focus_set()

    def _save_download_path(self, _event=None):
        download_path = self.download_path_var.get().strip()
        saved_path = self.config_manager.get_raw().get("downloads", "download_path", raw=True, fallback="")
        if download_path and download_path != saved_path:
            self.config_manager.set_option("downloads", "download_path", download_path)

    def _browse_path(self):
        """Browse for download directory."""
        path = filedialog.askdirectory(parent=self.root, initialdir=self.download_path_var.get())
        if path:
            self.download_path_var.set(path)
            self._save_download_path()

    def _open_folder(self):
        """Open the download folder in file manager."""
        import subprocess
        import sys

        path = self.download_path_var.get()
        try:
            if sys.platform == "win32":
                subprocess.run(["explorer", path])
            elif sys.platform == "darwin":
                subprocess.run(["open", path])
            else:
                subprocess.run(["xdg-open", path])
        except Exception as e:
            self._log(f"Error opening folder: {e}")

    def _get_selected_file_id(self) -> Optional[str]:
        """Get file_id of selected tree item."""
        selected = self.tree.selection()
        if selected:
            focus = self.tree.focus()
            return self.tree_file_id_map.get(focus if focus in selected else selected[0])
        return None

    def _show_context_menu(self, event):
        """Show context menu on right-click."""
        item = self.tree.identify_row(event.y)
        if item:
            if item not in self.tree.selection():
                self.tree.selection_set(item)
            self.tree.focus(item)
            selected = {self.tree_file_id_map[row] for row in self.tree.selection() if row in self.tree_file_id_map}
            statuses = {dl.status for dl in self.downloads if dl.file_id in selected}
            running = self.download_manager.running
            self.context_menu.entryconfigure(
                "Pause Selected", state="normal" if running and statuses.intersection(("pending", "downloading")) else "disabled"
            )
            self.context_menu.entryconfigure("Resume Selected", state="normal" if running and "paused" in statuses else "disabled")
            self.context_menu.post(event.x_root, event.y_root)

    def _log(self, message: str):
        """Add message to log."""
        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, f"{message}\n")
        self.log_text.configure(state="disabled")
        self.log_text.see(tk.END)

    @staticmethod
    def _download_metrics(download):
        total = download.file_size
        downloaded = max(0, download.downloaded_bytes or 0)
        if download.status == "completed":
            if total is not None:
                downloaded = total
            elif downloaded:
                total = downloaded
            return total, downloaded, 100.0
        if total is None:
            percentage = min(100.0, download.progress) if download.progress and download.progress > 0 else None
        else:
            percentage = min(100.0, 100 * downloaded / total) if total else 0.0
        return total, downloaded, percentage

    def _progress_image(self, percentage):
        width, height = 82, 10
        filled = round((width - 2) * (percentage or 0) / 100)
        if filled not in self.progress_images:
            image = tk.PhotoImage(master=self.root, width=width, height=height)
            image.put("#8799ad", to=(0, 0, width, height))
            image.put("#e3ebf3", to=(1, 1, width - 1, height - 1))
            if filled:
                image.put("#2474c6", to=(1, 1, filled + 1, height - 1))
            self.progress_images[filled] = image
        return self.progress_images[filled]

    @staticmethod
    def _format_size(byte_count: int) -> str:
        value = float(byte_count)
        for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
            if value < 1024 or unit == "TiB":
                return f"{int(value):,} B" if unit == "B" else f"{value:,.1f} {unit}"
            value /= 1024

    @staticmethod
    def _format_speed(speed_bytes_per_sec: float) -> str:
        """Format speed in human-readable form."""
        if speed_bytes_per_sec < 1024:
            return f"{speed_bytes_per_sec:.1f} B/s"
        elif speed_bytes_per_sec < 1024 * 1024:
            return f"{speed_bytes_per_sec / 1024:.1f} KB/s"
        elif speed_bytes_per_sec < 1024 * 1024 * 1024:
            return f"{speed_bytes_per_sec / (1024 * 1024):.1f} MB/s"
        else:
            return f"{speed_bytes_per_sec / (1024 * 1024 * 1024):.1f} GB/s"

    # -------------------------------------------------------------------------
    # LIFECYCLE
    # -------------------------------------------------------------------------

    def _on_closing(self):
        """Handle window close - synchronous version."""
        try:
            self._save_download_path()
            self._stop_auto_refresh()

            if self.download_manager:
                try:
                    future = self._run_async(self.download_manager.stop())
                    future.result(timeout=5)
                except Exception as e:
                    self.logger.error(f"Error stopping download manager: {e}")

            if self.telegram_client:
                try:
                    future = self._run_async(self.telegram_client.close())
                    future.result(timeout=5)
                except Exception as e:
                    self.logger.error(f"Error closing telegram client: {e}")

            self._stop_loop()

        except Exception as e:
            self.logger.exception("Error during cleanup")

        self.root.destroy()

    def run(self):
        """Run the application."""
        self.root.protocol("WM_DELETE_WINDOW", self._on_closing)
        self.root.mainloop()
