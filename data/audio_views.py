import os
import zipfile

from django.http import StreamingHttpResponse
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import SAFE_METHODS, AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from data import audio, audio_bulk
from data.models import Sample, SamplePhrase, Transcription
from user.permissions import CanEditSample, IsProjectEditor, get_project_from_request


class AudioView(APIView):
    """
    Upload, replace, list and delete audio recordings.

    One recording is named by `sample`, `kind` and (except for the whole
    recording) `ref`:
    - kind=phrase, ref=<phrase_ref>        a phrase recording
    - kind=segment, ref=<segment_no>       one connected-speech segment
    - kind=transcription                   the whole connected-speech recording

    Endpoints:
    - GET /audio/?sample=<ref> - names of the sample's MP3 files (public)
    - POST /audio/ - multipart form with sample, kind, ref and file (an MP3);
      replaces any existing file. Editor+ role for the sample.
    - DELETE /audio/?sample=&kind=&ref= - remove one recording. Editor+ role.

    The phrase must already exist for the sample (and the segment for a
    segment upload). Uploading or deleting a phrase recording also sets or
    clears that phrase's has_recording flag. Files are served at the `url`
    returned, by the client's nginx.
    """

    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_permissions(self):
        if self.request.method in SAFE_METHODS:
            return [AllowAny()]
        return [CanEditSample()]

    def get_sample_ref(self, request):
        """Required by CanEditSample to resolve the target sample."""
        return self._params(request)[0] or None

    @staticmethod
    def _params(request):
        source = request.data if request.method == "POST" else request.query_params
        sample = str(source.get("sample", "")).strip()
        kind = str(source.get("kind", "")).strip()
        ref = str(source.get("ref", "")).strip() or None
        return sample, kind, ref

    @staticmethod
    def _error(exc):
        return Response({"error": str(exc)}, status=exc.status)

    def get(self, request):
        sample = str(request.query_params.get("sample", "")).strip()
        try:
            return Response({"sample": sample, "files": audio.list_files(sample)})
        except audio.AudioError as exc:
            return self._error(exc)

    def post(self, request):
        sample, kind, ref = self._params(request)
        upload = request.FILES.get("file")
        if upload is None:
            return Response({"error": "file is required"}, status=status.HTTP_400_BAD_REQUEST)
        db = request.arangodb
        try:
            audio.filename(sample, kind, ref)
            self._check_exists(db, sample, kind, ref)
            size = audio.save(upload, sample, kind, ref)
        except audio.AudioError as exc:
            return self._error(exc)
        self._set_flag(db, sample, kind, ref, True)
        return Response(
            {"sample": sample, "kind": kind, "ref": ref, "size": size, "url": audio.url_path(sample, kind, ref)},
            status=status.HTTP_201_CREATED,
        )

    def delete(self, request):
        sample, kind, ref = self._params(request)
        db = request.arangodb
        try:
            audio.delete(sample, kind, ref)
        except audio.AudioError as exc:
            if exc.status == 404:
                # Keep the flag honest even when the file was already gone.
                self._set_flag(db, sample, kind, ref, False)
            return self._error(exc)
        self._set_flag(db, sample, kind, ref, False)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def _check_exists(db, sample, kind, ref):
        """Only accept audio for something the database knows about."""
        if not list(db.collection(Sample.collection_name).find({"sample_ref": sample}, limit=1)):
            raise audio.AudioError(f"No such sample '{sample}'.")
        if kind == audio.PHRASE and not db.collection(SamplePhrase.collection_name).get(f"{sample}_{ref}"):
            raise audio.AudioError(f"Sample '{sample}' has no phrase '{ref}'.")
        if kind == audio.SEGMENT and not list(
            db.collection(Transcription.collection_name).find({"sample": sample, "segment_no": int(ref)}, limit=1)
        ):
            raise audio.AudioError(f"Sample '{sample}' has no segment {ref}.")
        if kind == audio.TRANSCRIPTION and not list(
            db.collection(Transcription.collection_name).find({"sample": sample}, limit=1)
        ):
            raise audio.AudioError(f"Sample '{sample}' has no connected speech.")

    @staticmethod
    def _set_flag(db, sample, kind, ref, value):
        """Phrases carry a has_recording flag; segments and the whole recording don't."""
        if kind != audio.PHRASE:
            return
        key = f"{sample}_{ref}"
        collection = db.collection(SamplePhrase.collection_name)
        if collection.get(key):
            collection.update({"_key": key, "has_recording": value})


