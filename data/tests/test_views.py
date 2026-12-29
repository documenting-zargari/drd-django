from unittest.mock import MagicMock
from rest_framework.test import APIRequestFactory, force_authenticate

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, SimpleTestCase
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request

from data.sample_scope import _SAMPLES_AQL


def _mock_user(is_admin=False, show_hidden=False):
    user = MagicMock()
    user.is_authenticated = True
    user.is_global_admin = is_admin
    user.show_hidden_samples = show_hidden
    return user


ALL_SAMPLES = [
    {"sample_ref": "AL-001", "dialect_name": "Dialect A", "visible": "Yes", "country_code": "AL"},
    {"sample_ref": "AL-002", "dialect_name": "Dialect B", "visible": "Yes", "country_code": "AL"},
    {"sample_ref": "HIDDEN-01", "dialect_name": "Dialect Hidden", "visible": "No", "country_code": "AL"},
]


def _mock_arango_db():
    """Returns a mock db where:
       - collection.find({"visible": "Yes"}) yields only visible
       - collection.all() yields every sample
    """
    visible = [s for s in ALL_SAMPLES if s["visible"] == "Yes"]

    def find(query):
        return iter([s for s in ALL_SAMPLES if all(s.get(k) == v for k, v in query.items())])

    def all_():
        return iter(ALL_SAMPLES)

    collection = MagicMock()
    collection.find.side_effect = find
    collection.all.side_effect = all_

    def aql_execute(q, bind_vars=None):
        # Used for the phrase-search helpers: "FOR s IN Samples FILTER s.visible == 'Yes' RETURN s.sample_ref"
        # and the unfiltered variant.
        if "FILTER" in q:
            return iter([s["sample_ref"] for s in visible])
        return iter([s["sample_ref"] for s in ALL_SAMPLES])

    db = MagicMock()
    db.collection.return_value = collection
    db.aql.execute.side_effect = aql_execute
    return db


def _drf_request(user, method="get", path="/samples/", query=None, data=None):
    factory = RequestFactory()
    if method == "get":
        raw = factory.get(path, query or {})
    else:
        raw = factory.post(path, data or {}, content_type="application/json")
    req = Request(raw)
    req.user = user
    req.arangodb = _mock_arango_db()
    req.arango_error = None
    return req


class SampleViewSetQuerysetTests(SimpleTestCase):
    """Unit test SampleViewSet.get_queryset() visibility logic."""

    def setUp(self):
        self.admin = _mock_user(is_admin=True, show_hidden=False)
        self.regular = _mock_user()

    def _make_viewset(self, user):
        from data.views import SampleViewSet
        vs = SampleViewSet()
        vs.request = _drf_request(user)
        return vs

    def test_anonymous_sees_only_visible(self):
        vs = self._make_viewset(AnonymousUser())
        refs = [s["sample_ref"] for s in vs.get_queryset()]
        self.assertIn("AL-001", refs)
        self.assertNotIn("HIDDEN-01", refs)

    def test_regular_user_sees_only_visible(self):
        vs = self._make_viewset(self.regular)
        refs = [s["sample_ref"] for s in vs.get_queryset()]
        self.assertNotIn("HIDDEN-01", refs)

    def test_admin_without_flag_sees_only_visible(self):
        self.admin.show_hidden_samples = False
        vs = self._make_viewset(self.admin)
        refs = [s["sample_ref"] for s in vs.get_queryset()]
        self.assertNotIn("HIDDEN-01", refs)

    def test_admin_with_flag_sees_all(self):
        self.admin.show_hidden_samples = True
        vs = self._make_viewset(self.admin)
        refs = [s["sample_ref"] for s in vs.get_queryset()]
        self.assertIn("AL-001", refs)
        self.assertIn("HIDDEN-01", refs)


class SamplesWithTranscriptionsTests(SimpleTestCase):
    """The per-sample connected speech counts (shown as a total before a
    search) cover only samples the user may see, like the search itself."""

    def _visible_bind(self, user):
        from data.views import SampleViewSet
        vs = SampleViewSet()
        req = _drf_request(user, path="/samples/with-transcriptions/")
        db = MagicMock()
        db.aql.execute.side_effect = lambda q, bind_vars=None, **kw: iter(
            [] if "Transcriptions" in q else (["AL-001"] if "visible == 'Yes'" in q else ["AL-001", "HIDDEN-01"])
        )
        req.arangodb = db
        vs.request = req
        vs.with_transcriptions(req)
        counts_call = next(c for c in db.aql.execute.call_args_list if "Transcriptions" in c.args[0])
        return counts_call.kwargs["bind_vars"]["visible"]

    def test_anonymous_counts_only_visible_samples(self):
        self.assertEqual(self._visible_bind(AnonymousUser()), ["AL-001"])

    def test_admin_showing_hidden_samples_counts_all(self):
        admin = _mock_user(is_admin=True, show_hidden=True)
        self.assertEqual(self._visible_bind(admin), ["AL-001", "HIDDEN-01"])


class AnswerIncludeHiddenTests(SimpleTestCase):
    """Unit test AnswerViewSet.include_hidden()."""

    def setUp(self):
        self.admin = _mock_user(is_admin=True, show_hidden=False)
        self.regular = _mock_user()

    def _make_viewset(self, user, method="get", query=None, data=None):
        from data.views import AnswerViewSet
        vs = AnswerViewSet()
        vs.request = _drf_request(user, method=method, path="/answers/", query=query, data=data)
        return vs

    def test_regular_user_default_false(self):
        vs = self._make_viewset(self.regular)
        self.assertFalse(vs.include_hidden())

    def test_query_param_true(self):
        vs = self._make_viewset(self.regular, query={"include_hidden": "true"})
        self.assertTrue(vs.include_hidden())

    def test_admin_with_flag_true(self):
        self.admin.show_hidden_samples = True
        vs = self._make_viewset(self.admin)
        self.assertTrue(vs.include_hidden())

    def test_admin_without_flag_false(self):
        self.admin.show_hidden_samples = False
        vs = self._make_viewset(self.admin)
        self.assertFalse(vs.include_hidden())


class AnswerMatchedFieldTests(SimpleTestCase):
    """Unit test AnswerViewSet._matched_field() — regression for the map
    display bug (24 Sept 2026 agenda): a searched-field's answer must be
    stamped with the field that actually matched, not left for the client
    to guess (it used to fall back to a hardcoded 'form'/'marker'/
    'inflection' priority, which is wrong whenever the answer also happens
    to carry a 'form' field alongside the field that was searched)."""

    def test_matches_the_searched_field_not_form(self):
        from data.views import AnswerViewSet
        answer = {"question_id": 42, "form": "jakh", "phonology": "j-"}
        search_filters = [{"question_id": 42, "field": "phonology", "value": "j-"}]
        self.assertEqual(AnswerViewSet._matched_field(answer, search_filters), "phonology")

    def test_matches_correct_criterion_among_several_on_same_question(self):
        from data.views import AnswerViewSet
        answer = {"question_id": 7, "preposition_origin": "inherited", "preposition_type": "ANDE"}
        search_filters = [
            {"question_id": 7, "field": "preposition_type", "value": "ANDE"},
        ]
        self.assertEqual(AnswerViewSet._matched_field(answer, search_filters), "preposition_type")

    def test_ignores_criteria_for_a_different_question(self):
        from data.views import AnswerViewSet
        answer = {"question_id": 7, "case": "nominative"}
        search_filters = [{"question_id": 99, "field": "case", "value": "nominative"}]
        self.assertIsNone(AnswerViewSet._matched_field(answer, search_filters))

    def test_no_matching_value_returns_none(self):
        from data.views import AnswerViewSet
        answer = {"question_id": 7, "case": "nominative"}
        search_filters = [{"question_id": 7, "field": "case", "value": "locative"}]
        self.assertIsNone(AnswerViewSet._matched_field(answer, search_filters))

    def test_empty_value_criterion_matches_field_present(self):
        # "search all answers for this question" for a specific field
        # (tables.component.ts onSearchCriterionConfirmed) - still
        # attributes the field, same as any other criterion.
        from data.views import AnswerViewSet
        answer = {"question_id": 1483, "form": "jakh", "phonology": "j-"}
        search_filters = [{"question_id": 1483, "field": "phonology", "value": ""}]
        self.assertEqual(AnswerViewSet._matched_field(answer, search_filters), "phonology")

    def test_empty_value_criterion_matches_even_when_field_missing(self):
        # AQL's `null LIKE "%%"` is true, so an answer with no value at all
        # for the searched field is still included by the query - it must
        # still be attributed to that field, not silently fall through.
        from data.views import AnswerViewSet
        answer = {"question_id": 1483, "form": "jakh"}  # no 'phonology' key
        search_filters = [{"question_id": 1483, "field": "phonology", "value": ""}]
        self.assertEqual(AnswerViewSet._matched_field(answer, search_filters), "phonology")

    def test_matched_fields_lists_every_matching_criterion_once(self):
        # Origin + form=(any) on one question: the comparison table needs
        # both, to show "form (origin)" (5 Oct 2026).
        from data.views import AnswerViewSet
        answer = {"question_id": 1936, "form": "trebul", "origin": "Current-L2"}
        search_filters = [
            {"question_id": 1936, "field": "origin", "value": "Current-L2"},
            {"question_id": 1936, "field": "form", "value": ""},
            {"question_id": 1936, "field": "origin", "value": "L2"},
            {"question_id": 1936, "field": "case", "value": "nominative"},
        ]
        self.assertEqual(AnswerViewSet._matched_fields(answer, search_filters), ["origin", "form"])


