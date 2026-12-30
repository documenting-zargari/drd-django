from unittest.mock import MagicMock, patch

from django.test import TestCase
from rest_framework.test import APIClient

from projects import registry
from projects.models import Project
from user.models import CustomUser, UserProjectRole


class ProjectRegistryTests(TestCase):
    def setUp(self):
        registry.clear()
        self.addCleanup(registry.clear)

    def test_romani_project_is_seeded_on_the_configured_database(self):
        rlb = registry.get_project("rlb")
        self.assertEqual(rlb.name, "Romani Language Database")
        self.assertEqual(rlb.arango_db, "")
        with self.settings(ARANGO_DB_NAME="rms_beta"):
            self.assertEqual(rlb.db_name, "rms_beta")

    def test_a_project_created_after_a_miss_is_found(self):
        self.assertIsNone(registry.get_project("kurdish"))
        Project.objects.create(slug="kurdish", name="Kurdish", arango_db="rld_kurdish")
        self.assertEqual(registry.get_project("kurdish").db_name, "rld_kurdish")


@patch("roma.middleware.arangodb_middleware.arango.get_db", return_value=MagicMock())
class ProjectApiTests(TestCase):
    def setUp(self):
        registry.clear()
        self.addCleanup(registry.clear)
        Project.objects.create(slug="kurdish", name="Kurdish", arango_db="rld_kurdish")  # not public
        Project.objects.create(slug="arabic", name="Arabic", arango_db="rld_arabic", is_public=True)
        self.client = APIClient()

    def slugs(self):
        response = self.client.get("/projects/")
        self.assertEqual(response.status_code, 200)
        return [p["slug"] for p in response.json()]

    def test_anonymous_users_see_public_projects(self, _):
        self.assertEqual(self.slugs(), ["rlb", "arabic"])

    def test_members_also_see_their_projects(self, _):
        user = CustomUser.objects.create_user("ed", password="x")
        UserProjectRole.objects.create(user=user, project="kurdish", role="editor")
        self.client.force_authenticate(user)
        self.assertEqual(self.slugs(), ["rlb", "kurdish", "arabic"])

    def test_global_admins_see_all(self, _):
        admin = CustomUser.objects.create_user("ad", password="x", is_global_admin=True)
        self.client.force_authenticate(admin)
        self.assertEqual(self.slugs(), ["rlb", "kurdish", "arabic"])

    def test_detail_does_not_expose_the_database_name(self, _):
        body = self.client.get("/projects/arabic/").json()
        self.assertEqual(body["name"], "Arabic")
        self.assertNotIn("arango_db", body)


from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402

from projects import dataset_import  # noqa: E402

KURDISH_CSV = (
    "sample,lat,lon,location,tag,phrase_text,phrase\n"
    "K001,37.1,42.6,Zakho,lexicon,animal,heywan\n"
    'K001,37.1,42.6,Zakho,"pos-pron,verb-past-tr",I saw them,min ew dîtin\n'
    'K001,37.1,42.6,Zakho,"pos-pron,verb-past-tr",I saw them,min wan dît\n'
    "K002,,,Duhok,phon-velar,sheep,\n"
    "K002,,,Duhok,phon-lateral,animal,ajal\n"
)


def kurdish_plan(**kw):
    return dataset_import.parse(KURDISH_CSV.encode(), **kw)


