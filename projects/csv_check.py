"""
Reading and checking an uploaded dataset CSV, with problems reported so a
person can find and fix them in the spreadsheet: each problem names the row
(as numbered in the spreadsheet, the header being row 1), the column, the
value, and what to do. Problems of the same kind are grouped and capped, so a
systematic mistake gives one readable message rather than thousands.

    problems = Problems()
    table = read_csv(raw, problems)        # raises DatasetError on unreadable files
    check_rows(table, problems, existing)  # adds errors / warnings
    problems.raise_if_errors()
"""

import csv
import difflib
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field

from data.country_codes import normalize_country_code

REQUIRED_COLUMNS = ("sample", "phrase_text", "phrase")
OPTIONAL_COLUMNS = ("phrase_ref", "lat", "lon", "location", "country_code", "tag")
ALL_COLUMNS = REQUIRED_COLUMNS + OPTIONAL_COLUMNS
MAX_ITEMS_PER_KIND = 25

# Characters an ArangoDB document key (and so a sample id) may hold.
_KEY_CHARS = re.compile(r"[A-Za-z0-9_\-:.@()+,=;$!*'%]")
# ISO 3166-1 alpha-2, as the client resolves it to a country name and flag.
_COUNTRY_CODE = re.compile(r"[A-Z]{2}")
# UTF-8 text that was decoded as Windows-1252 at some point ("Ã©" for "é").
_MOJIBAKE = re.compile(r"Ã[\u0080-¿]|â€|Ä[\u0080-¿]")


class DatasetError(ValueError):
    """The upload can't be imported; `errors` holds the grouped problems."""

    def __init__(self, errors, warnings=()):
        super().__init__("; ".join(e["message"] for e in errors))
        self.errors = errors
        self.warnings = list(warnings)


@dataclass
class _Kind:
    message: str
    items: list = field(default_factory=list)
    count: int = 0


class Problems:
    """Errors (block the import) and warnings (shown, import allowed),
    each grouped by kind: {code, message, count, items: [{row, column, value,
    note}], more}."""

    def __init__(self):
        self._errors = {}
        self._warnings = {}

    def _add(self, bucket, code, message, row, column, value, note):
        kind = bucket.setdefault(code, _Kind(message))
        kind.count += 1
        if len(kind.items) < MAX_ITEMS_PER_KIND and (row is not None or value is not None or note):
            kind.items.append({"row": row, "column": column, "value": value, "note": note})

    def error(self, code, message, row=None, column=None, value=None, note=None):
        self._add(self._errors, code, message, row, column, value, note)

    def warn(self, code, message, row=None, column=None, value=None, note=None):
        self._add(self._warnings, code, message, row, column, value, note)

    @staticmethod
    def _groups(bucket):
        return [
            {"code": code, "message": k.message, "count": k.count, "items": k.items,
             "more": max(0, k.count - len(k.items)) if k.items else 0}
            for code, k in bucket.items()
        ]

    @property
    def errors(self):
        return self._groups(self._errors)

    @property
    def warnings(self):
        return self._groups(self._warnings)

    def raise_if_errors(self):
        if self._errors:
            raise DatasetError(self.errors, self.warnings)


def fatal(message):
    """Raise a single file-level error."""
    p = Problems()
    p.error("file", message)
    p.raise_if_errors()


@dataclass
class Table:
    columns: list  # normalised header names, in file order
    rows: list  # dicts of column -> stripped value, plus "_row" (spreadsheet row number)
    delimiter: str = ","


def _normalise(name):
    return re.sub(r"[\s\-]+", "_", (name or "").replace("﻿", "").strip().lower())


def _decode(raw, problems):
    if raw[:4] == b"PK\x03\x04":
        fatal("This is an Excel workbook (.xlsx), not a CSV file. In Excel choose File › Save As (or Export) "
              "› 'CSV UTF-8 (comma delimited)' and upload that file.")
    if raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        fatal("This is an old Excel workbook (.xls), not a CSV file. Save it as 'CSV UTF-8 (comma delimited)' "
              "and upload that file.")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")  # Excel's "Unicode Text" export
    if b"\x00" in raw[:4096]:
        fatal("The file contains binary data and doesn't look like a CSV text file. Save the spreadsheet as "
              "'CSV UTF-8' and upload that file.")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        line = raw[:e.start].count(b"\n") + 1
        problems.warn(
            "encoding",
            "The file is not saved as UTF-8, so it was read as Windows-1252 (Western European). Special "
            "characters (ê, î, ḥ, ş …) may come out wrong: check them in the preview, or better, save the "
            "file again as 'CSV UTF-8' and upload that.",
            row=line, note="first character that isn't UTF-8",
        )
        return raw.decode("cp1252", errors="replace")