class AnswerCompoundFieldSearchTests(SimpleTestCase):
    """Regression for the Tables '|'-compound field zero-results bug (25
    Sept 2026): a cell whose spec field is e.g. "source|language" (see
    field-eval.ts splitFieldNames) used to get passed verbatim into AQL as
    `answer.source|language LIKE ...` - not valid attribute syntax - which
    the surrounding except-and-return-[] swallowed, silently returning zero
    results. get_queryset now expands a compound field into one condition
    per sub-field, OR'd together."""

    def _request(self, query):
        factory = RequestFactory()
        raw = factory.get("/answers/", query)
        req = Request(raw)
        req.user = _mock_user()

        captured = {}

        def aql_execute(q, bind_vars=None):
            if "c.is_leaf == true" in q:
                return iter([753, 42])  # questions exist
            if "FOR s IN Samples" in q:
                return iter(["AL-001"])
            captured["aql"] = q
            captured["bind_vars"] = bind_vars
            return iter([{"question_id": 753, "sample": "AL-001", "source": "Inherited"}])

        db = MagicMock()
        db.aql.execute.side_effect = aql_execute
        req.arangodb = db
        req.arango_error = None
        return req, captured

    def _make_viewset(self, request):
        from data.views import AnswerViewSet
        vs = AnswerViewSet()
        vs.request = request
        return vs

    def test_compound_field_expands_to_or_across_subfields(self):
        req, captured = self._request({"search": "753,source|language,Inherited"})
        results = list(self._make_viewset(req).get_queryset())
        self.assertEqual(len(results), 1)
        self.assertIn(" OR ", captured["aql"])
        self.assertIn("answer.source LIKE", captured["aql"])
        self.assertIn("answer.language LIKE", captured["aql"])
        self.assertEqual(results[0]["matched_field"], "source")

    def test_single_compound_criterion_under_and_operator_is_not_an_intersection(self):
        # Only one criterion was entered (a single cell click) - it just
        # expands to two possible fields. operator=AND must not treat those
        # two expanded conditions as two separate criteria to intersect.
        req, captured = self._request({
            "search": "753,source|language,Inherited",
            "operator": "AND",
        })
        list(self._make_viewset(req).get_queryset())
        self.assertNotIn("INTERSECTION", captured["aql"])

    def test_two_real_criteria_with_one_compound_still_intersect_by_criterion(self):
        # Two actual criteria (different questions), one of them compound -
        # AND must intersect by criterion (2 sample sets), not by expanded
        # condition count (3).
        req, captured = self._request({
            "search": ["753,source|language,Inherited", "42,form,jakh"],
            "operator": "AND",
        })
        list(self._make_viewset(req).get_queryset())
        self.assertIn("INTERSECTION(sample_match_0, sample_match_1)", captured["aql"])


class AnswerSuggestionsTests(SimpleTestCase):
    """Unit test AnswerViewSet.suggestions() — request validation and AQL wiring."""

    def setUp(self):
        self.user = _mock_user()

    def _request(self, query):
        factory = RequestFactory()
        raw = factory.get("/answers/suggestions/", query)
        req = Request(raw)
        req.user = self.user

        def aql_execute(q, bind_vars=None):
            if "COLLECT" in q:
                return iter([{"value": "Yes", "count": 3}, {"value": "No", "count": 1}])
            return iter(["AL-001", "AL-002"])  # visible sample refs lookup

        db = MagicMock()
        db.aql.execute.side_effect = aql_execute
        req.arangodb = db
        req.arango_error = None
        return req, db

    def _make_viewset(self, request):
        from data.views import AnswerViewSet
        vs = AnswerViewSet()
        vs.request = request
        return vs

    def test_missing_question_id_400(self):
        req, _ = self._request({"field": "form"})
        resp = self._make_viewset(req).suggestions(req)
        self.assertEqual(resp.status_code, 400)

    def test_missing_field_400(self):
        req, _ = self._request({"question_id": "1"})
        resp = self._make_viewset(req).suggestions(req)
        self.assertEqual(resp.status_code, 400)

    def test_non_integer_question_id_400(self):
        req, _ = self._request({"question_id": "abc", "field": "form"})
        resp = self._make_viewset(req).suggestions(req)
        self.assertEqual(resp.status_code, 400)

    def test_protected_field_rejected(self):
        req, _ = self._request({"question_id": "1", "field": "sample"})
        resp = self._make_viewset(req).suggestions(req)
        self.assertEqual(resp.status_code, 400)

    def test_valid_request_returns_suggestions(self):
        req, db = self._request({"question_id": "1", "field": "form", "q": "y"})
        resp = self._make_viewset(req).suggestions(req)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data, [{"value": "Yes", "count": 3}, {"value": "No", "count": 1}])

        collect_call = next(c for c in db.aql.execute.call_args_list if "COLLECT" in c.args[0])
        bind_vars = collect_call.kwargs["bind_vars"]
        self.assertEqual(bind_vars["qid"], 1)
        self.assertEqual(bind_vars["field_names"], ["form"])
        self.assertEqual(bind_vars["q"], "y")

    # Regression for the Origin-cell "no autocomplete options" bug (27 Sept
    # 2026): a `|`-compound field (e.g. "source|language") used to be
    # passed straight through as a single AQL attribute name, which never
    # exists on an Answer doc, so ArangoDB found nothing and the
    # autocomplete silently showed no options.
    def test_compound_field_splits_into_field_names(self):
        req, db = self._request({"question_id": "754", "field": "source|language", "q": ""})
        resp = self._make_viewset(req).suggestions(req)
        self.assertEqual(resp.status_code, 200)

        collect_call = next(c for c in db.aql.execute.call_args_list if "COLLECT" in c.args[0])
        bind_vars = collect_call.kwargs["bind_vars"]
        self.assertEqual(bind_vars["field_names"], ["source", "language"])

    def test_compound_field_rejected_if_any_subfield_protected(self):
        req, _ = self._request({"question_id": "1", "field": "form|sample"})
        resp = self._make_viewset(req).suggestions(req)
        self.assertEqual(resp.status_code, 400)


# ---------------------------------------------------------------------------
# Phrase test fixtures
#
# The Phrases collection was replaced by MasterPhrases (one doc per
# phrase_ref, carrying english/conjugated/question_ids/category_ids) plus
# SamplePhrases (one doc per sample recording, keyed by "{sample}_{phrase_ref}").
# See extract/master_phrases_migration/PLAN.md.
# ---------------------------------------------------------------------------

MASTER_PHRASES = [
    {"phrase_ref": "80a", "english": "brother", "conjugated": False, "question_ids": [], "category_ids": []},
    {"phrase_ref": "81", "english": "sister", "conjugated": False, "question_ids": [], "category_ids": []},
]

SAMPLE_PHRASES = [
    {"_key": "AL-001_80a", "phrase_ref": "80a", "phrase": "phrako", "sample": "AL-001", "has_recording": True},
    {"_key": "AL-002_80a", "phrase_ref": "80a", "phrase": "phral", "sample": "AL-002", "has_recording": False},
    {"_key": "HIDDEN-01_80a", "phrase_ref": "80a", "phrase": "phralo", "sample": "HIDDEN-01", "has_recording": False},
    {"_key": "AL-001_81", "phrase_ref": "81", "phrase": "phen", "sample": "AL-001", "has_recording": True},
    {"_key": "AL-002_81", "phrase_ref": "81", "phrase": "pheni", "sample": "AL-002", "has_recording": False},
]

VISIBLE_REFS = ["AL-001", "AL-002"]
ALL_REFS     = ["AL-001", "AL-002", "HIDDEN-01"]


class _FakePhraseDB:
    """
    Fake ArangoDB for the phrase list/search/export endpoints. Rather than
    parsing real AQL, dispatches on distinctive substrings of the query
    text (same approach the pre-migration mock used) and computes the
    answer directly against in-memory MasterPhrases/SamplePhrases fixtures
    — mirrors exactly what the real AQL in data/views.py does for the
    DOCUMENT()-based joins between the two collections.
    """

    def __init__(self, master_phrases=None, sample_phrases=None, samples=None):
        self.master_phrases = {m["phrase_ref"]: m for m in (master_phrases if master_phrases is not None else MASTER_PHRASES)}
        self.sample_phrases = {sp["_key"]: sp for sp in (sample_phrases if sample_phrases is not None else SAMPLE_PHRASES)}
        self.samples = samples if samples is not None else ALL_SAMPLES

    def _merged(self, sp, sample_label=None):
        # question_ids/category_ids deliberately omitted — list/search/
        # export no longer return them (bulky, unused by any bulk-list
        # consumer; see PhraseViewSet.links for the on-demand replacement).
        m = self.master_phrases.get(sp["phrase_ref"], {})
        out = {
            **sp,
            "english": m.get("english"),
            "conjugated": m.get("conjugated"),
        }
        if sample_label is not None:
            out["sample_label"] = sample_label
        return out

    def _export_row(self, sp, sample_label):
        m = self.master_phrases.get(sp["phrase_ref"], {})
        return {
            "phrase_ref": sp["phrase_ref"],
            "sample": sp["sample"],
            "sample_label": sample_label,
            "phrase": sp["phrase"],
            "english": m.get("english"),
            "conjugated": m.get("conjugated"),
            "has_recording": sp.get("has_recording"),
        }

    def collection(self, name):
        col = MagicMock()
        store = {"SamplePhrases": self.sample_phrases, "MasterPhrases": self.master_phrases}.get(name, {})
        col.find.side_effect = lambda q: iter([v for v in store.values() if all(v.get(k) == val for k, val in q.items())])
        return col

    def aql_execute(self, query, bind_vars=None):
        bv = bind_vars or {}
        is_export = "has_recording: phrase.has_recording" in query

        # sample_refs resolution when not explicitly provided (used by both
        # the search and export general branches before building bind_vars)
        if query == "FOR s IN Samples RETURN s.sample_ref":
            return iter([s["sample_ref"] for s in self.samples])
        if query == "FOR s IN Samples FILTER s.visible == 'Yes' RETURN s.sample_ref":
            return iter([s["sample_ref"] for s in self.samples if s.get("visible") == "Yes"])
        # data.sample_scope: every sample's filter fields
        if query == _SAMPLES_AQL:
            return iter(self.samples)

        # get_queryset: GET /phrases/?sample=
        if "FOR sp IN SamplePhrases" in query and "FILTER sp.sample == @sample" in query and "DOCUMENT" in query:
            sample = bv["sample"]
            return iter([self._merged(sp) for sp in self.sample_phrases.values() if sp["sample"] == sample])

        # phrase_list: GET /phrases/list/
        if "RETURN { phrase_ref: m.phrase_ref, english: m.english }" in query:
            return iter([{"phrase_ref": m["phrase_ref"], "english": m["english"]} for m in self.master_phrases.values()])

        # search/export phrase_ref (exact match) branch
        if 'LET m = DOCUMENT(CONCAT("MasterPhrases/", @phrase_ref))' in query:
            phrase_ref = bv.get("phrase_ref")
            m = self.master_phrases.get(phrase_ref)
            if not m:
                return iter([])
            sample_refs = bv.get("sample_refs")
            visible_only = "FILTER s.visible == 'Yes'" in query
            rows = []
            for sp in self.sample_phrases.values():
                if sp["phrase_ref"] != phrase_ref:
                    continue
                if sample_refs and sp["sample"] not in sample_refs:
                    continue
                s = next((x for x in self.samples if x["sample_ref"] == sp["sample"]), None)
                if s is None:
                    continue
                if visible_only and s.get("visible") != "Yes":
                    continue
                label = f"Label {sp['sample']}"
                rows.append(self._export_row(sp, label) if is_export else self._merged(sp, label))
            return iter(rows)

        # search/export general (free-text) branch
        if "LET candidate_keys = UNIQUE" in query:
            query_lower = bv.get("query", "")
            sample_refs = bv.get("sample_refs", ALL_REFS)
            search_romani = bv.get("search_romani", True)
            search_english = bv.get("search_english", True)

            romani_keys = set()
            if search_romani:
                romani_keys = {sp["_key"] for sp in self.sample_phrases.values()
                                if sp["sample"] in sample_refs and query_lower in sp["phrase"].lower()}
            english_keys = set()
            if search_english:
                english_refs = {m["phrase_ref"] for m in self.master_phrases.values()
                                 if query_lower in (m.get("english") or "").lower()}
                english_keys = {sp["_key"] for sp in self.sample_phrases.values()
                                 if sp["phrase_ref"] in english_refs and sp["sample"] in sample_refs}
            candidate_keys = sorted(romani_keys | english_keys)

            if "RETURN LENGTH(candidate_keys)" in query:
                return iter([len(candidate_keys)])

            rows = []
            for key in candidate_keys:
                sp = self.sample_phrases[key]
                label = f"Label {sp['sample']}"
                rows.append(self._export_row(sp, label) if is_export else self._merged(sp, label))

            if is_export:
                return iter(rows)
            offset = bv.get("offset", 0)
            page_size = bv.get("page_size", 50)
            return iter(rows[offset:offset + page_size])

        return iter([])