class DatasetPlanTests(TestCase):
    def test_builds_samples_masters_phrases_and_categories(self):
        plan = kurdish_plan()
        self.assertEqual(plan["stats"]["samples"], 2)
        self.assertEqual(plan["samples"][0]["coordinates"], {"latitude": 37.1, "longitude": 42.6})
        self.assertNotIn("coordinates", plan["samples"][1])
        self.assertEqual([m["english"] for m in plan["master_phrases"]],
                         ["animal", "I saw them", "I saw them #2", "sheep"])
        # Empty phrase skipped; the same prompt in another sample reuses the master.
        self.assertEqual(plan["stats"]["skipped_empty"], 1)
        self.assertEqual([p["_key"] for p in plan["sample_phrases"]], ["K001_1", "K001_2", "K001_3", "K002_1"])

    def test_tags_group_by_shared_prefix(self):
        outline = {n["name"]: [c["name"] for c in n["children"]]
                   for n in dataset_import.category_outline(kurdish_plan(every_level=False))}
        # Merging: phon has two tags -> a group; pos and verb have one each -> kept whole.
        self.assertEqual(outline, {"phon": ["lateral", "velar"], "lexicon": [], "pos-pron": [], "verb-past-tr": []})
        # By default every separator starts a level.
        outline = {n["name"]: [c["name"] for c in n["children"]] for n in dataset_import.category_outline(kurdish_plan())}
        self.assertEqual(outline, {"phon": ["lateral", "velar"], "lexicon": [], "pos": ["pron"], "verb": ["past"]})
        plan = kurdish_plan()
        leaf_by_tag = {c["aliases"][0]: c["id"] for c in plan["categories"] if c["aliases"]}
        saw = plan["master_phrases"][1]
        self.assertEqual(saw["question_ids"], sorted([leaf_by_tag["pos-pron"], leaf_by_tag["verb-past-tr"]]))
        # A master phrase seen with two different tags gets both.
        animal = plan["master_phrases"][0]
        self.assertEqual(animal["question_ids"], sorted([leaf_by_tag["lexicon"], leaf_by_tag["phon-lateral"]]))

    def test_country_code_is_stored_on_the_sample(self):
        csv_text = ("sample,location,country_code,phrase_text,phrase\n"
                    "PSE001,Tulkarm,ps,water,mayy\nFIN01,Helsinki,FIN,water,vesi\nX1,Nowhere,,water,w\n")
        samples = {s["sample_ref"]: s for s in dataset_import.parse(csv_text.encode())["samples"]}
        # Upper-cased, legacy codes mapped to alpha-2, empty ones left out.
        self.assertEqual(samples["PSE001"]["country_code"], "PS")
        self.assertEqual(samples["FIN01"]["country_code"], "FI")
        self.assertNotIn("country_code", samples["X1"])

    def test_a_bare_prefix_tag_becomes_its_group(self):
        csv_text = "sample,tag,phrase_text,phrase\nA1,AC,x,1\nA1,AC-M,y,2\nA1,AC-T,z,3\n"
        plan = dataset_import.parse(csv_text.encode())
        roots = dataset_import.category_outline(plan)
        self.assertEqual([(n["name"], n["tag"], len(n["children"])) for n in roots], [("AC", "AC", 2)])



DEEP_CSV = (
    "sample,tag,phrase_text,phrase\n"
    "A1,SR-LOC-V-C,on,1\nA1,SR-LOC-V-S,over,2\nA1,SR-LOC-H-A,in front,3\n"
    "A1,SR-TEMP-E,extent,4\nA1,SR-TEMP-D,distance,5\nA1,SR-BEN,for,6\n"
    "A1,VD-1-VI-IM,goes,7\nA1,VD-1-VI-PT,went,8\nA1,VD-AP,passive,9\n"
)