def read_csv(raw, problems):
    """Decode and parse an upload into a Table. Unreadable files and header
    problems raise DatasetError; row-level problems go into `problems`."""
    if not raw or not raw.strip():
        fatal("The file is empty.")
    text = _decode(raw, problems)
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel

    reader = csv.reader(io.StringIO(text), dialect=dialect)
    try:
        header = next(reader)
    except (StopIteration, csv.Error) as e:
        fatal(f"The first row (the column names) can't be read: {e}")
    columns = [_normalise(h) for h in header]

    _check_header(header, columns, dialect.delimiter, problems)
    width = len(columns)

    rows = []
    start = reader.line_num + 1  # spreadsheet row number of the next record
    try:
        for values in reader:
            row_no = start
            start = reader.line_num + 1
            if not values or not any(v.strip() for v in values):
                continue  # blank line
            if len(values) != width:
                problems.error(
                    "row_width",
                    f"These rows have a different number of values than the header ({width} columns). Usually a "
                    f"value contains the separator ({_show(dialect.delimiter)}) and isn't in quotes, or a value is "
                    f"missing. Fix the row, or put such values in double quotes.",
                    row=row_no, value=_clip(dialect.delimiter.join(values)),
                    note=f"{len(values)} values",
                )
                continue
            rows.append(dict(zip(columns, (v.strip() for v in values)), _row=row_no))
    except csv.Error as e:
        fatal(f"Row {reader.line_num}: the file can't be parsed further ({e}). Look for a stray double quote "
              f"(\") in that row or just above it.")

    if not rows and not problems.errors:
        fatal("The file has column names but no data rows.")
    return Table(columns=columns, rows=rows, delimiter=dialect.delimiter)


def _check_header(header, columns, delimiter, problems):
    seen = defaultdict(list)
    for i, c in enumerate(columns, start=1):
        seen[c].append(i)
    for name, positions in seen.items():
        if name and len(positions) > 1:
            problems.error("header_duplicate",
                           "A column name appears more than once in the first row. Rename or remove the extra column.",
                           row=1, column=name, note=f"columns {', '.join(map(str, positions))}")
    if "" in seen:
        problems.error("header_empty",
                       "A column in the first row has no name. Give it a name, or delete the column if it is empty.",
                       row=1, note=f"column {', '.join(map(str, seen['']))}")

    missing = [c for c in REQUIRED_COLUMNS if c not in seen]
    for name in missing:
        guess = difflib.get_close_matches(name, [c for c in seen if c not in ALL_COLUMNS], n=1, cutoff=0.6)
        note = f"did you mean '{header[columns.index(guess[0])].strip()}'? Rename it to '{name}'" if guess else None
        problems.error("header_missing",
                       f"A required column is missing. The first row must contain the column names "
                       f"{', '.join(REQUIRED_COLUMNS)} (and optionally {', '.join(OPTIONAL_COLUMNS)}).",
                       row=1, column=name, note=note)
    if missing and len(columns) == 1:
        found = header[0]
        other = next((d for d in (";", "\t", ",", "|") if d in found and d != delimiter), None)
        if other:
            problems.error("header_delimiter",
                           f"Only one column was found. The file seems to use {_show(other)} between values, "
                           f"but it couldn't be detected. Save it again as 'CSV UTF-8 (comma delimited)'.",
                           row=1, value=_clip(found))

    for name in seen:
        if name and name not in ALL_COLUMNS and not any(i["column"] == name for g in problems.errors
                                                          for i in g["items"]):
            problems.warn("header_unknown", "This column isn't used by the import and is ignored.",
                          row=1, column=name)
    problems.raise_if_errors()