def _allowed_samples(request):
    """The user's sample restriction for this project (empty = unrestricted)."""
    if request.user.is_global_admin:
        return []
    project = get_project_from_request(request)
    if request.user.get_role_for_project(project) == "admin":
        return []
    return request.user.get_allowed_samples_for_project(project) or []


class AudioBulkView(APIView):
    """
    Upload many recordings at once as a zip, in two steps.

    - POST /audio/bulk/ with `file` (a zip): stores it and returns
      {token, entries, summary} without writing anything. Each entry names a
      file in the zip and its action: new, replace (an existing recording) or
      error (with a reason). Files are matched by name, e.g. AL-001_80a.mp3,
      AL-001_SEG_3.mp3, AL-001_TRANS.mp3, in any folder.
    - POST /audio/bulk/ with `token` and `replace` (true/false): writes the
      new files, and the replacements if replace is true. Replaced files are
      moved to the trash. Returns the entries with `written`.
    - DELETE /audio/bulk/?token= : drop a staged zip without applying it.

    Editor+ role for the project; an editor restricted to some samples gets
    errors for files of other samples.
    """

    parser_classes = [MultiPartParser, FormParser, JSONParser]
    permission_classes = [IsProjectEditor]

    @staticmethod
    def _error(exc):
        return Response({"error": str(exc)}, status=exc.status)

    def post(self, request):
        db = request.arangodb
        allowed = _allowed_samples(request)
        try:
            token = str(request.data.get("token", "")).strip()
            if token:
                replace = str(request.data.get("replace", "")).lower() in ("1", "true", "yes")
                entries = audio_bulk.apply(token, db, allowed, replace)
                return Response({"entries": entries, "summary": audio_bulk.summary(entries),
                                 "written": sum(e["written"] for e in entries)})
            upload = request.FILES.get("file")
            if upload is None:
                return Response({"error": "file or token is required"}, status=status.HTTP_400_BAD_REQUEST)
            token = audio_bulk.stage(upload)
            try:
                entries = audio_bulk.plan(audio_bulk._staged_path(token), db, allowed)
            except zipfile.BadZipFile:
                audio_bulk.discard(token)
                raise audio.AudioError("The zip archive is damaged.")
            return Response({"token": token, "entries": entries, "summary": audio_bulk.summary(entries)})
        except audio.AudioError as exc:
            return self._error(exc)

    def delete(self, request):
        try:
            audio_bulk.discard(str(request.query_params.get("token", "")).strip())
        except audio.AudioError as exc:
            return self._error(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AudioZipView(APIView):
    """
    GET /audio/zip/?samples=AL-001,AL-002 - every recording of those samples
    as one zip (a folder per sample). Without `samples`, every sample of the
    project. Public, like the single files. Use ?project= in a plain link.
    With check=1: {files, samples, bytes} of that zip instead (200 even if empty).
    """

    permission_classes = [AllowAny]

    def get(self, request):
        db = request.arangodb
        known = audio_bulk.all_samples(db)
        wanted = [s.strip() for s in request.query_params.get("samples", "").split(",") if s.strip()]
        unknown = [s for s in wanted if s not in known]
        if unknown:
            return Response({"error": f"Unknown sample(s): {', '.join(unknown)}"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            files = audio_bulk.files_for(wanted or known)
        except audio.AudioError as exc:
            return Response({"error": str(exc)}, status=exc.status)
        if request.query_params.get("check"):
            # What the zip would hold, so the client can confirm or say "nothing
            # to download" instead of sending the browser to an error page.
            return Response({
                "files": len(files),
                "samples": len({sample for sample, _, _ in files}),
                "bytes": sum(os.path.getsize(path) for _, _, path in files if os.path.isfile(path)),
            })
        if not files:
            return Response({"error": "No recordings found."}, status=status.HTTP_404_NOT_FOUND)
        label = wanted[0] if len(wanted) == 1 else get_project_from_request(request)
        response = StreamingHttpResponse(audio_bulk.stream_zip(files), content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="audio-{label}.zip"'
        return response