class DeepCategoryTests(TestCase):
    """Tags are split into levels at the separator, to any depth."""

    def outline(self, csv_text, separator="-", every_level=False):
        def walk(n):
            return {n["name"] + ("*" if n["tag"] else ""): [walk(c) for c in n["children"]]} if n["children"] \
                else n["name"] + ("*" if n["tag"] else "")
        return [walk(n) for n in dataset_import.category_outline(
            dataset_import.parse(csv_text.encode(), separator=separator, every_level=every_level))]

    def test_tags_nest_to_any_depth(self):
        # (* = research question.) LOC-H has a single tag, so "H-A" stays whole;
        # VD-1 has only VD-1-VI under it, so the two levels fold into "1-VI".
        self.assertEqual(self.outline(DEEP_CSV), [
            {"SR": ["BEN*", {"LOC": ["H-A*", {"V": ["C*", "S*"]}]}, {"TEMP": ["D*", "E*"]}]},
            {"VD": [{"1-VI": ["IM*", "PT*"]}, "AP*"]},
        ])

    def test_a_tag_that_is_a_group_at_depth_is_a_question(self):
        self.assertEqual(self.outline("sample,tag,phrase_text,phrase\nA,X-Y,a,1\nA,X-Y-1,b,2\nA,X-Y-2,c,3\n"),
                         [{"X-Y*": ["1*", "2*"]}])

    def test_multi_character_separator_and_expanded_names(self):
        csv_text = ('sample,tag,phrase_text,phrase\n'
                    'A,"Semantic Role: Location: Vertical: on (contact),Semantic Role: Location: Proximate",a,1\n'
                    'A,"Semantic Role: Benefactive,Copula",b,2\n')
        self.assertEqual(self.outline(csv_text, separator=": "), [
            "Copula*", {"Semantic Role": ["Benefactive*", {"Location": ["Proximate*", "Vertical: on (contact)*"]}]},
        ])

    def test_every_level_splits_at_every_separator(self):
        # The default: no level is merged, even one that would hold a single category.
        csv_text = ('sample,tag,phrase_text,phrase\n'
                    'A,"MS: intransitive: agent: feminine,MS: intransitive: agent: masculine",a,1\n'
                    'A,"MS: subordination: conditional,MS: plural",b,2\n')
        self.assertEqual(self.outline(csv_text, separator=": ", every_level=True), [
            {"MS": [{"intransitive": [{"agent": ["feminine*", "masculine*"]}]}, "plural*",
                    {"subordination": ["conditional*"]}]},
        ])
        # A tag that is itself a start stays a question with its subcategories.
        self.assertEqual(self.outline("sample,tag,phrase_text,phrase\nA,X-Y,a,1\nA,X-Y-1,b,2\n", every_level=True),
                         [{"X": [{"Y*": ["1*"]}]}])

    def test_no_separator_means_no_grouping(self):
        self.assertEqual(self.outline("sample,tag,phrase_text,phrase\nA,a-b,x,1\nA,a-c,y,2\n", separator=""),
                         ["a-b*", "a-c*"])