def check_rows(table, problems, existing_samples=frozenset(), existing_refs=None):
    """Row-level checks. Adds problems; returns nothing. `existing_refs`
    ({phrase_ref: english}) are the project's phrases, for uploads that add
    to it."""
    has_coords = "lat" in table.columns or "lon" in table.columns
    by_sample = defaultdict(list)

    for r in table.rows:
        n = r["_row"]
        sample = r.get("sample", "")
        if not sample:
            problems.error("sample_empty", "The sample ID is empty. Every row needs the ID of its sample.",
                           row=n, column="sample")
        else:
            bad = sorted({ch for ch in sample if not _KEY_CHARS.match(ch)})
            if bad or len(sample) > 200:
                shown = ", ".join("space" if ch == " " else repr(ch) for ch in bad) or "too long"
                problems.error("sample_chars",
                               "The sample ID contains characters that aren't allowed. Use letters, digits, "
                               "'-' and '_' (e.g. K001 or IRQ-002).",
                               row=n, column="sample", value=sample, note=shown)
            by_sample[sample].append(r)

        if not r.get("phrase_text", ""):
            problems.error("prompt_empty",
                           "The phrase text (phrase_text) is empty. Every row needs the master phrase that was asked, "
                           "e.g. the English sentence.", row=n, column="phrase_text", value=_clip(r.get("phrase", "")),
                           note="the phrase in this row")
        if not r.get("phrase", ""):
            problems.warn("answer_empty", "These rows have no phrase (the phrase column is empty) and are skipped.",
                          row=n, column="phrase", value=r.get("phrase_text", ""))

        for text_col in ("phrase_text", "phrase", "location", "tag"):
            value = r.get(text_col, "")
            if value and _MOJIBAKE.search(value):
                problems.warn("mojibake",
                              "These values look garbled (e.g. 'Ã©' instead of 'é'): the text was saved with the "
                              "wrong encoding at some point. Correct them in the spreadsheet and save as CSV UTF-8.",
                              row=n, column=text_col, value=_clip(value))

        if has_coords:
            _check_coordinates(r, problems)

    _check_samples(by_sample, problems, existing_samples, has_coords)
    if "phrase_ref" in table.columns:
        _check_phrase_refs(table.rows, problems, existing_refs or {})
    _check_duplicates(table.rows, problems)


def _check_coordinates(r, problems):
    n = r["_row"]
    lat, lon = r.get("lat", ""), r.get("lon", "")
    if not lat and not lon:
        return
    if bool(lat) != bool(lon):
        problems.error("coord_half",
                       "Only one of lat and lon is filled in. Give both coordinates, or leave both empty.",
                       row=n, column="lat" if not lat else "lon", value=lat or lon)
        return
    values = {}
    for col, value, limit in (("lat", lat, 90), ("lon", lon, 180)):
        try:
            values[col] = float(value)
        except ValueError:
            if "," in value:
                hint = "use a dot as the decimal separator (37.14, not 37,14)"
            elif value.replace(" ", "").isalpha():
                hint = "text instead of a number: fill in the coordinate, or leave the cell empty"
            else:
                hint = "degrees as a decimal number, e.g. 37.14 (not 37°08')"
            problems.error("coord_number", "The coordinate isn't a decimal number.", row=n, column=col,
                           value=value, note=hint)
            continue
        if not -limit <= values[col] <= limit:
            note = "lat and lon look swapped" if col == "lat" and -180 <= values[col] <= 180 else None
            problems.error("coord_range", "The coordinate is out of range: lat must be between -90 and 90, "
                           "lon between -180 and 180.", row=n, column=col, value=value, note=note)


def _check_samples(by_sample, problems, existing_samples, has_coords):
    for sample, rows in by_sample.items():
        first = rows[0]
        if sample in existing_samples:
            problems.error("sample_exists",
                           "This sample is already in the project. Uploads only add new samples: remove its rows "
                           "from the file (or give the sample a new ID).",
                           row=first["_row"], column="sample", value=sample, note=f"{len(rows)} rows")
        for col in ("lat", "lon", "location", "country_code"):
            reference = first.get(col, "")
            for r in rows[1:]:
                if r.get(col, "") != reference:
                    problems.error(
                        "sample_inconsistent",
                        "A sample has different lat, lon, location or country_code in different rows. All rows "
                        "of a sample must have the same values; correct the row that's wrong.",
                        row=r["_row"], column=col, value=r.get(col, ""),
                        note=f"sample {sample}; row {first['_row']} has '{reference}'",
                    )
                    break
        code = first.get("country_code", "")
        if code and not _COUNTRY_CODE.fullmatch(normalize_country_code(code)):
            problems.error("country_code",
                           "The country code isn't a two-letter ISO code. Use codes like IQ, SY or PS (the flag "
                           "is shown from it), or leave the cell empty.",
                           row=first["_row"], column="country_code", value=code, note=f"sample {sample}")
        if has_coords and not first.get("lat") and not first.get("lon"):
            problems.warn("sample_no_coords", "These samples have no coordinates and won't appear on the map.",
                          row=first["_row"], column="lat", value=sample)


