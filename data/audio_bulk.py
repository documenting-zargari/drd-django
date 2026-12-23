"""
Bulk audio: upload many recordings in one zip, download many as one zip.

Upload is two steps, so nothing is written before the editor has seen what
will happen:

1. stage(): the zip is stored under <AUDIO_ROOT>/.incoming/<token>.zip and
   plan() says, for every file in it, whether it is new, would replace an
   existing recording, or can't be used (and why).
2. apply(token, replace): plans the same zip again (the data may have changed
   in between), writes the usable files, and removes the staged zip. Replaced
   files go to the trash, all under one timestamp.

Files are matched by name alone (audio.parse_name), the same names the server
writes and the download produces, so a downloaded zip can be edited and
uploaded again. Folders in the zip don't matter, except that a folder named
after a sample settles which sample a file belongs to. Paths inside the zip
are never used to build a path on disk.
"""

import os
import time
import uuid
import zipfile
from datetime import datetime

from django.conf import settings

from data import audio
from data.models import Sample, SamplePhrase, Transcription

INCOMING_DIR = ".incoming"
STAGED_MAX_AGE = 24 * 3600  # seconds a staged zip is kept if never applied

NEW = "new"
REPLACE = "replace"
ERROR = "error"


# ---------------------------------------------------------------- staging


def _incoming():
    folder = os.path.join(audio.audio_root(), INCOMING_DIR)
    os.makedirs(folder, exist_ok=True)
    return folder


def _staged_path(token):
    if not token or not all(c in "0123456789abcdef" for c in token) or len(token) != 32:
        raise audio.AudioError("Invalid upload token.")
    path = os.path.join(_incoming(), f"{token}.zip")
    if not os.path.isfile(path):
        raise audio.AudioError("This upload has expired or was already applied; upload the zip again.", status=404)
    return path


def _clean_old_staged(now=None):
    now = now or time.time()
    folder = _incoming()
    for name in os.listdir(folder):
        path = os.path.join(folder, name)
        try:
            if now - os.path.getmtime(path) > STAGED_MAX_AGE:
                os.remove(path)
        except OSError:
            pass


def stage(upload):
    """Store an uploaded zip; returns its token. Raises AudioError if it isn't a zip."""
    limit = getattr(settings, "AUDIO_ZIP_MAX_BYTES", 2048 * 1024 * 1024)
    if upload.size > limit:
        raise audio.AudioError(f"The zip is too large (limit {limit // (1024 * 1024)} MB).", status=413)
    _clean_old_staged()
    token = uuid.uuid4().hex
    path = os.path.join(_incoming(), f"{token}.zip")
    with open(path, "wb") as out:
        for chunk in upload.chunks():
            out.write(chunk)
    if not zipfile.is_zipfile(path):
        os.remove(path)
        raise audio.AudioError("The file is not a zip archive.")
    return token


def discard(token):
    os.remove(_staged_path(token))


# ---------------------------------------------------------------- planning


def _ignored(info):
    """Directory entries and the clutter macOS/Windows add to zips."""
    parts = info.filename.split("/")
    base = parts[-1]
    return (
        info.is_dir()
        or not base
        or "__MACOSX" in parts
        or base.startswith(".")
        or base.lower() in ("thumbs.db", "desktop.ini")
    )


def _known(db, samples):
    """What exists in the database for the samples a zip mentions."""
    phrases, segments = set(), {}
    phrase_coll = db.collection(SamplePhrase.collection_name)
    trans_coll = db.collection(Transcription.collection_name)
    for sample in samples:
        segments[sample] = {int(d["segment_no"]) for d in trans_coll.find({"sample": sample})
                            if d.get("segment_no") is not None}
        phrases.update((sample, d["phrase_ref"]) for d in phrase_coll.find({"sample": sample}))
    return phrases, segments


def all_samples(db):
    return {d["sample_ref"] for d in db.collection(Sample.collection_name).find({}) if d.get("sample_ref")}