class CsvProblemTests(TestCase):
    """A mistake in the file is reported with the spreadsheet row, the column,
    the value and what to do, so it can be found and fixed."""

    HEADER = "sample,lat,lon,location,tag,phrase_text,phrase\n"

    def problems(self, text, header=None, raw=None):
        try:
            plan = dataset_import.parse(raw if raw is not None else ((self.HEADER if header is None else header) + text).encode())
        except dataset_import.DatasetError as e:
            return {g["code"]: g for g in e.errors}, {g["code"]: g for g in e.warnings}
        return {}, {g["code"]: g for g in plan["warnings"]}

    def item(self, group, i=0):
        it = group["items"][i]
        return it["row"], it["column"], it["value"]

    def test_excel_and_empty_files_get_a_clear_instruction(self):
        errors, _ = self.problems("", raw=b"PK\x03\x04rest-of-zip")
        self.assertIn("Save As", errors["file"]["message"])
        errors, _ = self.problems("", raw=b"")
        self.assertIn("empty", errors["file"]["message"])
        errors, _ = self.problems("", raw=self.HEADER.encode())
        self.assertIn("no data rows", errors["file"]["message"])

    def test_missing_column_suggests_the_misspelt_one(self):
        errors, _ = self.problems("K1,x,y\n", header="sampel,phrase_text,phrase\n")
        item = errors["header_missing"]["items"][0]
        self.assertEqual((item["row"], item["column"]), (1, "sample"))
        self.assertIn("sampel", item["note"])

    def test_header_names_are_forgiving_about_case_and_spaces(self):
        errors, warnings = self.problems("K1,x,y,\n", header="Sample,Phrase Text,PHRASE,Notes\n")
        self.assertEqual(errors, {})
        self.assertEqual(self.item(warnings["header_unknown"]), (1, "notes", None))

    def test_duplicate_header_is_an_error(self):
        errors, _ = self.problems("K1,x,y,z\n", header="sample,phrase_text,phrase,phrase\n")
        self.assertEqual(errors["header_duplicate"]["items"][0]["note"], "columns 3, 4")

    def test_row_with_an_unquoted_comma_is_located(self):
        errors, _ = self.problems("K1,37.1,42.6,Zakho,lexicon,sheep,pez\nK2,37,1,42.6,Duhok,lexicon,sheep,pez\n")
        self.assertEqual(errors["row_width"]["items"][0]["row"], 3)
        self.assertEqual(errors["row_width"]["items"][0]["note"], "8 values")

    def test_row_numbers_count_blank_lines_and_multi_line_cells(self):
        text = 'K1,,,Zakho,lexicon,"a\nlong prompt",pez\n\nK2,,,Duhok,lexicon,,ajal\n'
        errors, _ = self.problems(text)
        self.assertEqual(self.item(errors["prompt_empty"]), (5, "phrase_text", "ajal"))

    def test_sample_id_problems(self):
        errors, _ = self.problems(",,,Zakho,lexicon,sheep,pez\nK 2,,,Duhok,lexicon,sheep,pez\n")
        self.assertEqual(self.item(errors["sample_empty"]), (2, "sample", None))
        self.assertEqual(self.item(errors["sample_chars"]), (3, "sample", "K 2"))
        self.assertEqual(errors["sample_chars"]["items"][0]["note"], "space")

    def test_coordinate_problems(self):
        errors, _ = self.problems(
            "K1,37,14,42.6,Zakho,lexicon,sheep,pez\n".replace("37,14", '"37,14"')
            + "K2,137.1,42.6,Duhok,lexicon,sheep,pez\n"
            + "K3,37.2,,Akre,lexicon,sheep,pez\n"
            + "K4,latitude,longitude,Amedi,lexicon,sheep,pez\n"
        )
        self.assertEqual(self.item(errors["coord_number"]), (2, "lat", "37,14"))
        self.assertIn("decimal separator", errors["coord_number"]["items"][0]["note"])
        self.assertIn("text instead of a number", errors["coord_number"]["items"][1]["note"])
        self.assertEqual(self.item(errors["coord_range"]), (3, "lat", "137.1"))
        self.assertEqual(self.item(errors["coord_half"]), (4, "lon", "37.2"))

    def test_a_sample_with_two_different_locations_points_at_both_rows(self):
        errors, _ = self.problems("K1,37.1,42.6,Zakho,lexicon,sheep,pez\nK1,37.1,42.6,Zaxo,lexicon,water,av\n")
        item = errors["sample_inconsistent"]["items"][0]
        self.assertEqual((item["row"], item["column"], item["value"]), (3, "location", "Zaxo"))
        self.assertIn("row 2 has 'Zakho'", item["note"])

    def test_country_code_problems(self):
        header = "sample,location,country_code,phrase_text,phrase\n"
        errors, warnings = self.problems("K1,Zakho,Iraq,sheep,pez\nK2,Duhok,IQ,sheep,pez\nK2,Duhok,SY,water,av\n",
                                         header=header)
        self.assertEqual(self.item(errors["country_code"]), (2, "country_code", "Iraq"))
        self.assertEqual(self.item(errors["sample_inconsistent"]), (4, "country_code", "SY"))
        self.assertNotIn("header_unknown", warnings)

    def test_warnings_come_with_errors_so_everything_is_fixed_in_one_go(self):
        errors, warnings = self.problems("K1,,,Zakho,lexicon,sheep,\n,,,Zakho,lexicon,water,av\n")
        self.assertIn("sample_empty", errors)
        self.assertEqual(self.item(warnings["answer_empty"]), (2, "phrase", "sheep"))

    def test_garbled_text_and_wrong_encoding_are_warned_about(self):
        _, warnings = self.problems("K1,,,Zakho,lexicon,water,Ã©v\n")
        self.assertEqual(self.item(warnings["mojibake"]), (2, "phrase", "Ã©v"))
        _, warnings = self.problems("", raw=(self.HEADER + "K1,,,Zakho,lexicon,water,\xeav\n").encode("cp1252"))
        self.assertIn("encoding", warnings)

    def test_exact_duplicate_rows_are_imported_once(self):
        _, warnings = self.problems("K1,,,Zakho,lexicon,sheep,pez\nK1,,,Zakho,lexicon,sheep,pez\n")
        self.assertEqual(warnings["row_duplicate"]["items"][0]["note"], "same as row 2")
        plan = dataset_import.parse((self.HEADER + "K1,,,Zakho,lexicon,sheep,pez\nK1,,,Zakho,lexicon,sheep,pez\n").encode())
        self.assertEqual(plan["stats"]["sample_phrases"], 1)
        self.assertEqual(plan["stats"]["master_phrases"], 1)

    def test_systematic_mistakes_are_capped_but_counted(self):
        text = "".join(f"K{i},abc,42,X,lexicon,p{i},a\n" for i in range(100))
        errors, _ = self.problems(text)
        group = errors["coord_number"]
        self.assertEqual((group["count"], len(group["items"]), group["more"]), (100, 25, 75))


