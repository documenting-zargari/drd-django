import io
import os
import tempfile
import time
import zipfile
from unittest.mock import MagicMock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from data import audio, audio_bulk
from data.audio_views import AudioBulkView, AudioView, AudioZipView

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

    def test_replace_and_delete_keep_the_old_file_in_the_trash(self):
        self._upload()
        self._upload(content=FRAME_MP3)
        self._call("delete", _user(), query={"sample": "AL-001", "kind": "phrase", "ref": "80a"})
        trash = os.path.join(self.tmp.name, audio.TRASH_DIR)
        kept = sorted(
            open(os.path.join(trash, stamp, "AL-001", "AL-001_80a.mp3"), "rb").read()
            for stamp in os.listdir(trash)
        )
        self.assertEqual(sorted([MP3, FRAME_MP3]), kept)
        # The trash never shows up as a sample's recording.
        self.assertEqual(self._call("get", None, query={"sample": "AL-001"}).data["files"], [])


class ParseNameTests(SimpleTestCase):
    SAMPLES = {"AL-001", "AL", "AL_X", "AL_X_2"}

    def test_the_three_kinds(self):
        self.assertEqual(audio.parse_name("AL-001_80a.mp3", self.SAMPLES), ("AL-001", "phrase", "80a"))
        self.assertEqual(audio.parse_name("AL-001_SEG_3.mp3", self.SAMPLES), ("AL-001", "segment", "3"))
        self.assertEqual(audio.parse_name("AL-001_TRANS.MP3", self.SAMPLES), ("AL-001", "transcription", None))

    def test_longest_sample_wins_unless_the_folder_says_otherwise(self):
        self.assertEqual(audio.parse_name("AL_X_2_5.mp3", self.SAMPLES), ("AL_X_2", "phrase", "5"))
        self.assertEqual(audio.parse_name("AL_X_2_5.mp3", self.SAMPLES, folder="AL_X"), ("AL_X", "phrase", "2_5"))

    def test_bad_names(self):
        for name in ["AL-001_80a.wav", "XX-1_80a.mp3", "AL-001_.mp3", "AL-001_SEG_x.mp3", "AL-001_a..b.mp3"]:
            with self.assertRaises(audio.AudioError, msg=name):
                audio.parse_name(name, self.SAMPLES)


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


class AudioBulkTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        override = override_settings(AUDIO_ROOT=self.tmp.name, AUDIO_MAX_BYTES=1024)
        override.enable()
        self.addCleanup(override.disable)
        self.db = _db()
        self.db.collections["SamplePhrases"].docs["AL-001_81"] = {
            "_key": "AL-001_81", "sample": "AL-001", "phrase_ref": "81", "has_recording": False}
        self.factory = APIRequestFactory()

    def _post(self, data, user=None):
        req = self.factory.post("/audio/bulk/", data, format="multipart")
        req.arangodb = self.db
        force_authenticate(req, user=user or _user())
        return AudioBulkView.as_view()(req)

    def _stage(self, files, user=None):
        return self._post({"file": SimpleUploadedFile("a.zip", _zip(files), content_type="application/zip")}, user)

    def _path(self, name):
        return os.path.join(self.tmp.name, "AL-001", name)

    def _actions(self, resp):
        return {e["name"]: (e["action"], e.get("reason")) for e in resp.data["entries"]}

    def test_preview_writes_nothing_and_explains_each_file(self):
        os.makedirs(os.path.dirname(self._path("x")))
        open(self._path("AL-001_81.mp3"), "wb").write(MP3)
        resp = self._stage({
            "AL-001/AL-001_80a.mp3": MP3,
            "AL-001_81.mp3": FRAME_MP3,
            "AL-001_SEG_3.mp3": MP3,
            "AL-001_999.mp3": MP3,
            "AL-002_TRANS.mp3": MP3,
            "notes.txt": b"hi",
            "AL-001_SEG_4.mp3": b"RIFF",
            "big/AL-001_TRANS.mp3": b"ID3" + b"\0" * 2000,
            "__MACOSX/AL-001/._AL-001_80a.mp3": b"junk",
            "AL-001/.DS_Store": b"junk",
        })
        self.assertEqual(resp.status_code, 200, resp.data)
        actions = self._actions(resp)
        self.assertEqual(actions["AL-001/AL-001_80a.mp3"][0], "new")
        self.assertEqual(actions["AL-001_81.mp3"][0], "replace")
        self.assertEqual(actions["AL-001_SEG_3.mp3"][0], "new")
        self.assertIn("no phrase 999", actions["AL-001_999.mp3"][1])
        self.assertIn("no connected speech", actions["AL-002_TRANS.mp3"][1])
        self.assertEqual(actions["notes.txt"][0], "error")
        self.assertIn("no segment 4", actions["AL-001_SEG_4.mp3"][1])
        self.assertIn("too large", actions["big/AL-001_TRANS.mp3"][1])
        self.assertEqual(len(actions), 8)  # macOS clutter ignored
        self.assertEqual(resp.data["summary"], {"new": 2, "replace": 1, "error": 5})
        self.assertFalse(os.path.exists(self._path("AL-001_80a.mp3")))
        self.assertEqual(open(self._path("AL-001_81.mp3"), "rb").read(), MP3)

    def test_apply_without_replace_keeps_existing_recordings(self):
        os.makedirs(os.path.dirname(self._path("x")))
        open(self._path("AL-001_81.mp3"), "wb").write(MP3)
        token = self._stage({"AL-001_80a.mp3": FRAME_MP3, "AL-001_81.mp3": FRAME_MP3}).data["token"]
        resp = self._post({"token": token, "replace": "false"})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["written"], 1)
        self.assertEqual(open(self._path("AL-001_80a.mp3"), "rb").read(), FRAME_MP3)
        self.assertEqual(open(self._path("AL-001_81.mp3"), "rb").read(), MP3)
        self.assertTrue(self.db.collections["SamplePhrases"].get("AL-001_80a")["has_recording"])
        # The staged zip is gone once applied.
        self.assertEqual(self._post({"token": token}).status_code, 404)

    def test_apply_with_replace_moves_old_files_to_one_trash_folder(self):
        os.makedirs(os.path.dirname(self._path("x")))
        open(self._path("AL-001_81.mp3"), "wb").write(MP3)
        open(self._path("AL-001_80a.mp3"), "wb").write(MP3)
        token = self._stage({"AL-001_80a.mp3": FRAME_MP3, "AL-001_81.mp3": FRAME_MP3}).data["token"]
        resp = self._post({"token": token, "replace": "true"})
        self.assertEqual(resp.data["written"], 2)
        self.assertEqual(open(self._path("AL-001_81.mp3"), "rb").read(), FRAME_MP3)
        trash = os.path.join(self.tmp.name, audio.TRASH_DIR)
        (stamp,) = os.listdir(trash)
        self.assertEqual(sorted(os.listdir(os.path.join(trash, stamp, "AL-001"))),
                         ["AL-001_80a.mp3", "AL-001_81.mp3"])

    def test_duplicates_only_first_used(self):
        resp = self._stage({"a/AL-001_80a.mp3": MP3, "b/AL-001_80a.mp3": FRAME_MP3})
        actions = self._actions(resp)
        self.assertEqual(actions["a/AL-001_80a.mp3"][0], "new")
        self.assertIn("more than once", actions["b/AL-001_80a.mp3"][1])

    def test_paths_in_the_zip_cannot_escape(self):
        token = self._stage({"../../AL-001_80a.mp3": MP3, "/abs/AL-001_81.mp3": MP3}).data["token"]
        self._post({"token": token, "replace": "true"})
        self.assertTrue(os.path.isfile(self._path("AL-001_80a.mp3")))
        self.assertTrue(os.path.isfile(self._path("AL-001_81.mp3")))

    def test_sample_restriction_and_roles(self):
        actions = self._actions(self._stage({"AL-001_80a.mp3": MP3}, user=_user(allowed=["AL-002"])))
        self.assertIn("no edit rights", actions["AL-001_80a.mp3"][1])
        self.assertEqual(self._stage({"AL-001_80a.mp3": MP3}, user=_user(role="viewer")).status_code, 403)
        req = self.factory.post("/audio/bulk/", {}, format="multipart")
        req.arangodb = self.db
        self.assertIn(AudioBulkView.as_view()(req).status_code, (401, 403))

    def test_not_a_zip_and_bad_token(self):
        resp = self._post({"file": SimpleUploadedFile("a.zip", b"nope")})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, ".incoming")), [])
        self.assertEqual(self._post({"token": "../../etc"}).status_code, 400)

    def test_staged_zips_expire(self):
        token = self._stage({"AL-001_80a.mp3": MP3}).data["token"]
        path = os.path.join(self.tmp.name, ".incoming", f"{token}.zip")
        old = time.time() - audio_bulk.STAGED_MAX_AGE - 10
        os.utime(path, (old, old))
        self._stage({"AL-001_81.mp3": MP3})
        self.assertFalse(os.path.exists(path))


class AudioZipTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        override = override_settings(AUDIO_ROOT=self.tmp.name)
        override.enable()
        self.addCleanup(override.disable)
        self.db = _db()
        for sample, name, content in [("AL-001", "AL-001_80a.mp3", MP3), ("AL-001", "AL-001_TRANS.mp3", FRAME_MP3),
                                      ("AL-002", "AL-002_1.mp3", MP3), ("ZZ-9", "ZZ-9_1.mp3", MP3)]:
            os.makedirs(os.path.join(self.tmp.name, sample), exist_ok=True)
            open(os.path.join(self.tmp.name, sample, name), "wb").write(content)

    def _get(self, query=""):
        req = APIRequestFactory().get("/audio/zip/" + query)
        req.arangodb = self.db
        return AudioZipView.as_view()(req)

    def _names(self, resp):
        self.assertEqual(resp.status_code, 200)
        data = b"".join(resp.streaming_content)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self.assertIsNone(zf.testzip())
            return {n: zf.read(n) for n in zf.namelist()}

    def test_selected_samples(self):
        resp = self._get("?samples=AL-001")
        self.assertIn('filename="audio-AL-001.zip"', resp["Content-Disposition"])
        self.assertEqual(self._names(resp), {"AL-001/AL-001_80a.mp3": MP3, "AL-001/AL-001_TRANS.mp3": FRAME_MP3})

    def test_whole_project_only_includes_its_own_samples(self):
        self.db.collections["Samples"].docs["s3"] = {"_key": "s3", "sample_ref": "Gurbet Varieties"}
        self.assertEqual(sorted(self._names(self._get())),
                         ["AL-001/AL-001_80a.mp3", "AL-001/AL-001_TRANS.mp3", "AL-002/AL-002_1.mp3"])

    def test_check_reports_what_the_zip_would_hold(self):
        resp = self._get("?samples=AL-001,AL-002&check=1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, {"files": 3, "samples": 2, "bytes": 2 * len(MP3) + len(FRAME_MP3)})
        os.remove(os.path.join(self.tmp.name, "AL-002", "AL-002_1.mp3"))
        self.assertEqual(self._get("?samples=AL-002&check=1").data, {"files": 0, "samples": 0, "bytes": 0})

    def test_unknown_sample_and_empty(self):
        self.assertEqual(self._get("?samples=ZZ-9").status_code, 400)
        os.remove(os.path.join(self.tmp.name, "AL-002", "AL-002_1.mp3"))
        self.assertEqual(self._get("?samples=AL-002").status_code, 404)

    def test_downloaded_zip_uploads_again(self):
        data = b"".join(self._get("?samples=AL-001").streaming_content)
        entries = audio_bulk.plan(io.BytesIO(data), self.db)
        self.assertEqual({e["name"]: e["action"] for e in entries},
                         {"AL-001/AL-001_80a.mp3": "replace", "AL-001/AL-001_TRANS.mp3": "replace"})