def plan(path, db, allowed=None):
    """One entry per file in the zip, in zip order.

    Each entry: name (path in the zip), size, sample, kind, ref, target (the
    file name it is stored as), action (new / replace / error) and, for errors,
    reason. `allowed` is the user's sample restriction (empty/None = all).
    """
    samples = all_samples(db)
    entries = []
    with zipfile.ZipFile(path) as zf:
        infos = [i for i in zf.infolist() if not _ignored(i)]
        for info in infos:
            parts = info.filename.split("/")
            entry = {"name": info.filename, "size": info.file_size,
                     "sample": None, "kind": None, "ref": None, "target": None}
            try:
                folder = parts[-2] if len(parts) > 1 else None
                sample, kind, ref = audio.parse_name(parts[-1], samples, folder)
                entry.update(sample=sample, kind=kind, ref=ref, target=audio.filename(sample, kind, ref))
            except audio.AudioError as exc:
                entry.update(action=ERROR, reason=str(exc))
            entries.append(entry)

        mentioned = {e["sample"] for e in entries if e["sample"]}
        phrases, segments = _known(db, mentioned)
        seen = set()
        for entry, info in zip(entries, infos):
            if entry.get("action") == ERROR:
                continue
            sample, kind, ref = entry["sample"], entry["kind"], entry["ref"]
            reason = None
            if allowed and sample not in allowed:
                reason = f"You have no edit rights for sample {sample}."
            elif kind == audio.PHRASE and (sample, ref) not in phrases:
                reason = f"Sample {sample} has no phrase {ref}."
            elif kind == audio.SEGMENT and int(ref) not in segments[sample]:
                reason = f"Sample {sample} has no segment {int(ref)}."
            elif kind == audio.TRANSCRIPTION and not segments[sample]:
                reason = f"Sample {sample} has no connected speech."
            elif (sample, entry["target"]) in seen:
                reason = f"{entry['target']} appears more than once in the zip; only the first is used."
            else:
                try:
                    with zf.open(info) as f:
                        audio.check_upload(info.file_size, f.read(4))
                except audio.AudioError as exc:
                    reason = str(exc)
            if reason:
                entry.update(action=ERROR, reason=reason)
                continue
            seen.add((sample, entry["target"]))
            exists = os.path.isfile(audio.file_path(sample, kind, ref))
            entry["action"] = REPLACE if exists else NEW
    return entries


def summary(entries):
    counts = {NEW: 0, REPLACE: 0, ERROR: 0}
    for e in entries:
        counts[e["action"]] += 1
    return counts


# ---------------------------------------------------------------- applying


def _chunks(f, size=1024 * 1024):
    while True:
        block = f.read(size)
        if not block:
            return
        yield block


def apply(token, db, allowed=None, replace=False):
    """Write the staged zip's usable files; returns the entries with results.

    New files are always written; files that would replace an existing
    recording only if `replace`, otherwise they are reported as skipped.
    Each written entry gets written=True; phrase recordings set has_recording.
    """
    path = _staged_path(token)
    entries = plan(path, db, allowed)
    stamp = audio.trash_stamp()
    phrase_coll = db.collection(SamplePhrase.collection_name)
    with zipfile.ZipFile(path) as zf:
        for entry in entries:
            entry["written"] = False
            if entry["action"] == ERROR or (entry["action"] == REPLACE and not replace):
                continue
            try:
                with zf.open(entry["name"]) as f:
                    audio.write(_chunks(f), entry["sample"], entry["kind"], entry["ref"], stamp)
            except audio.AudioError as exc:
                entry.update(action=ERROR, reason=str(exc))
                continue
            entry["written"] = True
            if entry["kind"] == audio.PHRASE:
                key = f"{entry['sample']}_{entry['ref']}"
                if phrase_coll.get(key):
                    phrase_coll.update({"_key": key, "has_recording": True})
    os.remove(path)
    return entries


# ---------------------------------------------------------------- download


class _Sink:
    """A write-only file for ZipFile that hands the bytes on as they come."""

    def __init__(self):
        self.parts = []

    def write(self, data):
        self.parts.append(bytes(data))
        return len(data)

    def flush(self):
        pass

    def take(self):
        data = b"".join(self.parts)
        self.parts = []
        return data


def files_for(samples):
    """(sample, file name, absolute path) of every recording of the samples."""
    root = audio.audio_root()
    out = []
    for sample in sorted(samples):
        try:
            names = audio.list_files(sample)
        except audio.AudioError:
            continue  # a sample ref that can't name a folder (e.g. with a space) has no recordings
        for name in names:
            out.append((sample, name, os.path.join(root, sample, name)))
    return out


def stream_zip(files):
    """Yield a zip of `files` piece by piece, so no copy is held in memory or on disk.

    MP3s don't compress further, so entries are stored, not deflated. Entries
    sit in a folder per sample, which upload understands again.
    """
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
        for sample, name, path in files:
            try:
                stat = os.stat(path)
            except OSError:
                continue  # deleted since it was listed
            info = zipfile.ZipInfo(f"{sample}/{name}", date_time=datetime.fromtimestamp(stat.st_mtime).timetuple()[:6])
            info.file_size = stat.st_size
            info.compress_type = zipfile.ZIP_STORED
            with open(path, "rb") as src, zf.open(info, "w", force_zip64=stat.st_size > 2**31) as dst:
                for block in _chunks(src):
                    dst.write(block)
                    yield sink.take()
            yield sink.take()
    yield sink.take()