class PhraseRefTests(TestCase):
    """The optional phrase_ref column: the file numbers its prompts itself."""

    HEADER = "sample,phrase_ref,tag,phrase_text,phrase\n"

    def run_check(self, text, existing=None):
        try:
            plan = dataset_import.parse((self.HEADER + text).encode(), existing=existing)
        except dataset_import.DatasetError as e:
            return None, {g["code"]: g for g in e.errors}, {g["code"]: g for g in e.warnings}
        return plan, {}, {g["code"]: g for g in plan["warnings"]}

    def test_given_numbers_are_used(self):
        plan, errors, _ = self.run_check("K1,12,lexicon,sheep,pez\nK1,7a,lexicon,water,av\nK2,12,lexicon,sheep,mi\n")
        self.assertEqual(errors, {})
        self.assertEqual([(m["phrase_ref"], m["english"]) for m in plan["master_phrases"]],
                         [("12", "sheep"), ("7a", "water")])
        self.assertEqual({p["_key"] for p in plan["sample_phrases"]}, {"K1_12", "K1_7a", "K2_12"})

    def test_two_items_with_the_same_text_keep_their_own_numbers(self):
        plan, errors, warnings = self.run_check("K1,57,pos,I saw them,min ew dîtin\nK1,58,pos,I saw them,min wan dît\n")
        self.assertEqual(errors, {})
        self.assertEqual([(m["phrase_ref"], m["english"]) for m in plan["master_phrases"]],
                         [("57", "I saw them"), ("58", "I saw them")])
        self.assertNotIn("prompt_repeated", warnings)
        self.assertEqual(warnings["prompt_multi_ref"]["items"][0]["note"], "57 (row 2), 58 (row 3)")

    def test_one_number_for_two_prompts_is_an_error(self):
        _, errors, _ = self.run_check("K1,12,lexicon,sheep,pez\nK2,12,lexicon,water,av\n")
        item = errors["ref_conflict"]["items"][0]
        self.assertEqual((item["row"], item["value"]), (3, "12"))
        self.assertIn("row 2 has 'sheep'", item["note"])

    def test_missing_and_invalid_numbers(self):
        _, errors, _ = self.run_check("K1,,lexicon,sheep,pez\nK1,1 2,lexicon,water,av\n")
        self.assertEqual(errors["ref_missing"]["items"][0]["row"], 2)
        self.assertEqual(errors["ref_chars"]["items"][0]["note"], "space")

    def test_two_answers_for_one_number_in_a_sample(self):
        _, errors, _ = self.run_check("K1,12,lexicon,sheep,pez\nK1,12,lexicon,sheep,mi\n")
        self.assertIn("row 2 has 'pez'", errors["ref_twice_in_sample"]["items"][0]["note"])
        # The same answer twice is just a duplicate row.
        _, errors, warnings = self.run_check("K1,12,lexicon,sheep,pez\nK1,12,lexicon,sheep,pez\n")
        self.assertEqual(errors, {})
        self.assertIn("row_duplicate", warnings)

    def existing(self):
        ex = dataset_import.Existing(samples={"K1"})
        for ref, english in (("12", "sheep"), ("57", "I saw them"), ("58", "I saw them")):
            entry = {"phrase_ref": ref, "english": english, "question_ids": []}
            ex.by_ref[ref] = entry
            ex.masters.setdefault(english, entry)
        return ex

    def test_adding_reuses_numbers_and_checks_them_against_the_project(self):
        plan, errors, _ = self.run_check("K2,12,lexicon,sheep,mi\nK2,58,pos,I saw them,min dît\nK2,99,lexicon,bread,nan\n",
                                         existing=self.existing())
        self.assertEqual(errors, {})
        self.assertEqual([m["phrase_ref"] for m in plan["master_phrases"]], ["99"])
        self.assertEqual(plan["stats"]["matched_master_phrases"], 2)
        self.assertEqual({p["_key"] for p in plan["sample_phrases"]}, {"K2_12", "K2_58", "K2_99"})

    def test_adding_with_a_conflicting_number_or_prompt(self):
        _, errors, _ = self.run_check("K2,12,lexicon,water,av\nK2,13,lexicon,sheep,mi\n", existing=self.existing())
        self.assertIn("project has 'sheep'", errors["ref_exists_other"]["items"][0]["note"])
        self.assertIn("is number 12 in the project", errors["prompt_exists_other_ref"]["items"][0]["note"])

    def test_without_the_column_numbering_stays_automatic(self):
        plan = dataset_import.parse(b"sample,phrase_text,phrase\nK1,sheep,pez\nK1,water,av\n")
        self.assertEqual([m["phrase_ref"] for m in plan["master_phrases"]], ["1", "2"])