def _check_phrase_refs(rows, problems, existing_ref):
    """The optional phrase_ref column: each prompt's own number (e.g. the
    questionnaire item). The number identifies the prompt, so one number must
    always mean the same prompt, in the file and in the project."""
    prompt_of = {}  # ref -> (prompt, first row)
    refs_of = defaultdict(dict)  # prompt -> {ref: first row}
    in_sample = {}  # (sample, ref) -> (answer, row)
    existing_refs_of = defaultdict(set)  # english -> the project's numbers for it
    for ref, english in existing_ref.items():
        existing_refs_of[english].add(ref)
    reported = set()
    for r in rows:
        n, ref, prompt = r["_row"], r.get("phrase_ref", ""), r.get("phrase_text", "")
        if not ref:
            problems.error("ref_missing",
                           "The phrase number (phrase_ref) is empty. When the file has a phrase_ref column, every "
                           "row needs one; remove the column to have the phrases numbered automatically.",
                           row=n, column="phrase_ref", value=prompt)
            continue
        bad = sorted({ch for ch in ref if not _KEY_CHARS.match(ch)})
        if bad or len(ref) > 50:
            shown = ", ".join("space" if ch == " " else repr(ch) for ch in bad) or "too long"
            problems.error("ref_chars",
                           "The phrase number contains characters that aren't allowed. Use letters, digits, '.', "
                           "'-' and '_' (e.g. 12, 12a or 3.4).",
                           row=n, column="phrase_ref", value=ref, note=shown)
            continue
        if not prompt:
            continue  # reported as prompt_empty
        if ref in prompt_of:
            first_prompt, first_row = prompt_of[ref]
            if prompt != first_prompt and (ref, prompt) not in reported:
                reported.add((ref, prompt))
                problems.error("ref_conflict",
                               "One phrase number is used for different master phrases. A number must always stand "
                               "for the same master phrase; correct the number or the phrase text.",
                               row=n, column="phrase_ref", value=ref,
                               note=f"here '{_clip(prompt, 40)}', row {first_row} has '{_clip(first_prompt, 40)}'")
        else:
            prompt_of[ref] = (prompt, n)
        refs_of[prompt].setdefault(ref, n)

        sample = r.get("sample", "")
        if sample:
            seen = in_sample.get((sample, ref))
            if seen is None:
                in_sample[(sample, ref)] = (r.get("phrase", ""), n)
            elif seen[0] != r.get("phrase", ""):
                problems.error("ref_twice_in_sample",
                               "A sample has two different phrases for the same phrase number. Keep one row, "
                               "or give the second its own number.",
                               row=n, column="phrase_ref", value=ref,
                               note=f"sample {sample}; row {seen[1]} has '{_clip(seen[0], 40)}'")

    for ref, (prompt, n) in prompt_of.items():
        if ref in existing_ref and existing_ref[ref] != prompt:
            problems.error("ref_exists_other",
                           "This phrase number already exists in the project for a different master phrase. Use "
                           "the project's phrase text, or another number.",
                           row=n, column="phrase_ref", value=ref,
                           note=f"here '{_clip(prompt, 40)}', project has '{_clip(existing_ref[ref], 40)}'")
    for prompt, refs in refs_of.items():
        known = existing_refs_of.get(prompt)
        if known:
            for ref, n in refs.items():
                if ref not in known:
                    problems.error("prompt_exists_other_ref",
                                   "This master phrase already exists in the project under another number. Use "
                                   "the project's number for it.",
                                   row=n, column="phrase_ref", value=ref,
                                   note=f"'{_clip(prompt, 40)}' is number {', '.join(sorted(known))} in the project")
        if len(refs) > 1:
            listed = ", ".join(f"{ref} (row {row})" for ref, row in refs.items())
            problems.warn("prompt_multi_ref",
                          "The same phrase text appears under different phrase numbers. That is fine if they are "
                          "different questionnaire items with the same text; if it is a typo, correct the number.",
                          row=next(iter(refs.values())), column="phrase_ref", value=_clip(prompt, 60), note=listed)


def _check_duplicates(rows, problems):
    seen = {}
    for r in rows:
        key = (r.get("sample"), r.get("phrase_text"), r.get("phrase"), r.get("phrase_ref", ""))
        if not all(key[:3]):
            continue
        if key in seen:
            problems.warn("row_duplicate",
                          "These rows repeat an earlier row (same sample, phrase text and phrase) and are imported "
                          "only once. Delete them if they are copies by mistake.",
                          row=r["_row"], value=_clip(r.get("phrase", "")), note=f"same as row {seen[key]}")
            r["_duplicate"] = True
        else:
            seen[key] = r["_row"]


def _show(delimiter):
    return {"\t": "tab", ",": "comma", ";": "semicolon", "|": "'|'"}.get(delimiter, repr(delimiter))


def _clip(value, limit=80):
    value = value or ""
    return value if len(value) <= limit else value[:limit - 1] + "…"