def _phrase_request(user, method="get", data=None, query=None, db=None):
    factory = RequestFactory()
    path = "/phrases/"
    if method == "post":
        req = MagicMock(spec=Request)
        req.data = data or {}
        req.query_params = MagicMock(**{"get.return_value": None, "__contains__": lambda s, k: False})
    else:
        raw = factory.get(path, query or {})
        req = Request(raw)
    req.user = user
    fake = db or _FakePhraseDB()
    mock_db = MagicMock()
    mock_db.aql.execute.side_effect = fake.aql_execute
    mock_db.collection.side_effect = fake.collection
    req.arangodb = mock_db
    req.arango_error = None
    return req


def _phrase_viewset(user, method="get", data=None, query=None):
    from data.views import PhraseViewSet
    vs = PhraseViewSet()
    vs.request = _phrase_request(user, method=method, data=data, query=query)
    vs.kwargs = {}
    vs.format_kwarg = None
    vs.action = "search" if method == "post" else "list"
    return vs


# ---------------------------------------------------------------------------
# GET /phrases/?sample= — get_queryset
# ---------------------------------------------------------------------------

class PhraseGetQuerysetTests(SimpleTestCase):

    def setUp(self):
        self.user = _mock_user()

    def test_returns_phrases_for_sample(self):
        vs = _phrase_viewset(self.user, query={"sample": "AL-001"})
        result = vs.get_queryset()
        refs = [p["sample"] for p in result]
        self.assertTrue(all(r == "AL-001" for r in refs))

    def test_missing_sample_raises_404(self):
        from rest_framework.exceptions import NotFound
        vs = _phrase_viewset(self.user)
        with self.assertRaises(NotFound):
            vs.get_queryset()

    def test_results_sorted_by_phrase_ref(self):
        vs = _phrase_viewset(self.user, query={"sample": "AL-001"})
        result = vs.get_queryset()
        phrase_refs = [p["phrase_ref"] for p in result]
        self.assertEqual(phrase_refs, sorted(phrase_refs, key=lambda x: (int(''.join(filter(str.isdigit, x)) or 0), x)))

    def test_result_includes_master_fields(self):
        vs = _phrase_viewset(self.user, query={"sample": "AL-001"})
        result = vs.get_queryset()
        for p in result:
            self.assertIn("english", p)
            self.assertIn("conjugated", p)

    def test_result_omits_question_and_category_ids(self):
        # Bulky (avg ~56 ints/phrase) and unused by any list/search
        # consumer — fetch via GET /phrases/{key}/links/ instead.
        vs = _phrase_viewset(self.user, query={"sample": "AL-001"})
        result = vs.get_queryset()
        for p in result:
            self.assertNotIn("question_ids", p)
            self.assertNotIn("category_ids", p)


# ---------------------------------------------------------------------------
# GET /phrases/list/ — phrase_list action
# ---------------------------------------------------------------------------

class PhraseListActionTests(SimpleTestCase):

    def setUp(self):
        self.user = _mock_user()

    def _call(self):
        from data.views import PhraseViewSet
        vs = PhraseViewSet()
        vs.request = _phrase_request(self.user)
        vs.kwargs = {}
        vs.format_kwarg = None
        return vs.phrase_list(vs.request)

    def test_returns_unique_phrase_refs(self):
        response = self._call()
        refs = [item["phrase_ref"] for item in response.data]
        self.assertEqual(len(refs), len(set(refs)))

    def test_returns_only_phrase_ref_and_english(self):
        response = self._call()
        for item in response.data:
            self.assertIn("phrase_ref", item)
            self.assertIn("english", item)

    def test_one_record_per_master_phrase(self):
        # MASTER_PHRASES has 2 entries ("80a", "81") even though "80a" has
        # 3 sample recordings — one row per MasterPhrase, not per sample.
        response = self._call()
        self.assertEqual(len(response.data), 2)


# ---------------------------------------------------------------------------
# POST /phrases/search/ — text search path
# ---------------------------------------------------------------------------

class PhraseSearchTextTests(SimpleTestCase):

    def setUp(self):
        self.user = _mock_user()
        self.admin = _mock_user(is_admin=True, show_hidden=True)

    def _search(self, user, data):
        from data.views import PhraseViewSet
        vs = PhraseViewSet()
        vs.request = _phrase_request(user, method="post", data=data)
        vs.kwargs = {}
        vs.format_kwarg = None
        return vs.search(vs.request)

    def test_query_too_short_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            self._search(self.user, {"query": "b"})

    def test_empty_query_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            self._search(self.user, {})

    def test_text_search_returns_paginated_response(self):
        response = self._search(self.user, {"query": "brother"})
        self.assertIn("count", response.data)
        self.assertIn("results", response.data)
        self.assertIn("page", response.data)

    def test_text_search_finds_matching_phrases(self):
        response = self._search(self.user, {"query": "brother", "field": "english"})
        self.assertGreater(response.data["count"], 0)
        for phrase in response.data["results"]:
            self.assertIn("brother", phrase.get("english", "").lower())

    def test_regular_user_excludes_hidden_samples(self):
        response = self._search(self.user, {"query": "brother", "field": "english"})
        samples = [p["sample"] for p in response.data["results"]]
        self.assertNotIn("HIDDEN-01", samples)

    def test_admin_with_flag_includes_hidden_samples(self):
        response = self._search(self.admin, {"query": "brother", "field": "english"})
        samples = [p["sample"] for p in response.data["results"]]
        self.assertIn("HIDDEN-01", samples)

    def test_sample_refs_filter_restricts_results(self):
        response = self._search(self.user, {"query": "brother", "field": "english", "sample_refs": ["AL-001"]})
        samples = [p["sample"] for p in response.data["results"]]
        self.assertTrue(all(s == "AL-001" for s in samples))

    def test_results_include_sample_label(self):
        response = self._search(self.user, {"query": "sister", "field": "english"})
        for phrase in response.data["results"]:
            self.assertIn("sample_label", phrase)

    def test_romani_field_searches_phrase_text(self):
        response = self._search(self.user, {"query": "phrako", "field": "romani"})
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["sample"], "AL-001")


# ---------------------------------------------------------------------------
# POST /phrases/search/ — phrase_ref path
# ---------------------------------------------------------------------------

class PhraseSearchByRefTests(SimpleTestCase):

    def setUp(self):
        self.user = _mock_user()
        self.admin = _mock_user(is_admin=True, show_hidden=True)

    def _search(self, user, data):
        from data.views import PhraseViewSet
        vs = PhraseViewSet()
        vs.request = _phrase_request(user, method="post", data=data)
        vs.kwargs = {}
        vs.format_kwarg = None
        return vs.search(vs.request)

    def test_phrase_ref_does_not_require_query(self):
        response = self._search(self.user, {"phrase_ref": "80a"})
        self.assertIn("results", response.data)

    def test_phrase_ref_with_short_query_does_not_raise(self):
        response = self._search(self.user, {"phrase_ref": "80a", "query": "b"})
        self.assertIn("results", response.data)

    def test_phrase_ref_returns_all_visible_samples(self):
        response = self._search(self.user, {"phrase_ref": "80a"})
        samples = [p["sample"] for p in response.data["results"]]
        self.assertIn("AL-001", samples)
        self.assertIn("AL-002", samples)

    def test_phrase_ref_excludes_hidden_for_regular_user(self):
        response = self._search(self.user, {"phrase_ref": "80a"})
        samples = [p["sample"] for p in response.data["results"]]
        self.assertNotIn("HIDDEN-01", samples)

    def test_phrase_ref_includes_hidden_for_admin(self):
        response = self._search(self.admin, {"phrase_ref": "80a"})
        samples = [p["sample"] for p in response.data["results"]]
        self.assertIn("HIDDEN-01", samples)

    def test_phrase_ref_returns_no_pagination(self):
        response = self._search(self.user, {"phrase_ref": "80a"})
        self.assertEqual(response.data["count"], len(response.data["results"]))

    def test_phrase_ref_sample_refs_filter(self):
        response = self._search(self.user, {"phrase_ref": "80a", "sample_refs": ["AL-001"]})
        samples = [p["sample"] for p in response.data["results"]]
        self.assertEqual(samples, ["AL-001"])

    def test_unknown_phrase_ref_returns_empty(self):
        response = self._search(self.user, {"phrase_ref": "999z"})
        self.assertEqual(response.data["results"], [])
        self.assertEqual(response.data["count"], 0)

    def test_no_query_no_phrase_ref_raises(self):
        with self.assertRaises(ValidationError):
            self._search(self.user, {"phrase_ref": ""})