class DatasetAddTests(TestCase):
    """A later upload adds samples to a project that already has data."""

    def existing(self):
        first = kurdish_plan()
        ex = dataset_import.Existing(samples={"K001", "K002"})
        for m in first["master_phrases"]:
            ex.masters[m["english"]] = {"phrase_ref": m["phrase_ref"], "question_ids": m["question_ids"]}
        for c in first["categories"]:
            for alias in c["aliases"]:
                ex.tags[alias] = c["id"]
            ex.categories[c["id"]] = {"name": c["name"], "parent_id": c["parent_id"],
                                      "is_leaf": c["is_leaf"], "aliases": c["aliases"], "order": c["order"]}
        ex.next_category_id = max(c["id"] for c in first["categories"]) + 1
        ex.next_ref = len(first["master_phrases"]) + 1
        return ex, first

    def test_reuses_prompts_and_tags_and_adds_only_whats_new(self):
        ex, first = self.existing()
        csv_text = ("sample,lat,lon,location,tag,phrase_text,phrase\n"
                    "K003,1,2,Erbil,lexicon,animal,heywan\n"
                    "K003,1,2,Erbil,phon-pharyngeal,bread,nan\n"
                    "K003,1,2,Erbil,lexicon,sheep,pez\n")
        plan = dataset_import.parse(csv_text.encode(), existing=ex)
        self.assertEqual([s["sample_ref"] for s in plan["samples"]], ["K003"])
        # "animal" and "sheep" exist; only "bread" is new and numbered after them.
        self.assertEqual([(m["phrase_ref"], m["english"]) for m in plan["master_phrases"]], [("5", "bread")])
        self.assertEqual(plan["stats"]["matched_master_phrases"], 2)
        # The new tag goes under the existing "phon" group; "lexicon" is reused.
        self.assertEqual([(c["name"], c["parent_id"]) for c in plan["categories"]],
                         [("pharyngeal", next(i for i, c in ex.categories.items() if c["name"] == "phon"))])
        outline = dataset_import.category_outline(plan, ex)
        self.assertEqual(outline[0]["under"], "phon")
        # "sheep" gains the lexicon question it didn't have before.
        self.assertEqual([u["phrase_ref"] for u in plan["master_updates"]], ["4"])
        self.assertEqual({p["_key"] for p in plan["sample_phrases"]}, {"K003_1", "K003_5", "K003_4"})

    def test_deeper_levels_are_added_to_the_existing_tree(self):
        first = dataset_import.parse(DEEP_CSV.encode(), separator="-", every_level=False)
        ex = dataset_import.Existing(samples={"A1"}, next_category_id=max(c["id"] for c in first["categories"]) + 1)
        for c in first["categories"]:
            for alias in c["aliases"]:
                ex.tags[alias] = c["id"]
            ex.categories[c["id"]] = {"name": c["name"], "parent_id": c["parent_id"],
                                      "is_leaf": c["is_leaf"], "aliases": c["aliases"], "order": c["order"]}
        ids = {c["name"]: c["id"] for c in first["categories"]}
        plan = dataset_import.parse(
            b"sample,tag,phrase_text,phrase\nA2,SR-LOC-V-I,under,1\nA2,VD-1-VI-FUT,go,2\nA2,SR-LOC,place,3\n",
            separator="-", existing=ex)
        # New leaves go into the existing groups, at any depth, including a merged
        # one (later uploads split at every separator and still find it).
        self.assertEqual(sorted((c["name"], c["parent_id"]) for c in plan["categories"]),
                         [("FUT", ids["1-VI"]), ("I", ids["V"])])
        outline = {n["name"]: n["under"] for n in dataset_import.category_outline(plan, ex)}
        self.assertEqual(outline, {"I": "SR › LOC › V", "FUT": "VD › 1-VI"})
        # A tag naming an existing group makes that group a question.
        self.assertEqual(plan["category_updates"], [{"id": ids["LOC"], "is_leaf": True, "tag": "SR-LOC"}])

    def test_samples_already_present_are_refused(self):
        ex, _ = self.existing()
        with self.assertRaises(dataset_import.DatasetError) as ctx:
            dataset_import.parse(KURDISH_CSV.encode(), existing=ex)
        [group] = ctx.exception.errors
        self.assertEqual(group["code"], "sample_exists")
        self.assertEqual([(i["row"], i["value"]) for i in group["items"]], [(2, "K001"), (5, "K002")])


