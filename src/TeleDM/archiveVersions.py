"""Find local archive variants that may supersede a queued Unreal package."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .utils import ZIP_VOLUME_NAME, OTHER_ARCHIVE_VOLUME_NAME, archive_selection_key


VERSION_NAME = re.compile(
    r"(.+?)[ _-]+(?:UE[ _-]*)?([45])\.([0-9]{1,2})(?:\.([0-9]{1,2}))?(?: \([0-9]+\))?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ArchiveMatch:
    file_ids: tuple
    requested_names: tuple
    local_paths: tuple
    archive_format: str
    automatic: bool
    reason: str
    can_test: bool


def _archive_part(name):
    key = archive_selection_key(name)
    if key is None:
        return None
    stem, layout, split = key
    volume = ZIP_VOLUME_NAME.fullmatch(name) or OTHER_ARCHIVE_VOLUME_NAME.fullmatch(name)
    if volume:
        original_stem, suffix = volume.groups()
        suffix = suffix.casefold()
        if suffix.startswith(".part"):
            archive_format, number = "rar", int(suffix[5:-4])
        elif suffix.startswith(".z") and not suffix.startswith(".zip."):
            archive_format, number = "zip", int(suffix[2:])
        elif suffix.startswith(".r") and not suffix.startswith(".rar."):
            archive_format, number = "rar", int(suffix[2:]) + 1
        else:
            archive_format, number = suffix.split(".")[1], int(suffix.rsplit(".", 1)[1])
    else:
        original_stem, archive_format, number = Path(name).stem, Path(name).suffix[1:].casefold(), 0

    title = re.sub(r"^-[0-9]+_(?:(?:album)?-?[0-9]+_)?", "", original_stem)
    match = VERSION_NAME.fullmatch(title)
    if match is None:
        return None
    name, major, minor, patch = match.groups()
    return (stem, layout), " ".join(name.casefold().split()), (int(major), int(minor), int(patch or 0)), archive_format, number, split


def _seven_zip():
    for executable in ("7z", "7zz", "7za"):
        found = shutil.which(executable)
        if found:
            return found
    if os.name == "nt":
        for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            directory = os.environ.get(key)
            if directory:
                executable = Path(directory) / "7-Zip" / "7z.exe"
                if executable.is_file():
                    return str(executable)
    return None


def _probe_7zip(executable, path, archive_format, *, test=False):
    if not executable:
        return False, "7-Zip is unavailable."
    command = [
        executable, "t" if test else "l", "-sccUTF-8", "-p-", "-spd", "-bd", "--", str(path)
    ]
    if not test:
        command.insert(2, "-slt")
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", errors="replace", timeout=180 if test else 8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return False, "7-Zip timed out."
    except OSError:
        return False, "7-Zip could not be started."
    if result.returncode != 0:
        return False, "7-Zip could not read all archive data." if test else "7-Zip could not read the archive."
    if test:
        return True, "Passed the 7-Zip integrity test."

    metadata = result.stdout.split("----------", 1)[0]
    kinds = {value.strip().casefold() for value in re.findall(r"^Type = (.+)$", metadata, re.MULTILINE)}
    supported = {"rar", "rar5"} if archive_format == "rar" else {archive_format}
    if kinds.isdisjoint(supported):
        return False, "The archive format reported by 7-Zip differs from the filename."
    volumes = [int(n) for n in re.findall(r"^Volumes = ([0-9]+)", metadata, re.MULTILINE)]
    if any(n > 1 for n in volumes) or re.search(r"^(?:Volume Index =|Characteristics = .*\bVolume\b)", metadata, re.MULTILINE):
        return False, "7-Zip reports a volume set."
    return True, "Readable standalone archive."


def archive_test_identity(match):
    """Identify a testable archive set and version it by the state of all its volumes."""
    if not match.can_test or not match.local_paths:
        return None

    volumes = []
    try:
        for path in match.local_paths:
            stat = path.stat()
            volumes.append((os.path.normcase(str(path)), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    except OSError:
        return None
    return json.dumps((match.archive_format, volumes[0][0])), json.dumps(volumes)


def test_local_archive(match):
    if not match.can_test:
        return False, match.reason
    return _probe_7zip(_seven_zip(), match.local_paths[0], match.archive_format, test=True)


def _version_text(version):
    major, minor, patch = version
    return f"{major}.{minor}.{patch}" if patch else f"{major}.{minor}"


def find_archive_matches(directory, requests, active_paths):
    """Match queued archive sets against newer archives in the selected folder."""
    source_sets = {}
    for file_id, name, context, present, source_split in requests:
        entry = _archive_part(name)
        if entry is not None:
            key, pack, version, extension, _, _ = entry
            source_sets.setdefault((context, key, pack, version, extension), []).append((file_id, name, present, source_split))
    if not source_sets:
        return []

    local_sets = {}
    try:
        for path in directory.iterdir():
            entry = _archive_part(path.name)
            if entry is not None and path.is_file():
                key, pack, version, extension, number, split = entry
                local_sets.setdefault((key, pack, version, extension), []).append((number, path, split))
    except OSError:
        return []

    local_by_pack = {}
    for (key, pack, version, extension), volumes in local_sets.items():
        layout = key[1]
        volumes.sort()
        paths = tuple(path for _, path, _ in volumes)
        indexes = [number for number, _, _ in volumes]
        split = any(is_split for _, _, is_split in volumes)
        first = 0 if layout in ("zip", "legacy rar") else 1
        missing = split and (indexes[0] != first or len(indexes) != indexes[-1] - first + 1)
        local_by_pack.setdefault(pack, []).append((version, extension, paths, split, missing))

    executable = _seven_zip()
    verdicts = {}
    matches = []
    for (_, _, pack, version, extension), request in source_sets.items():
        if all(present for _, _, present, _ in request):
            continue
        local = sorted(local_by_pack.get(pack, ()), key=lambda candidate: (candidate[0], candidate[1] == extension), reverse=True)
        chosen = None
        for local_version, local_format, paths, split, missing in local:
            if local_version <= version:
                break
            active = any(path in active_paths for path in paths)
            can_test = not missing and not active
            if active:
                readable, reason = False, "A local volume is still downloading."
            elif missing:
                readable, reason = False, "A first or intermediate volume is missing."
            elif split:
                readable, reason = False, "Split set. Test its integrity before using it as a replacement."
            else:
                if paths[0] not in verdicts:
                    if local_format == "zip":
                        try:
                            with ZipFile(paths[0]) as archive:
                                readable = any(not item.is_dir() for item in archive.infolist())
                        except (OSError, BadZipFile, NotImplementedError, UnicodeError):
                            readable = False
                        verdicts[paths[0]] = (readable, "Readable standalone archive." if readable else "The ZIP could not be opened.")
                    else:
                        verdicts[paths[0]] = _probe_7zip(executable, paths[0], local_format)
                readable, reason = verdicts[paths[0]]
            if local_format != extension:
                reason = f"Different archive format. The request is {extension.upper()} and the local archive is {local_format.upper()}. {reason}"
            source_split = len(request) > 1 or any(split or _archive_part(name)[5] for _, name, _, split in request)
            if source_split and not split:
                reason = f"The request is a split archive. {reason}"
            reason += f" Same pack name. Local version {_version_text(local_version)} is newer than requested version {_version_text(version)}."
            automatic = readable and not source_split and local_format == extension
            candidate = ArchiveMatch(
                tuple(file_id for file_id, _, _, _ in request), tuple(name for _, name, _, _ in request),
                paths, local_format, automatic, reason, can_test,
            )
            if chosen is None or automatic:
                chosen = candidate
            if automatic:
                break
        if chosen is not None:
            matches.append(chosen)
    return matches