# ---------------------------------------------------------------------------
# POST /phrases/export/
# ---------------------------------------------------------------------------

class PhraseExportTests(SimpleTestCase):

    def setUp(self):
        self.user = _mock_user()
        self.admin = _mock_user(is_admin=True, show_hidden=True)

    def _export(self, user, data):
        from data.views import PhraseViewSet
        vs = PhraseViewSet()
        vs.request = _phrase_request(user, method="post", data=data)
        vs.kwargs = {}
        vs.format_kwarg = None
        return vs.export(vs.request)

    def test_text_export_requires_query(self):
        with self.assertRaises(ValidationError):
            self._export(self.user, {})

    def test_text_export_query_too_short(self):
        with self.assertRaises(ValidationError):
            self._export(self.user, {"query": "b"})

    def test_text_export_returns_list(self):
        response = self._export(self.user, {"query": "sister", "field": "english"})
        self.assertIsInstance(response.data, list)

    def test_text_export_excludes_hidden(self):
        response = self._export(self.user, {"query": "brother", "field": "english"})
        samples = [r["sample"] for r in response.data]
        self.assertNotIn("HIDDEN-01", samples)

    def test_text_export_admin_includes_hidden(self):
        response = self._export(self.admin, {"query": "brother", "field": "english"})
        samples = [r["sample"] for r in response.data]
        self.assertIn("HIDDEN-01", samples)

    def test_phrase_ref_export_no_query_needed(self):
        response = self._export(self.user, {"phrase_ref": "80a"})
        self.assertIsInstance(response.data, list)

    def test_phrase_ref_export_excludes_hidden(self):
        response = self._export(self.user, {"phrase_ref": "80a"})
        samples = [r["sample"] for r in response.data]
        self.assertNotIn("HIDDEN-01", samples)

    def test_phrase_ref_export_admin_includes_hidden(self):
        response = self._export(self.admin, {"phrase_ref": "80a"})
        samples = [r["sample"] for r in response.data]
        self.assertIn("HIDDEN-01", samples)

    def test_phrase_ref_export_contains_expected_fields(self):
        response = self._export(self.user, {"phrase_ref": "80a"})
        self.assertGreater(len(response.data), 0)
        for row in response.data:
            for field in ("phrase_ref", "sample", "phrase", "english", "has_recording"):
                self.assertIn(field, row)


# ---------------------------------------------------------------------------
# _get_question_hierarchy_ids helper
# ---------------------------------------------------------------------------

def _category_chain(hierarchy_ids):
    """Categories nodes forming one root-first chain whose last id is a
    research question — what the cached category tree loads (see
    data.category_tree)."""
    parents = [None] + list(hierarchy_ids[:-1])
    return [
        {"id": i, "name": f"c{i}", "parent_id": p, "is_leaf": i == hierarchy_ids[-1]}
        for i, p in zip(hierarchy_ids, parents)
    ]


def _is_tree_load(query):
    from data.category_tree import _LOAD_AQL
    return query == _LOAD_AQL


class QuestionHierarchyIdsTests(SimpleTestCase):
    """Unit tests for _get_question_hierarchy_ids in data.views."""

    def setUp(self):
        from data.views import _get_question_hierarchy_ids
        self.resolve = _get_question_hierarchy_ids

    def _db(self, hierarchy_ids=None):
        db = MagicMock()
        db.aql.execute.side_effect = lambda q, **kw: iter(_category_chain(hierarchy_ids) if hierarchy_ids else [])
        return db

    def test_returns_hierarchy_ids_when_question_found(self):
        db = self._db([1, 4, 5, 6])
        self.assertEqual(self.resolve(db, 6), [1, 4, 5, 6])

    def test_returns_none_when_question_not_found(self):
        db = self._db(hierarchy_ids=None)
        self.assertIsNone(self.resolve(db, 999))

    def test_returns_none_for_a_branch_category(self):
        db = self._db([1, 4, 5, 6])
        self.assertIsNone(self.resolve(db, 5))

    def test_returns_none_when_question_id_is_none(self):
        db = self._db()
        self.assertIsNone(self.resolve(db, None))
        db.aql.execute.assert_not_called()


# ---------------------------------------------------------------------------
# GET /phrases/by-answer/
# ---------------------------------------------------------------------------

class _FakeByAnswerPhraseDB:
    """
    Fake ArangoDB for PhraseViewSet.by_answer. Mirrors the two AQL shapes
    the real view issues: the phrase_overrides.include override path, and
    the normal question_ids/category_ids-matching path — both then joining
    to SamplePhrases by direct key lookup (DOCUMENT), same as the real
    implementation.
    """

    def __init__(self, answer, question=None, master_phrases=None, sample_phrases=None):
        self.answer = answer
        self.question = question
        self.master_phrases = {m["phrase_ref"]: m for m in (master_phrases or [])}
        self.sample_phrases = {sp["_key"]: sp for sp in (sample_phrases or [])}

    def collection(self, name):
        col = MagicMock()
        if name == "Answers":
            col.get.side_effect = lambda key: self.answer if self.answer and self.answer.get("_key") == key else None
        else:
            col.get.side_effect = lambda key: None
        return col

    def _merge(self, sp, m):
        # question_ids/category_ids deliberately omitted from the response —
        # see PhraseGetQuerysetTests.test_result_omits_question_and_category_ids.
        return {
            **sp,
            "english": m.get("english"),
            "conjugated": m.get("conjugated"),
        }

    def aql_execute(self, query, bind_vars=None):
        bv = bind_vars or {}

        if _is_tree_load(query):
            return iter(_category_chain(self.question["hierarchy_ids"]) if self.question else [])

        # question_overrides.include/exclude live on SamplePhrases now; the
        # fixtures here don't set them, so this always no-ops (empty override).
        if "FOR sp IN SamplePhrases" in query and "question_overrides.include" in query:
            return iter([])

        if "FOR phrase_ref IN @include" in query:
            include = bv["include"]
            exclude = set(bv.get("exclude") or [])
            sample = bv["sample"]
            rows = []
            for ref in include:
                if ref in exclude:
                    continue
                sp = self.sample_phrases.get(f"{sample}_{ref}")
                if not sp:
                    continue
                m = self.master_phrases.get(ref, {})
                rows.append(self._merge(sp, m))
            return iter(rows)

        if "FOR m IN MasterPhrases" in query and "@category_id IN" in query:
            category_id = bv["category_id"]
            hierarchy_ids = set(bv["hierarchy_ids"])
            exclude = set(bv.get("exclude") or [])
            sample = bv["sample"]
            rows = []
            for m in self.master_phrases.values():
                if m["phrase_ref"] in exclude:
                    continue
                if category_id in (m.get("question_ids") or []) or (set(m.get("category_ids") or []) & hierarchy_ids):
                    sp = self.sample_phrases.get(f"{sample}_{m['phrase_ref']}")
                    if not sp:
                        continue
                    rows.append(self._merge(sp, m))
            return iter(rows)

        return iter([])