@patch("roma.middleware.arangodb_middleware.arango.get_db", return_value=MagicMock())
class ProjectAdminApiTests(TestCase):
    def setUp(self):
        registry.clear()
        self.addCleanup(registry.clear)
        self.kurdish = Project.objects.create(slug="kurdish", name="Kurdish", arango_db="rld_kurdish")
        self.admin = CustomUser.objects.create_user("ad", password="x", is_global_admin=True)
        self.editor = CustomUser.objects.create_user("ed", password="x")
        self.client = APIClient()

    def test_only_global_admins_create_and_delete(self, _):
        self.client.force_authenticate(self.editor)
        self.assertEqual(self.client.post("/projects/", {"slug": "arabic", "name": "Arabic"}).status_code, 403)
        self.assertEqual(self.client.delete("/projects/kurdish/?confirm=kurdish").status_code, 403)
        self.assertTrue(Project.objects.filter(slug="kurdish").exists())

    @patch("projects.views.provision")
    def test_create_provisions_a_database_named_after_the_slug(self, provision, _):
        self.client.force_authenticate(self.admin)
        response = self.client.post("/projects/", {"slug": "arabic", "name": "Arabic", "is_public": False})
        self.assertEqual(response.status_code, 201, response.content)
        project = Project.objects.get(slug="arabic")
        self.assertEqual(project.arango_db, "rld_arabic")
        provision.assert_called_once()
        self.assertEqual(self.client.post("/projects/", {"slug": "arabic", "name": "x"}).status_code, 400)

    @patch("projects.views.provision", side_effect=RuntimeError("forbidden"))
    def test_failed_provisioning_registers_nothing(self, provision, _):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post("/projects/", {"slug": "arabic", "name": "Arabic"}).status_code, 500)
        self.assertFalse(Project.objects.filter(slug="arabic").exists())

    @patch("projects.views.drop_database")
    def test_delete_needs_confirmation_and_never_touches_romani(self, drop, _):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete("/projects/rlb/?confirm=rlb").status_code, 400)
        self.assertEqual(self.client.delete("/projects/kurdish/").status_code, 400)
        drop.assert_not_called()
        UserProjectRole.objects.create(user=self.editor, project="kurdish", role="editor")
        self.assertEqual(self.client.delete("/projects/kurdish/?confirm=kurdish").status_code, 204)
        drop.assert_called_once()
        self.assertFalse(Project.objects.filter(slug="kurdish").exists())
        self.assertFalse(UserProjectRole.objects.filter(project="kurdish").exists())

    def test_slug_cannot_be_changed(self, _):
        self.client.force_authenticate(self.admin)
        response = self.client.patch("/projects/kurdish/", {"slug": "kurmanji"}, format="json")
        self.assertEqual(response.status_code, 400)
        response = self.client.patch("/projects/kurdish/", {"is_public": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Project.objects.get(slug="kurdish").is_public)

    def _upload(self, **data):
        f = SimpleUploadedFile("k.csv", KURDISH_CSV.encode(), content_type="text/csv")
        return self.client.post("/projects/kurdish/import-dataset/", dict(data, file=f), format="multipart")

    @patch("projects.views.dataset_import.apply_plan", return_value="b1")
    @patch("projects.views.dataset_import.load_existing", return_value=dataset_import.Existing())
    @patch("projects.views.arango.get_db")
    def test_dry_run_previews_without_writing(self, get_db, existing, apply, _):
        self.client.force_authenticate(self.admin)
        response = self._upload(dry_run="true")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["mode"], "initial")
        self.assertEqual(response.json()["stats"]["master_phrases"], 4)
        apply.assert_not_called()
        self.assertEqual(self._upload().status_code, 201)
        apply.assert_called_once()

    @patch("projects.views.dataset_import.apply_plan")
    @patch("projects.views.dataset_import.load_existing",
           return_value=dataset_import.Existing(samples={"K001"}, masters={"animal": {"phrase_ref": "1", "question_ids": []}}))
    @patch("projects.views.arango.get_db")
    def test_upload_refuses_samples_the_project_already_has(self, get_db, existing, apply, _):
        self.client.force_authenticate(self.admin)
        response = self._upload(dry_run="true")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["errors"][0]["items"][0]["value"], "K001")
        apply.assert_not_called()

    @patch("projects.views.project_counts",
           return_value={"Categories": 1, "MasterPhrases": 0, "Samples": 0, "SamplePhrases": 0})
    def test_summary_lists_counts_and_members(self, counts, _):
        UserProjectRole.objects.create(user=self.editor, project="kurdish", role="editor")
        self.client.force_authenticate(self.admin)
        body = self.client.get("/projects/kurdish/summary/").json()
        self.assertEqual(body["users"], ["ed"])
        self.assertFalse(body["has_data"])
        self.client.force_authenticate(self.editor)
        self.assertEqual(self.client.get("/projects/kurdish/summary/").status_code, 403)

    def test_import_needs_project_admin_and_is_not_for_romani(self, _):
        self.client.force_authenticate(self.editor)
        UserProjectRole.objects.create(user=self.editor, project="kurdish", role="editor")
        self.assertEqual(self._upload(dry_run="true").status_code, 403)
        self.client.force_authenticate(self.admin)
        f = SimpleUploadedFile("k.csv", KURDISH_CSV.encode(), content_type="text/csv")
        self.assertEqual(self.client.post("/projects/rlb/import-dataset/", {"file": f}).status_code, 400)
