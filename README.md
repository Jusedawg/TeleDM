# 🚀 Telegram Download Manager v1.2.0

<div align="center">

![Python](https://img.shields.io/badge/Python-3776AB?style=for-the-badge&logo=python)
![Tkinter](https://img.shields.io/badge/GUI-Tkinter-FF6B35?style=for-the-badge)
[![License](https://img.shields.io/badge/License-MIT-green?style=for-the-badge)](LICENSE)
[![GitHub Release](https://img.shields.io/github/v/release/Jusedawg/TeleDM?style=for-the-badge)](https://github.com/Jusedawg/TeleDM/releases/latest)

**Queue, review, and resume Telegram downloads from one desktop app.**

[📥 Download](https://github.com/Jusedawg/TeleDM/releases/latest) • [📚 Quick Start](#-quick-start--usage) • [📸 Screenshots](#-screenshots) • [🐛 Report an Issue](https://github.com/Jusedawg/TeleDM/issues)

</div>

---

## ✨ Why Choose Telegram Download Manager?

TeleDM is a desktop download manager for Telegram. Browse joined channels, groups, and forum topics, build a queue, and choose which files to download. It keeps queue history, download progress, and your review preferences between sessions.

## 🌟 Features

<div align="center">

| Feature | Description |
| --- | --- |
| 📂 **Browse Telegram** | Queue attachments from joined chats, forum topics, or a linked Files channel. |
| 📋 **Manage the queue** | Select split archives together and pause, resume, retry, or clear downloads. |
| 📊 **Track progress** | See total size, verified downloaded bytes, speed, and queue counts. |
| 🔄 **Resume downloads** | Reuse verified partials and choose a transfer method for large files. |
| 🔎 **Check archives** | Compare both folders, find newer versions, and review possible duplicates. |
| 💾 **Pick up where you left off** | Restore the queue, filters, test results, and review layout. |

</div>

## 🚀 Quick Start & Usage

### 1️⃣ Installation

Use a Python installation with Tkinter. Download the Python wheel from [GitHub Releases](https://github.com/Jusedawg/TeleDM/releases/latest), or install from a checkout in Windows PowerShell.

```powershell
git clone https://github.com/Jusedawg/TeleDM.git
Set-Location TeleDM
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
```

For an existing checkout, open its folder and run the install command again after pulling updates.

### 2️⃣ Configuration

```powershell
.\.venv\Scripts\teledm.exe config
```

Run `config` for initial setup or when changing Telegram credentials. You’ll need your API ID, API hash, and phone number. [Getting API credentials](#-getting-api-credentials)

### 3️⃣ Running the Application

```powershell
.\.venv\Scripts\teledm.exe run
```

Click **Connect** after launching TeleDM. If Telegram asks for a sign-in code on the first connection, enter it in the terminal that launched the app. TeleDM reuses the saved session on later connections.

### 4️⃣ Command-Line Help

```powershell
.\.venv\Scripts\teledm.exe --help
.\.venv\Scripts\teledm.exe --version
.\.venv\Scripts\teledm.exe info
```

## 🔐 Getting API Credentials

1. Sign in to Telegram’s developer portal and open **API development tools**. [Telegram developer portal](https://my.telegram.org/)
2. Create an application to get an API ID and API hash. [Telegram’s API credential instructions](https://core.telegram.org/api/obtaining_api_id)
3. Run `teledm config` and enter the API ID, API hash, and phone number when prompted.

Keep your API credentials and session files private.

## 📥 Queue and Download Files

1. Open **Browse Chats and Topics**. Choose a joined channel or group and a forum topic if available. Choose **Entire chat** for a chat without topics.
2. If a Telegram post's **Download** link opens a separate Files channel, open **Open Files Link** in the browser dialog and paste that Telegram link or a message link from the Files channel. Join private channels in Telegram before opening their links.
3. Click **Queue All Files**. Bulk scans queue file attachments and exclude images and videos. The results appear in **Downloads** for review before you start them.
4. Use **File type** or **Status** to narrow the list. The **Archives (.rar, .zip, .7z)** filter includes split volumes such as `.zip.001`, `.z01`, `.7z.001`, and `.part1.rar`. Selecting a recognized split volume also selects its other queued parts.
5. Highlight the files you want, or use **Select Waiting**, and click **Download Selected**.

Use **Add Download** for a single Telegram attachment. Its dialog takes a numeric **Chat ID**, a positive **Message ID**, and an optional file name. Use the actual numeric chat ID, including the leading minus sign for a channel. The message ID is the final number in the attachment's Telegram message link.

### 📊 Monitor and Manage the Queue

- **Downloads** shows total size, downloaded bytes, current speed, status, and a progress bar with a centered percentage. Chat and message IDs appear in their own column. Queue counts and the remaining known size appear above the table.
- Click a column heading to sort. TeleDM remembers the sort direction and both filters. **Hide Skipped** hides skipped rows, and **Possible Duplicate** shows rows that need review.
- Use **Pause Queue** to pause all transfers. Right-click one or more selected rows for **Pause Selected** or **Resume Selected**. The same menu includes **Retry**, **Cancel**, and **Remove**.
- **Clear Queue** removes waiting, queued, paused, possible duplicate, and failed rows. **Clear Completed** removes completed, skipped, and cancelled history. These actions remove entries from the list. Files stay on disk, and **Clear Queue** lets active transfers continue.

## 📁 Download and Library Folders

In **Settings**, set **Download folder** for new files and optionally set **Library folder** to point to an existing archive collection. With a blank library setting, TeleDM checks the download folder for duplicates and newer versions.

**Check Download Folder** compares same-name files and recognized numbered copies by size in both folders. It marks complete copies as complete and updates **Downloaded** for partial files it verifies against Telegram. A verified library partial can be copied into an empty destination in the download folder for resume. TeleDM uses an existing verified partial in the download folder when one is available and leaves the library copy in place.

On connection, TeleDM redirects pending queue destinations to the configured download folder and checks existing files before starting workers. After changing folders while connected, pause the queue and use **Check Download Folder** to redirect queued entries before resuming. Existing files stay in their original folders.

TeleDM uses Telegram's attachment names when it can. It adds a numeric suffix to avoid collisions and keeps matching split-volume suffixes together when it assigns a destination.

## 🔎 Review Duplicates

Enable **Skip older archives** to compare versions during folder checks and before starting selected files. TeleDM looks for newer RAR, ZIP, and 7z archives in the library or, if you have no library folder configured, in the download folder. Readable, standalone matches in the same format can be skipped automatically. Split sets, different formats, and other uncertain matches can be flagged as **Possible Duplicate**.

Open **Review Duplicates** to see the requested archive, the newer local copy, and the reason it was flagged. Use **Test Highlighted** to check local archives with 7-Zip. Install 7-Zip for integrity tests. **Mark Highlighted Waiting** approves files for later, and **Mark Highlighted Skipped** removes them from the review. Neither action starts a download. The dialog stays open and selects the next remaining row.

| Shortcut | Action |
| --- | --- |
| Up or Down | Move between rows |
| Shift + Up or Down | Select a range |
| W | Mark selected rows Waiting |
| S | Mark selected rows Skipped |
| T | Test the highlighted archives |
| Esc | Close the review |

Click **Test Result** to sort failed archives first. Click it again for passed archives first. Choose **Failed** in the **Test Result** filter to see only failures. TeleDM remembers your filter, sort direction, highlighted archive, and completed test results. A changed archive or split volume needs a new test.

Drag headers to reorder columns or drag their dividers to resize them. TeleDM remembers the column layout and the review window's size and position. **Reset Layout** asks for confirmation before restoring the default column order and widths. Your test results and filter are preserved.

## 🔧 Transfer Settings

**Settings** saves and applies the download folder, library folder, concurrent download limit, retry attempts, retry delay, **Skip older archives**, and the single-download method. Raising the limit can start more queued files immediately. Lowering it lets current transfers finish before starting more. Active transfers keep their current file destinations.

| Single-download method | Behavior when **Concurrent downloads** is `1` |
| --- | --- |
| **Parallel chunks** | Default. Requests up to four chunks of a large file concurrently through Telethon. |
| **Multiple connections** | Uses up to four Telegram connections for a large file. |
| **Standard** | Uses the regular Telethon download and resume workflow. |

With concurrency set to `2` or more, each file uses the standard method. Small files also use the standard method. The parallel methods can fall back to the standard downloader, so throughput can vary by file and Telegram connection.

## 📍 File Locations

`teledm info` shows your application data directory and configuration path. On Windows, the default directory is `%LOCALAPPDATA%\ADPer\TeleDM`.

| Path inside the application data directory | Contents |
| --- | --- |
| `teledmcfg.ini` | Telegram API credentials, download settings, and UI preferences |
| `teledmdb.db` | Queue, download history, and saved archive test results |
| `teledmlog.log` | Application log |
| `sessions/` | Telegram sign-in session |

## 📸 Screenshots

### Main Window

![TeleDM main window showing the download queue, progress bars, and download controls](docs/screenshots/main-window.png)

### Review Duplicates

![Illustration of Review Duplicates with archive names obscured and sample test results](docs/screenshots/review-duplicates.png)

*Illustration with sample results. Archive names are obscured.*

## 💡 Tips & FAQ

### Can I download from private channels?

Yes, if you’ve joined the channel in Telegram and the channel allows saving its content.

### Do I need to requeue files after changing folders?

Reconnect to redirect queued entries, or pause the queue and click **Check Download Folder** before you resume. TeleDM leaves existing files in place and can use verified partials available in the new destination.

## 🛠️ Development

### Build from source

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pip wheel --no-deps --wheel-dir .\dist .
```

The wheel is written to `dist`.

### 🏗️ Project Structure

```text
TeleDM/
├── src/TeleDM/
│   ├── cli.py              # CLI commands
│   ├── gui.py              # Tkinter interface
│   ├── telegramClient.py   # Telegram sessions and transfers
│   ├── downloadManager.py  # Queue and folder checks
│   ├── archiveVersions.py  # Version matching and integrity tests
│   └── database.py        # SQLite queue and review data
├── docs/                  # Additional documentation
└── pyproject.toml         # Build and package configuration
```

## 🤝 Support & Community

Found a bug or have an idea? [🐛 Report an issue](https://github.com/Jusedawg/TeleDM/issues)

## 📄 License

TeleDM is licensed under the [MIT License](LICENSE).

[⬆️ Back to Top](#-telegram-download-manager-v120)