class PhrasesByAnswerTests(SimpleTestCase):

    def setUp(self):
        self.user = _mock_user()

    def _call(self, answer, question=None, master_phrases=None, sample_phrases=None):
        from data.views import PhraseViewSet
        fake = _FakeByAnswerPhraseDB(answer, question=question, master_phrases=master_phrases, sample_phrases=sample_phrases)
        mock_db = MagicMock()
        mock_db.aql.execute.side_effect = fake.aql_execute
        mock_db.collection.side_effect = fake.collection
        factory = RequestFactory()
        raw = factory.get("/phrases/by-answer/", {"answer_key": answer.get("_key", "k1") if answer else "k1"})
        req = Request(raw)
        req.user = self.user
        req.arangodb = mock_db
        req.arango_error = None
        vs = PhraseViewSet()
        vs.request = req
        vs.kwargs = {}
        vs.format_kwarg = None
        vs.action = "by_answer"
        return vs.by_answer(req)

    def test_matches_via_question_ids(self):
        m = {"phrase_ref": "1", "english": "brother", "conjugated": False, "question_ids": [10], "category_ids": []}
        sp = {"_key": "AL-001_1", "phrase_ref": "1", "phrase": "phrako", "sample": "AL-001", "has_recording": True}
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10}
        question = {"hierarchy_ids": [1, 10]}
        response = self._call(answer, question=question, master_phrases=[m], sample_phrases=[sp])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

    def test_matches_via_category_ids(self):
        m = {"phrase_ref": "1", "english": "brother", "conjugated": False, "question_ids": [], "category_ids": [4]}
        sp = {"_key": "AL-001_1", "phrase_ref": "1", "phrase": "phrako", "sample": "AL-001", "has_recording": True}
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10}
        question = {"hierarchy_ids": [1, 4, 10]}  # question 10 falls under category 4
        response = self._call(answer, question=question, master_phrases=[m], sample_phrases=[sp])
        self.assertEqual(len(response.data), 1)

    def test_returns_empty_when_no_match(self):
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10}
        question = {"hierarchy_ids": [1, 10]}
        response = self._call(answer, question=question, master_phrases=[], sample_phrases=[])
        self.assertEqual(list(response.data), [])

    def test_override_include_replaces_normal_match(self):
        # Normal (question-based) matching would find phrase_ref "2"; the
        # override should replace that entirely with phrase_ref "1" — this
        # is what preserves per-answer precision for the heterogeneous
        # questions (see extract/tag_divergence.md).
        m1 = {"phrase_ref": "1", "english": "brother", "conjugated": False, "question_ids": [], "category_ids": []}
        m2 = {"phrase_ref": "2", "english": "sister", "conjugated": False, "question_ids": [10], "category_ids": []}
        sp1 = {"_key": "AL-001_1", "phrase_ref": "1", "phrase": "phrako", "sample": "AL-001", "has_recording": True}
        sp2 = {"_key": "AL-001_2", "phrase_ref": "2", "phrase": "phen", "sample": "AL-001", "has_recording": True}
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10,
                  "phrase_overrides": {"include": ["1"], "exclude": []}}
        question = {"hierarchy_ids": [1, 10]}
        response = self._call(answer, question=question, master_phrases=[m1, m2], sample_phrases=[sp1, sp2])
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["phrase_ref"], "1")

    def test_override_exclude_removes_from_normal_match(self):
        m1 = {"phrase_ref": "1", "english": "brother", "conjugated": False, "question_ids": [10], "category_ids": []}
        m2 = {"phrase_ref": "2", "english": "sister", "conjugated": False, "question_ids": [10], "category_ids": []}
        sp1 = {"_key": "AL-001_1", "phrase_ref": "1", "phrase": "phrako", "sample": "AL-001", "has_recording": True}
        sp2 = {"_key": "AL-001_2", "phrase_ref": "2", "phrase": "phen", "sample": "AL-001", "has_recording": True}
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10,
                  "phrase_overrides": {"include": [], "exclude": ["2"]}}
        question = {"hierarchy_ids": [1, 10]}
        response = self._call(answer, question=question, master_phrases=[m1, m2], sample_phrases=[sp1, sp2])
        refs = [p["phrase_ref"] for p in response.data]
        self.assertEqual(refs, ["1"])

    def test_missing_answer_key_raises_400(self):
        from data.views import PhraseViewSet
        fake = _FakeByAnswerPhraseDB(answer=None)
        mock_db = MagicMock()
        mock_db.aql.execute.side_effect = fake.aql_execute
        mock_db.collection.side_effect = fake.collection
        factory = RequestFactory()
        raw = factory.get("/phrases/by-answer/")  # no answer_key param
        req = Request(raw)
        req.user = self.user
        req.arangodb = mock_db
        req.arango_error = None
        vs = PhraseViewSet()
        vs.request = req
        vs.kwargs = {}
        vs.format_kwarg = None
        with self.assertRaises((ValidationError, Exception)):
            vs.by_answer(req)


# ---------------------------------------------------------------------------
# GET /transcriptions/by-answer/
# ---------------------------------------------------------------------------

class _FakeByAnswerTranscriptionDB:
    """Mirrors the two AQL shapes TranscriptionViewSet.by_answer issues:
    the transcription_overrides.include override path (direct key lookups,
    still sample-scoped), and the normal question_ids/category_ids match."""

    def __init__(self, answer, question=None, transcriptions=None):
        self.answer = answer
        self.question = question
        self.transcriptions = {t["_key"]: t for t in (transcriptions or [])}

    def collection(self, name):
        col = MagicMock()
        if name == "Answers":
            col.get.side_effect = lambda key: self.answer if self.answer and self.answer.get("_key") == key else None
        else:
            col.get.side_effect = lambda key: None
        return col

    def aql_execute(self, query, bind_vars=None):
        bv = bind_vars or {}

        if _is_tree_load(query):
            return iter(_category_chain(self.question["hierarchy_ids"]) if self.question else [])

        if "FOR key IN @include" in query:
            include = bv["include"]
            exclude = set(bv.get("exclude") or [])
            sample = bv["sample"]
            rows = []
            for key in include:
                if key in exclude:
                    continue
                t = self.transcriptions.get(key)
                if t and t.get("sample") == sample:
                    rows.append(t)
            return iter(rows)

        if "FOR transcription IN Transcriptions" in query:
            sample = bv["sample"]
            category_id = bv["category_id"]
            hierarchy_ids = set(bv["hierarchy_ids"])
            exclude = set(bv.get("exclude") or [])
            rows = []
            for t in self.transcriptions.values():
                if t["sample"] != sample or t["_key"] in exclude:
                    continue
                if category_id in (t.get("question_ids") or []) or (set(t.get("category_ids") or []) & hierarchy_ids):
                    rows.append(t)
            return iter(rows)

        return iter([])


class TranscriptionsByAnswerTests(SimpleTestCase):

    def setUp(self):
        self.user = _mock_user()

    def _call(self, answer, question=None, transcriptions=None):
        from data.views import TranscriptionViewSet
        fake = _FakeByAnswerTranscriptionDB(answer, question=question, transcriptions=transcriptions)
        mock_db = MagicMock()
        mock_db.aql.execute.side_effect = fake.aql_execute
        mock_db.collection.side_effect = fake.collection
        factory = RequestFactory()
        raw = factory.get("/transcriptions/by-answer/", {"answer_key": answer.get("_key", "k1")})
        req = Request(raw)
        req.user = self.user
        req.arangodb = mock_db
        req.arango_error = None
        vs = TranscriptionViewSet()
        vs.request = req
        vs.kwargs = {}
        vs.format_kwarg = None
        vs.action = "by_answer"
        return vs.by_answer(req)

    def test_matches_via_question_ids(self):
        t = {"_key": "t1", "sample": "AL-001", "segment_no": 1, "question_ids": [10], "category_ids": []}
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10}
        question = {"hierarchy_ids": [1, 10]}
        response = self._call(answer, question=question, transcriptions=[t])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

    def test_matches_via_category_ids(self):
        t = {"_key": "t1", "sample": "AL-001", "segment_no": 1, "question_ids": [], "category_ids": [4]}
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10}
        question = {"hierarchy_ids": [1, 4, 10]}
        response = self._call(answer, question=question, transcriptions=[t])
        self.assertEqual(len(response.data), 1)

    def test_returns_empty_when_no_match(self):
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10}
        question = {"hierarchy_ids": [1, 10]}
        response = self._call(answer, question=question, transcriptions=[])
        self.assertEqual(list(response.data), [])

    def test_override_include_replaces_normal_match(self):
        t1 = {"_key": "t1", "sample": "AL-001", "segment_no": 1, "question_ids": [], "category_ids": []}
        t2 = {"_key": "t2", "sample": "AL-001", "segment_no": 2, "question_ids": [10], "category_ids": []}
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10,
                  "transcription_overrides": {"include": ["t1"], "exclude": []}}
        question = {"hierarchy_ids": [1, 10]}
        response = self._call(answer, question=question, transcriptions=[t1, t2])
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["_key"], "t1")

    def test_override_include_respects_sample_scoping(self):
        # t1 matches by key but belongs to a different sample than the
        # answer — must still be excluded, same as the real endpoint (an
        # override computed across all samples shouldn't leak across them).
        t1 = {"_key": "t1", "sample": "OTHER-001", "segment_no": 1, "question_ids": [], "category_ids": []}
        answer = {"_key": "a1", "sample": "AL-001", "question_id": 10,
                  "transcription_overrides": {"include": ["t1"], "exclude": []}}
        question = {"hierarchy_ids": [1, 10]}
        response = self._call(answer, question=question, transcriptions=[t1])
        self.assertEqual(list(response.data), [])


# ---------------------------------------------------------------------------
# Concordance: whole-word / diacritics-fold / country-scope helpers
# ---------------------------------------------------------------------------

class CountryCodeAliasTests(SimpleTestCase):
    def test_expand_with_legacy_aliases_adds_known_alias(self):
        from data.country_codes import expand_with_legacy_aliases
        self.assertEqual(expand_with_legacy_aliases(["FI"]), {"FI", "FIN"})

    def test_expand_with_legacy_aliases_passes_through_unmapped_code(self):
        from data.country_codes import expand_with_legacy_aliases
        self.assertEqual(expand_with_legacy_aliases(["AL"]), {"AL"})

    def test_expand_with_legacy_aliases_handles_multiple_codes(self):
        from data.country_codes import expand_with_legacy_aliases
        out = expand_with_legacy_aliases(["FI", "AL"])
        self.assertEqual(out, {"FI", "FIN", "AL"})


class ConcordanceHelperTests(SimpleTestCase):
    """Pure-function coverage for the concordance search helpers in data.views."""

    def test_fold_text_strips_diacritics_and_lowercases(self):
        from data.views import _fold_text
        self.assertEqual(_fold_text("Čhavo ŠUKAR džala"), "chavo sukar dzala")
        self.assertEqual(_fold_text("phral"), "phral")
        self.assertEqual(_fold_text(None), "")

    def test_parse_concord_options_defaults(self):
        from data.views import _parse_concord_options
        req = MagicMock()
        req.data ={}
        self.assertEqual(_parse_concord_options(req), ("substring", True))

    def test_parse_concord_options_reads_match_and_fold(self):
        from data.views import _parse_concord_options
        req = MagicMock()
        req.data ={"match": "whole_word", "fold": False}
        self.assertEqual(_parse_concord_options(req), ("whole_word", False))
        req.data = {"match": "bogus", "fold": "0"}
        self.assertEqual(_parse_concord_options(req), ("substring", False))
        req.data = {"fold": "true"}
        self.assertEqual(_parse_concord_options(req), ("substring", True))

    def test_concord_search_filter_substring_uses_norm_lower_like(self):
        from data.views import _concord_search_filter
        clause, _ = _concord_search_filter("t", ["transcription"], "substring", True)
        self.assertIn('LIKE(t.transcription, CONCAT("%", @query, "%"))', clause)
        self.assertIn('"norm_lower"', clause)

    def test_concord_search_filter_whole_word_uses_token_analyzer(self):
        from data.views import _concord_search_filter
        folded, _ = _concord_search_filter("sp", ["phrase"], "whole_word", True)
        self.assertIn('sp.phrase IN TOKENS(@query, "concord_fold")', folded)
        self.assertIn('ANALYZER(sp.phrase IN TOKENS(@query, "concord_fold"), "concord_fold")', folded)
        preserving, _ = _concord_search_filter("sp", ["phrase"], "whole_word", False)
        self.assertIn('"concord"', preserving)
        self.assertNotIn("concord_fold", preserving)

    def test_concord_search_filter_both_fields_ored(self):
        from data.views import _concord_search_filter
        clause, _ = _concord_search_filter("t", ["transcription", "english"], "whole_word", True)
        self.assertIn(" OR ", clause)
        self.assertIn("t.transcription IN TOKENS", clause)
        self.assertIn("t.english IN TOKENS", clause)

    def test_concord_fields_maps_field_param(self):
        from data.views import _concord_fields
        self.assertEqual(_concord_fields("romani", "transcription"), ["transcription"])
        self.assertEqual(_concord_fields("english", "transcription"), ["english"])
        self.assertEqual(_concord_fields("both", "transcription"), ["transcription", "english"])


