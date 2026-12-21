"""
Audio file storage: where a recording lives on disk, checking an upload is an
MP3, and writing / deleting it safely.

The files are served by the client's nginx at /mp3/ straight from the same
folder (an SMB share mounted into both pods), so the layout here must match
what the client asks for:

    <AUDIO_ROOT>/<sample>/<sample>_<phrase_ref>.mp3    a phrase recording
    <AUDIO_ROOT>/<sample>/<sample>_SEG_<segment>.mp3   one connected-speech segment
    <AUDIO_ROOT>/<sample>/<sample>_TRANS.mp3           the whole connected-speech recording

AUDIO_ROOT has no default on purpose: without the share mounted, a write would
land in the container's own disk and vanish on the next deploy. Unset or
missing means "not configured" and every write is refused.
"""

import os
import re
import tempfile

from django.conf import settings

PHRASE = "phrase"
SEGMENT = "segment"
TRANSCRIPTION = "transcription"
KINDS = (PHRASE, SEGMENT, TRANSCRIPTION)

# Sample refs look like "AL-001"; phrase refs like "80a" or "1.2"; segment
# numbers are integers. Anything outside these could escape the sample folder.
_SAMPLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class AudioError(Exception):
    """A request the storage can't carry out; `status` is the HTTP code."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def audio_root():
    """The configured folder, or raise AudioError(503) if it isn't usable."""
    root = getattr(settings, "AUDIO_ROOT", None)
    if not root or not os.path.isdir(root):
        raise AudioError("Audio storage is not configured on this server.", status=503)
    return root


def max_bytes():
    return getattr(settings, "AUDIO_MAX_BYTES", 25 * 1024 * 1024)


def filename(sample, kind, ref=None):
    """The file name for one recording, after checking every part is safe."""
    if not _SAMPLE_RE.match(sample or ""):
        raise AudioError(f"Invalid sample '{sample}'.")
    if kind == PHRASE:
        if not _REF_RE.match(ref or "") or ".." in ref:
            raise AudioError(f"Invalid phrase_ref '{ref}'.")
        return f"{sample}_{ref}.mp3"
    if kind == SEGMENT:
        if not str(ref or "").isdigit():
            raise AudioError(f"Invalid segment number '{ref}'.")
        return f"{sample}_SEG_{int(ref)}.mp3"
    if kind == TRANSCRIPTION:
        return f"{sample}_TRANS.mp3"
    raise AudioError(f"kind must be one of {', '.join(KINDS)}.")


def file_path(sample, kind, ref=None):
    """Absolute path of one recording (the sample folder may not exist yet)."""
    return os.path.join(audio_root(), sample, filename(sample, kind, ref))


def url_path(sample, kind, ref=None):
    """Path the client's nginx serves the file at."""
    return f"/mp3/{sample}/{filename(sample, kind, ref)}"


def looks_like_mp3(head):
    """True if the first bytes are an ID3 tag or an MPEG audio frame header."""
    if head[:3] == b"ID3":
        return True
    return len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0


def save(upload, sample, kind, ref=None):
    """Write an uploaded file into place, replacing any earlier one.

    Written to a temp file in the same folder, then renamed, so a reader never
    sees half a file and a failed upload leaves the old recording intact.
    Returns the size written.
    """
    if upload.size > max_bytes():
        raise AudioError(f"File is too large (limit {max_bytes() // (1024 * 1024)} MB).", status=413)
    if upload.size == 0:
        raise AudioError("File is empty.")
    head = upload.read(4)
    upload.seek(0)
    if not looks_like_mp3(head):
        raise AudioError("File is not an MP3.")

    target = file_path(sample, kind, ref)
    folder = os.path.dirname(target)
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".upload-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out:
            for chunk in upload.chunks():
                out.write(chunk)
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return upload.size


def delete(sample, kind, ref=None):
    """Remove one recording. Raises AudioError(404) if there is none."""
    target = file_path(sample, kind, ref)
    if not os.path.isfile(target):
        raise AudioError("No such recording.", status=404)
    os.remove(target)


def list_files(sample):
    """Names of the MP3 files in a sample's folder (empty if none)."""
    filename(sample, TRANSCRIPTION)  # validates the sample ref
    folder = os.path.join(audio_root(), sample)
    if not os.path.isdir(folder):
        return []
    return sorted(n for n in os.listdir(folder) if n.lower().endswith(".mp3") and not n.startswith("."))
