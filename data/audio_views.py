from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import SAFE_METHODS, AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from data import audio
from data.models import Sample, SamplePhrase, Transcription
from user.permissions import CanEditSample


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