class PhraseSearchConcordanceTests(SimpleTestCase):
    """POST /phrases/search/ with the new match / country_codes params."""

    def setUp(self):
        self.user = _mock_user()

    def _search(self, data):
        from data.views import PhraseViewSet
        vs = PhraseViewSet()
        vs.request = _phrase_request(self.user, method="post", data=data)
        vs.kwargs = {}
        vs.format_kwarg = None
        vs.action = "search"
        return vs.search(vs.request)

    def test_country_codes_scope_restricts_to_matching_country(self):
        resp = self._search({"query": "phr", "field": "romani", "country_codes": ["AL"]})
        self.assertEqual(resp.status_code, 200)
        samples = {r["sample"] for r in resp.data["results"]}
        self.assertTrue(samples <= {"AL-001", "AL-002"})
        self.assertTrue(len(resp.data["results"]) > 0)

    def test_country_codes_with_no_matching_country_returns_nothing(self):
        resp = self._search({"query": "phr", "field": "romani", "country_codes": ["RO"]})
        self.assertEqual(resp.data["count"], 0)

    def test_match_whole_word_is_accepted(self):
        resp = self._search({"query": "phral", "field": "romani", "match": "whole_word"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("results", resp.data)


class ConcordanceFrequencyTests(SimpleTestCase):
    """POST /{phrases,transcriptions}/frequency/ input validation + echo."""

    def setUp(self):
        self.user = _mock_user()

    def _phrase_freq(self, data):
        from data.views import PhraseViewSet
        vs = PhraseViewSet()
        vs.request = _phrase_request(self.user, method="post", data=data)
        vs.kwargs = {}
        vs.format_kwarg = None
        vs.action = "frequency"
        return vs.frequency(vs.request)

    def _transcription_freq(self, data):
        from data.views import TranscriptionViewSet
        req = MagicMock(spec=Request)
        req.data = data
        req.user = self.user
        db = MagicMock()
        # visible-refs + country + frequency AQL all funnel through here
        db.aql.execute.side_effect = lambda q, bind_vars=None: iter(
            ["AL-001", "AL-002"] if "RETURN s.sample_ref" in q
            else [{"total_occurrences": 3, "document_matches": 2, "sample_count": 1,
                   "dialect_count": 1, "country_count": 1,
                   "by_country": [{"country_code": "AL", "count": 3}],
                   "forms": [{"form": "gaba", "count": 3}]}]
        )
        req.arangodb = db
        req.arango_error = None
        vs = TranscriptionViewSet()
        vs.request = req
        vs.kwargs = {}
        vs.format_kwarg = None
        vs.action = "frequency"
        return vs.frequency(req)

    def test_phrase_frequency_rejects_short_query(self):
        with self.assertRaises(ValidationError):
            self._phrase_freq({"query": "a"})

    def test_transcription_frequency_rejects_short_query(self):
        with self.assertRaises(ValidationError):
            self._transcription_freq({"query": "a"})

    def test_transcription_frequency_echoes_match_and_fold(self):
        resp = self._transcription_freq({"query": "gaba", "match": "whole_word", "fold": False})
        self.assertEqual(resp.data["query"], "gaba")
        self.assertEqual(resp.data["match"], "whole_word")
        self.assertEqual(resp.data["fold"], False)
        self.assertEqual(resp.data["total_occurrences"], 3)
        self.assertEqual(resp.data["by_country"], [{"country_code": "AL", "count": 3}])


# ---------------------------------------------------------------------------
# POST /{transcriptions,phrases}/wordlist/  — alphabetical de-duped word list
# ---------------------------------------------------------------------------

class ConcordanceWordlistTests(SimpleTestCase):
    def setUp(self):
        self.user = _mock_user()

    def _run(self, viewset_name, data):
        from data import views
        vs = getattr(views, viewset_name)()
        req = MagicMock(spec=Request)
        req.data = data
        req.user = self.user
        self.calls = []

        def aql(q, bind_vars=None):
            self.calls.append((q, bind_vars or {}))
            if q == _SAMPLES_AQL:
                return iter([{"sample_ref": r, "country_code": "AL"} for r in ["AL-001", "AL-002"]]
                            + [{"sample_ref": "RO-009", "country_code": "RO"}])
            if "RETURN s.sample_ref" in q:
                return iter(["AL-001", "AL-002", "RO-009"])
            # the wordlist AQL itself
            return iter([{
                "count": 2, "total": 5,
                "results": [{"word": "aro", "count": 3}, {"word": "phral", "count": 2}],
            }])

        db = MagicMock()
        db.aql.execute.side_effect = aql
        req.arangodb = db
        req.arango_error = None
        vs.request = req
        vs.kwargs = {}
        vs.format_kwarg = None
        vs.action = "wordlist"
        return vs.wordlist(req)

    def _wordlist_aql(self):
        return next(q for q, _ in self.calls if "COLLECT word = w" in q)

    def _wordlist_bind(self):
        return next(b for q, b in self.calls if "COLLECT word = w" in q)

    def test_transcriptions_wordlist_shape(self):
        resp = self._run("TranscriptionViewSet", {"sample_refs": ["AL-001"]})
        self.assertEqual(resp.data["count"], 2)
        self.assertEqual(resp.data["total"], 5)
        self.assertEqual(resp.data["page"], 1)
        self.assertEqual(resp.data["page_size"], 200)
        self.assertEqual(resp.data["results"][0], {"word": "aro", "count": 3})

    def test_phrases_wordlist_uses_sample_phrases_collection(self):
        self._run("PhraseViewSet", {})
        self.assertIn("FOR d IN SamplePhrases", self._wordlist_aql())
        self.assertIn("TOKENS(d.phrase,", self._wordlist_aql())

    def test_transcriptions_wordlist_uses_transcriptions_collection(self):
        self._run("TranscriptionViewSet", {})
        self.assertIn("FOR d IN Transcriptions", self._wordlist_aql())
        self.assertIn("TOKENS(d.transcription,", self._wordlist_aql())

    def test_fold_selects_analyzer(self):
        self._run("TranscriptionViewSet", {"fold": True})
        self.assertIn('"concord_fold"', self._wordlist_aql())
        self._run("TranscriptionViewSet", {"fold": False})
        self.assertIn('"concord"', self._wordlist_aql())
        self.assertNotIn("concord_fold", self._wordlist_aql())

    def test_prefix_and_paging_forwarded(self):
        self._run("PhraseViewSet", {"prefix": "PhR", "page": 3, "page_size": 50})
        aql, bind = self._wordlist_aql(), self._wordlist_bind()
        self.assertIn("STARTS_WITH(w, @prefix)", aql)
        self.assertEqual(bind["prefix"], "phr")      # lower-cased
        self.assertEqual(bind["offset"], 100)         # (3 - 1) * 50
        self.assertEqual(bind["page_size"], 50)

    def test_no_prefix_omits_filter(self):
        self._run("PhraseViewSet", {})
        self.assertNotIn("STARTS_WITH", self._wordlist_aql())
        self.assertNotIn("prefix", self._wordlist_bind())

    def test_sort_count_orders_by_frequency(self):
        self._run("PhraseViewSet", {"sort": "count"})
        self.assertIn("SORT r.n DESC", self._wordlist_aql())
        self._run("PhraseViewSet", {"sort": "alpha"})
        self.assertIn("SORT r.word", self._wordlist_aql())
        self.assertNotIn("r.n DESC", self._wordlist_aql())

    def test_country_codes_scope_forwarded_to_sample_refs(self):
        self._run("PhraseViewSet", {"country_codes": ["AL"]})
        bind = self._wordlist_bind()
        self.assertEqual(sorted(bind["sample_refs"]), ["AL-001", "AL-002"])

    def test_page_size_capped_at_1000(self):
        self._run("TranscriptionViewSet", {"page_size": 99999})
        self.assertEqual(self._wordlist_bind()["page_size"], 1000)


# ---------------------------------------------------------------------------
# POST / PATCH / DELETE /transcriptions/ — create, partial_update, destroy
# ---------------------------------------------------------------------------

class _FakeTranscriptionWriteDB:
    """Minimal fake for the transcription write endpoints: a set of known
    sample_refs, an in-memory Transcriptions collection, and the leaf /
    branch id sets the link validation queries check against."""

    def __init__(self, samples=None, transcriptions=None,
                 leaf_question_ids=None, branch_category_ids=None):
        self.samples = samples if samples is not None else ["AL-001"]
        self.transcriptions = {t["_key"]: dict(t) for t in (transcriptions or [])}
        self.leaf_question_ids = set(leaf_question_ids if leaf_question_ids is not None else [10, 11])
        self.branch_category_ids = set(branch_category_ids if branch_category_ids is not None else [4, 5])
        self._auto = 0

    def collection(self, name):
        col = MagicMock()
        if name == "Samples":
            col.find.side_effect = lambda spec, limit=None: (
                [{"sample_ref": spec["sample_ref"]}]
                if spec.get("sample_ref") in self.samples else []
            )
        elif name == "Transcriptions":
            col.get.side_effect = lambda key: self.transcriptions.get(key)

            def _insert(doc):
                self._auto += 1
                key = doc.get("_key") or f"auto{self._auto}"
                self.transcriptions[key] = {**doc, "_key": key}
                return {"_key": key}

            def _update(doc):
                key = doc["_key"]
                self.transcriptions[key].update({k: v for k, v in doc.items() if k != "_key"})
                return {"_key": key}

            col.insert.side_effect = _insert
            col.update.side_effect = _update
            col.delete.side_effect = lambda key: self.transcriptions.pop(key, None)
        return col

    def aql_execute(self, query, bind_vars=None):
        bv = bind_vars or {}
        if "FILTER t.sample == @s AND t.segment_no == @n" in query:
            hits = [1 for t in self.transcriptions.values()
                    if t.get("sample") == bv["s"] and t.get("segment_no") == bv["n"]]
            return iter(hits[:1])
        if "Categories" in query and "is_leaf == true" in query:
            return iter([i for i in bv["ids"] if i in self.leaf_question_ids])
        if "Categories" in query and "is_leaf != true" in query:
            return iter([i for i in bv["ids"] if i in self.branch_category_ids])
        return iter([])


def _transcription_write_viewset(data=None, pk=None, db=None):
    from data.views import TranscriptionViewSet
    fake = db or _FakeTranscriptionWriteDB()
    mock_db = MagicMock()
    mock_db.aql.execute.side_effect = fake.aql_execute
    mock_db.collection.side_effect = fake.collection
    req = MagicMock(spec=Request)
    req.data = data or {}
    req.arangodb = mock_db
    req.arango_error = None
    vs = TranscriptionViewSet()
    vs.request = req
    vs.kwargs = {"pk": pk} if pk else {}
    vs.format_kwarg = None
    return vs, fake


class TranscriptionCreateTests(SimpleTestCase):

    def test_creates_segment(self):
        vs, fake = _transcription_write_viewset(
            {"sample": "AL-001", "segment_no": 3, "transcription": "text",
             "question_ids": [10], "category_ids": [4]}
        )
        resp = vs.create(vs.request)
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.data["sample"], "AL-001")
        self.assertEqual(resp.data["segment_no"], 3)
        self.assertEqual(resp.data["question_ids"], [10])
        self.assertEqual(len(fake.transcriptions), 1)

    def test_missing_segment_no_is_400(self):
        vs, _ = _transcription_write_viewset({"sample": "AL-001"})
        resp = vs.create(vs.request)
        self.assertEqual(resp.status_code, 400)

    def test_non_integer_segment_no_is_400(self):
        vs, _ = _transcription_write_viewset({"sample": "AL-001", "segment_no": "abc"})
        resp = vs.create(vs.request)
        self.assertEqual(resp.status_code, 400)

    def test_unknown_sample_is_400(self):
        vs, _ = _transcription_write_viewset({"sample": "NOPE-001", "segment_no": 1})
        resp = vs.create(vs.request)
        self.assertEqual(resp.status_code, 400)

    def test_duplicate_segment_is_409(self):
        db = _FakeTranscriptionWriteDB(
            transcriptions=[{"_key": "t1", "sample": "AL-001", "segment_no": 1}]
        )
        vs, _ = _transcription_write_viewset({"sample": "AL-001", "segment_no": 1}, db=db)
        resp = vs.create(vs.request)
        self.assertEqual(resp.status_code, 409)

    def test_invalid_question_id_is_400(self):
        vs, _ = _transcription_write_viewset(
            {"sample": "AL-001", "segment_no": 2, "question_ids": [999]}
        )
        resp = vs.create(vs.request)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("999", resp.data["error"])

    def test_branch_id_rejected_as_question_id(self):
        # a branch category id is not a valid leaf research question id
        vs, _ = _transcription_write_viewset(
            {"sample": "AL-001", "segment_no": 2, "question_ids": [4]}
        )
        resp = vs.create(vs.request)
        self.assertEqual(resp.status_code, 400)


class TranscriptionPartialUpdateTests(SimpleTestCase):

    def _db(self):
        return _FakeTranscriptionWriteDB(transcriptions=[{
            "_key": "t1", "sample": "AL-001", "segment_no": 1,
            "transcription": "old", "question_ids": [], "category_ids": [],
        }])

    def test_updates_question_ids(self):
        db = self._db()
        vs, _ = _transcription_write_viewset({"question_ids": [10, 11]}, pk="t1", db=db)
        resp = vs.partial_update(vs.request, pk="t1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(db.transcriptions["t1"]["question_ids"], [10, 11])

    def test_invalid_question_id_is_400(self):
        vs, _ = _transcription_write_viewset({"question_ids": [999]}, pk="t1", db=self._db())
        resp = vs.partial_update(vs.request, pk="t1")
        self.assertEqual(resp.status_code, 400)

    def test_invalid_category_id_is_400(self):
        vs, _ = _transcription_write_viewset({"category_ids": [999]}, pk="t1", db=self._db())
        resp = vs.partial_update(vs.request, pk="t1")
        self.assertEqual(resp.status_code, 400)

    def test_no_editable_fields_is_400(self):
        vs, _ = _transcription_write_viewset({"sample": "XX"}, pk="t1", db=self._db())
        resp = vs.partial_update(vs.request, pk="t1")
        self.assertEqual(resp.status_code, 400)

    def test_missing_transcription_is_404(self):
        from rest_framework.exceptions import NotFound
        vs, _ = _transcription_write_viewset({"transcription": "x"}, pk="nope", db=self._db())
        with self.assertRaises(NotFound):
            vs.partial_update(vs.request, pk="nope")

    def test_still_allows_plain_text_edit(self):
        db = self._db()
        vs, _ = _transcription_write_viewset({"transcription": "new"}, pk="t1", db=db)
        resp = vs.partial_update(vs.request, pk="t1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(db.transcriptions["t1"]["transcription"], "new")


class TranscriptionDestroyTests(SimpleTestCase):

    def test_deletes_segment(self):
        db = _FakeTranscriptionWriteDB(
            transcriptions=[{"_key": "t1", "sample": "AL-001", "segment_no": 1}]
        )
        vs, _ = _transcription_write_viewset(pk="t1", db=db)
        resp = vs.destroy(vs.request, pk="t1")
        self.assertEqual(resp.status_code, 204)
        self.assertNotIn("t1", db.transcriptions)

    def test_missing_segment_is_404(self):
        from rest_framework.exceptions import NotFound
        vs, _ = _transcription_write_viewset(pk="nope")
        with self.assertRaises(NotFound):
            vs.destroy(vs.request, pk="nope")


class TranscriptionWritePermissionTests(SimpleTestCase):
    """get_permissions routes writes (except the public concordance POSTs)
    through CanEditSample, and get_sample_ref resolves the target sample for
    both the pk and the create-body cases."""

    def _vs(self, method, action, data=None, pk=None):
        from data.views import TranscriptionViewSet
        vs = TranscriptionViewSet()
        req = MagicMock(spec=Request)
        req.method = method
        req.data = data or {}
        vs.request = req
        vs.action = action
        vs.kwargs = {"pk": pk} if pk else {}
        return vs

    def test_write_actions_require_can_edit_sample(self):
        from user.permissions import CanEditSample
        for method, action in [("PATCH", "partial_update"),
                               ("POST", "create"),
                               ("DELETE", "destroy")]:
            perms = self._vs(method, action).get_permissions()
            self.assertEqual(len(perms), 1)
            self.assertIsInstance(perms[0], CanEditSample)

    def test_public_concordance_posts_stay_open(self):
        from rest_framework.permissions import AllowAny
        for action in ["search", "export", "frequency", "wordlist"]:
            perms = self._vs("POST", action).get_permissions()
            self.assertIsInstance(perms[0], AllowAny)

    def test_get_sample_ref_from_create_body(self):
        vs = self._vs("POST", "create", data={"sample": "AL-007"})
        self.assertEqual(vs.get_sample_ref(vs.request), "AL-007")

    def test_get_sample_ref_from_existing_doc(self):
        db = _FakeTranscriptionWriteDB(
            transcriptions=[{"_key": "t1", "sample": "AL-001", "segment_no": 1}]
        )
        mock_db = MagicMock()
        mock_db.collection.side_effect = db.collection
        vs = self._vs("PATCH", "partial_update", pk="t1")
        vs.request.arangodb = mock_db
        self.assertEqual(vs.get_sample_ref(vs.request), "AL-001")


# ---------------------------------------------------------------------------
# GET /research-questions/search/ — name OR ancestor-category-name match
# ---------------------------------------------------------------------------

class ResearchQuestionSearchTests(SimpleTestCase):
    NODES = [
        {"_key": "1", "id": 1, "name": "RLB", "parent_id": None},
        {"_key": "600", "id": 600, "name": "Adpositions", "parent_id": 1},
        {"_key": "601", "id": 601, "name": "andre", "parent_id": 600, "is_leaf": True},
        {"_key": "602", "id": 602, "name": "pa", "parent_id": 600, "is_leaf": True},
    ]

    def _run(self, q):
        from data.views import ResearchQuestionViewSet
        queries = []

        def aql_execute(query, bind_vars=None):
            queries.append(query)
            if _is_tree_load(query):
                return iter(self.NODES)
            return iter([n for n in self.NODES if n["id"] in (bind_vars or {}).get("ids", [])])

        mock_db = MagicMock()
        mock_db.aql.execute.side_effect = aql_execute
        factory = RequestFactory()
        req = Request(factory.get("/research-questions/search/", {"q": q}))
        req.user = _mock_user()
        req.arangodb = mock_db
        vs = ResearchQuestionViewSet()
        vs.request = req
        vs.kwargs = {}
        vs.format_kwarg = None
        vs.action = "search"
        resp = vs.search(req)
        return resp, queries

    def test_short_query_returns_empty_without_hitting_db(self):
        resp, queries = self._run("a")
        self.assertEqual(list(resp.data), [])
        self.assertEqual(queries, [])

    def test_matches_question_name(self):
        resp, _ = self._run("ANDR")
        self.assertEqual([r["id"] for r in resp.data], [601])
        self.assertEqual(resp.data[0]["hierarchy"], ["RLB", "Adpositions", "andre"])
        self.assertEqual(resp.data[0]["hierarchy_ids"], [1, 600, 601])

    def test_also_matches_ancestor_category_name(self):
        resp, _ = self._run("Adpositions")
        self.assertEqual([r["id"] for r in resp.data], [601, 602])

    def test_reads_categories_not_the_retired_mirror(self):
        # Regression: ResearchQuestions was folded into Categories (2026-10).
        _, queries = self._run("andre")
        self.assertTrue(all("ResearchQuestions" not in q for q in queries))
        self.assertTrue(any("FOR c IN Categories" in q for q in queries))


class ResearchQuestionLookupTests(SimpleTestCase):
    """/research-questions/ list + retrieve serve the is_leaf subset of
    Categories now that the ResearchQuestions mirror collection is gone."""

    DOCS = {
        "10": {"_key": "10", "id": 10, "name": "Marker", "parent_id": 9, "is_leaf": None},
        "24": {"_key": "24", "id": 24, "name": "-ičn-", "parent_id": 10, "is_leaf": True},
    }

    def _viewset(self, queries):
        from data.views import ResearchQuestionViewSet

        def aql_execute(query, bind_vars=None):
            queries.append(query)
            return iter([d for d in self.DOCS.values() if d["is_leaf"] is True])

        db = MagicMock()
        db.aql.execute.side_effect = aql_execute
        db.collection.return_value.get.side_effect = lambda key: self.DOCS.get(key)
        req = MagicMock()
        req.arangodb = db
        vs = ResearchQuestionViewSet()
        vs.request = req
        return vs

    def test_list_filters_categories_to_research_questions(self):
        queries = []
        docs = self._viewset(queries).get_queryset()
        self.assertEqual([d["id"] for d in docs], [24])
        self.assertTrue(any("FOR c IN Categories FILTER c.is_leaf == true" in q for q in queries))

    def test_retrieve_returns_a_research_question(self):
        self.assertEqual(self._viewset([]).get_object("24")["id"], 24)

    def test_retrieve_rejects_a_branch_category(self):
        from rest_framework.exceptions import NotFound
        with self.assertRaises(NotFound):
            self._viewset([]).get_object("10")


class ResearchQuestionIdHelperTests(SimpleTestCase):
    def test_question_and_category_ids_are_split_by_is_leaf(self):
        from data.views import _valid_category_ids, _valid_question_ids
        db = MagicMock()
        db.aql.execute.side_effect = lambda q, bind_vars=None: iter(bind_vars["ids"][:1])
        self.assertEqual(_valid_question_ids(db, {5}), {5})
        self.assertIn("FOR c IN Categories FILTER c.id IN @ids AND c.is_leaf == true", db.aql.execute.call_args_list[0][0][0])
        self.assertEqual(_valid_category_ids(db, [6]), {6})
        self.assertIn("c.is_leaf != true", db.aql.execute.call_args_list[1][0][0])


class ValidateQuestionsTests(SimpleTestCase):
    """AnswerViewSet.validate_questions - see get_answers_for_questions.

    Regression: a Tables view's bulk answers fetch used to 404 (no answers
    at all) if even one of the many question ids compiled from its spec was
    stale/orphaned (e.g. a Views.content reference to a research question
    since deleted or renumbered) - one bad id blanked an entire otherwise-
    valid table. Non-strict mode now drops unknown ids instead of raising."""

    def _viewset(self, existing_ids):
        from data.views import AnswerViewSet
        vs = AnswerViewSet()
        req = MagicMock()
        db = MagicMock()
        db.aql.execute.side_effect = lambda q, bind_vars=None: iter(
            [i for i in bind_vars["ids"] if i in existing_ids]
        )
        req.arangodb = db
        vs.request = req
        return vs

    def test_strict_raises_on_any_missing_id(self):
        from rest_framework.exceptions import NotFound
        vs = self._viewset(existing_ids={100, 101})
        with self.assertRaises(NotFound):
            vs.validate_questions([100, 999], strict=True)

    def test_strict_is_the_default(self):
        from rest_framework.exceptions import NotFound
        vs = self._viewset(existing_ids={100})
        with self.assertRaises(NotFound):
            vs.validate_questions([100, 999])

    def test_non_strict_drops_missing_ids_instead_of_raising(self):
        vs = self._viewset(existing_ids={100, 101})
        result = vs.validate_questions([100, 999, 101], strict=False)
        self.assertEqual(sorted(result), [100, 101])

    def test_non_strict_all_missing_returns_empty(self):
        vs = self._viewset(existing_ids={100})
        result = vs.validate_questions([998, 999], strict=False)
        self.assertEqual(result, [])


class AnswerSampleFilterTests(SimpleTestCase):
    """POST /answers/ (bulk by question) and GET /answers/?search= take the
    shared sample filters (data.sample_scope) — previously the Search page
    scoped results by country / L2 in the browser after fetching everything."""

    SAMPLES = [
        {"sample_ref": "AL-001", "dialect_group_name": "Balkan", "migrant": "No"},
        {"sample_ref": "DE-010", "dialect_group_name": "Northern", "migrant": "Yes"},
    ]

    def _viewset(self, method="POST", data=None, query=""):
        from django.http import QueryDict
        from data.views import AnswerViewSet
        vs = AnswerViewSet()
        req = MagicMock()
        req.method = method
        req.data = data or {}
        req.GET = QueryDict(query)
        req.arangodb = MagicMock()
        req.arangodb.aql.execute.side_effect = lambda q, bind_vars=None: iter(self.SAMPLES)
        vs.request = req
        vs.get_answers_for_questions = MagicMock(return_value=[])
        vs.get_answers_with_field_filters = MagicMock(return_value=[])
        return vs, req

    def test_bulk_fetch_scopes_samples_by_filter(self):
        vs, req = self._viewset(data={"question_ids": [5], "dialect_groups": ["Balkan"]})
        vs.create(req)
        vs.get_answers_for_questions.assert_called_once_with([5], ["AL-001"], "OR")

    def test_bulk_fetch_without_filters_is_unscoped(self):
        vs, req = self._viewset(data={"question_ids": [5]})
        vs.create(req)
        vs.get_answers_for_questions.assert_called_once_with([5], None, "OR")

    def test_filter_matching_no_sample_returns_nothing_instead_of_everything(self):
        vs, req = self._viewset(data={"question_ids": [5], "dialect_groups": ["Vlax"]})
        resp = vs.create(req)
        self.assertEqual(resp.data, [])
        vs.get_answers_for_questions.assert_not_called()

    def test_explicit_samples_intersect_with_filters(self):
        vs, req = self._viewset(data={"question_ids": [5], "sample_refs": ["AL-001", "DE-010"], "migrant": "exclude"})
        vs.create(req)
        vs.get_answers_for_questions.assert_called_once_with([5], ["AL-001"], "OR")

    def test_criteria_search_scopes_samples_by_query_params(self):
        vs, _ = self._viewset(method="GET", query="search=5,form,x&migrant=exclude")
        vs.get_queryset()
        args = vs.get_answers_with_field_filters.call_args[0]
        self.assertEqual(args[1], ["AL-001"])


class InsertErrorReportingTests(SimpleTestCase):
    """Regression (beta, 2026-12-29): with ArangoDB unable to write to disk,
    creating a phrase said "Phrase number … already exists" for any number,
    because every insert error was reported as a duplicate."""

    def _insert_error(self, code, message):
        from arango.exceptions import DocumentInsertError

        resp = MagicMock(error_code=code, error_message=message, status_code=500, status_text="",
                         url="", method="post", headers={}, body={})
        return DocumentInsertError(resp, MagicMock())

    def _create_master_phrase(self, insert_side_effect):
        from data.views import MasterPhraseViewSet

        collection = MagicMock()
        collection.get.return_value = None  # the number is free
        collection.insert.side_effect = insert_side_effect
        db = MagicMock()
        db.collection.return_value = collection
        req = APIRequestFactory().post("/master-phrases/", {"phrase_ref": "900", "english": "new"}, format="json")
        req.arangodb = db
        user = MagicMock(is_authenticated=True, is_global_admin=True)
        force_authenticate(req, user=user)
        return MasterPhraseViewSet.as_view({"post": "create"})(req)

    def test_storage_failure_is_not_reported_as_a_duplicate(self):
        resp = self._create_master_phrase(self._insert_error(
            1305, "IO error: While fdatasync: Cannot send after transport endpoint shutdown"))
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn("already exists", resp.data["error"])
        self.assertIn("IO error", resp.data["error"])

    def test_a_taken_key_is_still_a_conflict(self):
        resp = self._create_master_phrase(self._insert_error(1210, "unique constraint violated"))
        self.assertEqual(resp.status_code, 409)
        self.assertIn("already exists", resp.data["error"])


class CategoryListQueryTests(SimpleTestCase):
    """GET /categories/?parent_id= lists children in their edited order and
    hides only Romani's meta pages, not whatever has id 2 or 3."""

    def _query(self):
        from data.views import CategoryViewSet

        queries = []
        db = MagicMock()
        db.aql.execute.side_effect = lambda q, bind_vars=None: queries.append(q) or iter([])
        db.collection.return_value.revision.return_value = "r"
        vs = CategoryViewSet()
        vs.request = MagicMock(arangodb=db, query_params={"parent_id": "1"})
        vs.get_queryset()
        return next(q for q in queries if "doc.parent_id == @pid" in q)

    def test_sorts_by_order_then_id(self):
        self.assertIn("SORT doc.order, doc.id", self._query())

    def test_hides_meta_pages_by_path_not_by_id(self):
        # Regression: `id NOT IN [2, 3]` hid Kurdish "morphs" (id 2).
        query = self._query()
        self.assertNotIn("[2, 3]", query)
        self.assertIn("browse/meta/", query)
