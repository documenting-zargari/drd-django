import os
import tempfile
from unittest.mock import MagicMock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from data import audio
from data.audio_views import AudioView

MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 100
FRAME_MP3 = b"\xff\xfb\x90\x00" + b"\x00" * 100


def _user(role="editor", allowed=None, global_admin=False):
    user = MagicMock()
    user.is_authenticated = True
    user.is_global_admin = global_admin
    user.get_role_for_project.return_value = role
    user.get_allowed_samples_for_project.return_value = allowed or []
    return user


class FakeCollection:
    def __init__(self, docs):
        self.docs = {d["_key"]: dict(d) for d in docs}

    def get(self, key):
        return self.docs.get(key)

    def find(self, query, limit=None):
        hits = [d for d in self.docs.values() if all(d.get(k) == v for k, v in query.items())]
        return iter(hits[:limit] if limit else hits)

    def update(self, doc):
        self.docs[doc["_key"]].update(doc)


def _db():
    collections = {
        "Samples": FakeCollection([{"_key": "s1", "sample_ref": "AL-001"}, {"_key": "s2", "sample_ref": "AL-002"}]),
        "SamplePhrases": FakeCollection([
            {"_key": "AL-001_80a", "sample": "AL-001", "phrase_ref": "80a", "has_recording": False},
        ]),
        "Transcriptions": FakeCollection([{"_key": "t1", "sample": "AL-001", "segment_no": 3}]),
    }
    db = MagicMock()
    db.collection.side_effect = lambda name: collections[name]
    db.collections = collections
    return db


class AudioNamingTests(SimpleTestCase):
    def test_names_match_what_the_client_requests(self):
        self.assertEqual(audio.filename("AL-001", "phrase", "80a"), "AL-001_80a.mp3")
        self.assertEqual(audio.filename("AL-001", "segment", "3"), "AL-001_SEG_3.mp3")
        self.assertEqual(audio.filename("AL-001", "transcription"), "AL-001_TRANS.mp3")

    def test_rejects_names_that_could_leave_the_sample_folder(self):
        for sample, kind, ref in [
            ("../etc", "transcription", None),
            ("AL-001", "phrase", "../x"),
            ("AL-001", "phrase", "a/b"),
            ("AL-001", "phrase", "1..2"),
            ("AL-001", "segment", "1a"),
            ("AL-001", "phrase", None),
            ("AL-001", "other", "1"),
        ]:
            with self.assertRaises(audio.AudioError, msg=(sample, kind, ref)):
                audio.filename(sample, kind, ref)

    def test_mp3_sniffing(self):
        self.assertTrue(audio.looks_like_mp3(MP3[:4]))
        self.assertTrue(audio.looks_like_mp3(FRAME_MP3[:4]))
        self.assertFalse(audio.looks_like_mp3(b"RIFF"))
        self.assertFalse(audio.looks_like_mp3(b""))

    @override_settings(AUDIO_ROOT=None)
    def test_unconfigured_storage_refuses(self):
        with self.assertRaises(audio.AudioError) as ctx:
            audio.file_path("AL-001", "transcription")
        self.assertEqual(ctx.exception.status, 503)


class AudioViewTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        override = override_settings(AUDIO_ROOT=self.tmp.name, AUDIO_MAX_BYTES=1024)
        override.enable()
        self.addCleanup(override.disable)
        self.db = _db()
        self.factory = APIRequestFactory()

    def _call(self, method, user=None, data=None, query=None):
        if method == "post":
            req = self.factory.post("/audio/", data, format="multipart")
        elif method == "delete":
            req = self.factory.delete("/audio/" + ("?" + "&".join(f"{k}={v}" for k, v in query.items())))
        else:
            req = self.factory.get("/audio/", query or {})
        req.arangodb = self.db
        if user:
            force_authenticate(req, user=user)
        return AudioView.as_view()(req)

    def _upload(self, user=None, content=MP3, **fields):
        data = {"sample": "AL-001", "kind": "phrase", "ref": "80a", **fields}
        data["file"] = SimpleUploadedFile("x.mp3", content, content_type="audio/mpeg")
        return self._call("post", user or _user(), data)

    def _path(self, name):
        return os.path.join(self.tmp.name, "AL-001", name)

    def test_upload_phrase_writes_file_and_sets_flag(self):
        resp = self._upload()
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(resp.data["url"], "/mp3/AL-001/AL-001_80a.mp3")
        with open(self._path("AL-001_80a.mp3"), "rb") as f:
            self.assertEqual(f.read(), MP3)
        self.assertTrue(self.db.collections["SamplePhrases"].get("AL-001_80a")["has_recording"])
        # No temp files left behind.
        self.assertEqual(os.listdir(os.path.dirname(self._path("x"))), ["AL-001_80a.mp3"])

    def test_upload_replaces_existing_file(self):
        self._upload()
        self._upload(content=FRAME_MP3)
        with open(self._path("AL-001_80a.mp3"), "rb") as f:
            self.assertEqual(f.read(), FRAME_MP3)

    def test_upload_segment_and_whole_recording(self):
        self.assertEqual(self._upload(kind="segment", ref="3").status_code, 201)
        self.assertEqual(self._upload(kind="transcription", ref="").status_code, 201)
        self.assertTrue(os.path.isfile(self._path("AL-001_SEG_3.mp3")))
        self.assertTrue(os.path.isfile(self._path("AL-001_TRANS.mp3")))

    def test_upload_rejects_unknown_targets(self):
        self.assertEqual(self._upload(ref="999").status_code, 400)
        self.assertEqual(self._upload(kind="segment", ref="9").status_code, 400)
        self.assertEqual(self._upload(sample="AL-002", kind="transcription").status_code, 400)
        self.assertEqual(self._upload(sample="XX-999").status_code, 400)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "XX-999")))

    def test_upload_rejects_non_mp3_and_oversized(self):
        self.assertEqual(self._upload(content=b"RIFF....WAVE").status_code, 400)
        self.assertEqual(self._upload(content=b"ID3" + b"\x00" * 2000).status_code, 413)
        self.assertFalse(os.path.exists(self._path("AL-001_80a.mp3")))

    def test_upload_requires_file(self):
        resp = self._call("post", _user(), {"sample": "AL-001", "kind": "phrase", "ref": "80a"})
        self.assertEqual(resp.status_code, 400)

    def test_permissions(self):
        self.assertIn(self._call("post", None, {"sample": "AL-001"}).status_code, (401, 403))
        self.assertEqual(self._upload(user=_user(role="viewer")).status_code, 403)
        self.assertEqual(self._upload(user=_user(allowed=["AL-002"])).status_code, 403)
        self.assertEqual(self._upload(user=_user(allowed=["AL-001"])).status_code, 201)

    def test_delete_removes_file_and_clears_flag(self):
        self._upload()
        resp = self._call("delete", _user(), query={"sample": "AL-001", "kind": "phrase", "ref": "80a"})
        self.assertEqual(resp.status_code, 204)
        self.assertFalse(os.path.exists(self._path("AL-001_80a.mp3")))
        self.assertFalse(self.db.collections["SamplePhrases"].get("AL-001_80a")["has_recording"])

    def test_delete_missing_file_is_404_and_clears_stale_flag(self):
        self.db.collections["SamplePhrases"].docs["AL-001_80a"]["has_recording"] = True
        resp = self._call("delete", _user(), query={"sample": "AL-001", "kind": "phrase", "ref": "80a"})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(self.db.collections["SamplePhrases"].get("AL-001_80a")["has_recording"])

    def test_delete_respects_sample_restrictions(self):
        self._upload()
        resp = self._call("delete", _user(allowed=["AL-002"]),
                          query={"sample": "AL-001", "kind": "phrase", "ref": "80a"})
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(os.path.exists(self._path("AL-001_80a.mp3")))

    def test_list_is_public(self):
        self._upload()
        self._upload(kind="transcription")
        resp = self._call("get", None, query={"sample": "AL-001"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["files"], ["AL-001_80a.mp3", "AL-001_TRANS.mp3"])
        self.assertEqual(self._call("get", None, query={"sample": "AL-002"}).data["files"], [])

    @override_settings(AUDIO_ROOT=None)
    def test_unconfigured_server_returns_503(self):
        self.assertEqual(self._upload().status_code, 503)
