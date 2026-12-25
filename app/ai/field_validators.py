"""Deterministic plausibility checks on extracted field values.

Grounding (``app.ai.confidence``) proves that a value *appears* in the OCR text. It cannot tell
when the OCR text itself is wrong: a model that faithfully copies ``78H439336112`` or ``38 8!``
passes grounding. These checks look at the *shape* of each value instead:

* **Dates** must read as one calendar date (any common layout, two-digit years allowed) that is
  plausible for the field: a birth date is not in the future, an expiry date is within decades
  of today, a transaction date is not centuries away.
* **Identifiers** (account, policy, licence, passport, PO and invoice numbers) must not contain
  stray symbols, runs of punctuation, lowercase letters mixed with digits, or a lone letter in a
  run of digits (``H`` in ``78H439336112``), which are the usual signs of misread characters.
* **Person names** must be letters and the usual name punctuation, with consistent case and no
  vowel-less or over-long tokens.
* **Organisation names** must not contain characters that never occur in names (``¢ ~ ^ • |``).
* **Passports / ID cards**: when an ICAO 9303 machine-readable zone is in the text, its check
  digits are verified and the extracted number, surname and dates are compared with it.

Every rule was calibrated against labelled correct values (``evals/realworld``) so that it fires on
well under 1% of correct values. A rule firing does not mean the value is wrong; it means a human
should look before the extraction is accepted.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any

from rapidfuzz import fuzz


@dataclass(frozen=True)
class FieldIssue:
    field: str
    rule: str
    detail: str


# --------------------------------------------------------------------------- field classes

DOB_FIELDS = frozenset({"date_of_birth", "patient_dob"})
EXPIRY_FIELDS = frozenset({"expiry_date"})
ISSUE_FIELDS = frozenset({"issue_date"})
#: Values that are legitimately written instead of a date in these fields.
NON_DATE_PHRASES = frozenset(
    {
        "present",
        "current",
        "to date",
        "ongoing",
        "now",
        "upon receipt",
        "on receipt",
        "due on receipt",
        "payable on receipt",
        "immediately",
        "immediate",
        "as required",
        "as needed",
        "asap",
        "n/a",
        "na",
        "none",
        "open",
        "perpetual",
        "indefinite",
        "until terminated",
        "tbd",
        "to be determined",
    }
)

IDENTIFIER_FIELDS = frozenset(
    {"invoice_number", "po_number", "policy_number", "license_number", "passport_number", "id_number", "account_number"}
)
PERSON_NAME_FIELDS = frozenset({"full_name", "surname", "given_names", "patient_name", "doctor_name"})
#: Organisation names, plus party fields that are often a company ("PREFERRED BAR & TAVERN").
ORG_NAME_FIELDS = frozenset(
    {"vendor_name", "store_name", "bank_name", "insurer_name", "utility_company", "policyholder_name", "account_holder"}
)
#: Fields that are digits-only in practice, so one interior letter is a misread digit.
NUMERIC_ID_FIELDS = frozenset({"account_number"})

NAME_PARTICLES = frozenset(
    {
        "van",
        "von",
        "de",
        "da",
        "das",
        "dos",
        "del",
        "della",
        "der",
        "den",
        "di",
        "du",
        "la",
        "le",
        "bin",
        "binti",
        "bint",
        "ibn",
        "al",
        "el",
        "ap",
        "y",
        "e",
        "st",
        "ten",
        "ter",
        "zu",
        "af",
        "mc",
        "mac",
        "o",
    }
)
_VOWELS = set("aeiouyàáâãäåāăąèéêëēĕėęěìíîïĩīĭįòóôõöøōŏőùúûüũūŭůűųýÿæœ")
_ORG_JUNK = set("¢~^•§|{}<>=\\_`¬¤°«»¦")


def _is_date_field(name: str) -> bool:
    return name.endswith("_date") or name in DOB_FIELDS


# --------------------------------------------------------------------------- dates

_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_MONTH_RE = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_SEP = r"[-/. ]"
_TIME_RE = re.compile(r"[\sT,]+\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?\s*(?:[ap]\.?m\.?)?\s*(?:z|[+-]\d{2}:?\d{2})?$")


@dataclass(frozen=True)
class _Reading:
    candidates: tuple[date, ...]  # every calendar date the string could mean
    partial: bool  # month+year or year only


def _month(token: str) -> int:
    return _MONTHS[token[:4] if token.startswith("sept") else token[:3]]


def _years(y: str) -> list[int]:
    if len(y) == 4:
        return [int(y)]
    if len(y) == 2:
        return [1900 + int(y), 2000 + int(y)]
    return []


def _mk(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _clean_date_text(value: str) -> str:
    s = unicodedata.normalize("NFKC", value).strip().casefold()
    s = _TIME_RE.sub("", s)
    s = re.sub(r"_+", " ", s)  # unfilled day in a template: "August __, 2019"
    s = re.sub(r"\s*([-/])\s*", r"\1", s)  # "5/ 13/94"
    s = re.sub(r"\b(?:the|of|day|dated?|on)\b", " ", s)
    s = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", s)
    s = re.sub(r"\s*\.\s*", ".", s)  # "oct . 20" -> "oct.20"
    s = re.sub(r"([a-z])\.", r"\1 ", s)  # "oct.20" -> "oct 20"
    s = s.replace(",", " ")
    return re.sub(r"\s+", " ", s).strip(" .")


def _read_date(value: str) -> _Reading | None:
    """All calendar readings of ``value``; ``None`` when it is not a date at all."""
    if "\n" in value or len(value) > 40:
        return None
    s = _clean_date_text(value)
    if not s:
        return None
    out: set[date] = set()

    if m := re.fullmatch(rf"(\d{{4}}){_SEP}(\d{{1,2}}){_SEP}(\d{{1,2}})", s):
        yr, mo, dy = map(int, m.groups())
        out.update(filter(None, [_mk(yr, mo, dy)]))
        return _Reading(tuple(out), False) if out else None
    if m := re.fullmatch(rf"(\d{{1,2}}){_SEP}(\d{{1,2}}){_SEP}(\d{{4}}|\d{{2}})", s):
        a, b, y = m.groups()
        for yy in _years(y):
            out.update(filter(None, [_mk(yy, int(b), int(a)), _mk(yy, int(a), int(b))]))
        if len(y) == 2 and len(a) == 2:  # yy-mm-dd
            for yy in _years(a):
                out.update(filter(None, [_mk(yy, int(b), int(y))]))
        return _Reading(tuple(out), False) if out else None
    if m := re.fullmatch(rf"(\d{{1,2}}) ?{_SEP}? ?{_MONTH_RE}[a-z]* ?{_SEP}? ?(\d{{4}}|\d{{2}})", s):
        d, mon, y = m.groups()
        out.update(filter(None, (_mk(yy, _month(mon), int(d)) for yy in _years(y))))
        return _Reading(tuple(out), False) if out else None
    if m := re.fullmatch(rf"{_MONTH_RE}[a-z]* ?{_SEP}? ?(\d{{1,2}}) ?{_SEP}? ?(\d{{4}}|\d{{2}})", s):
        mon, d, y = m.groups()
        out.update(filter(None, (_mk(yy, _month(mon), int(d)) for yy in _years(y))))
        return _Reading(tuple(out), False) if out else None
    if m := re.fullmatch(rf"(\d{{4}}) ?{_SEP}? ?{_MONTH_RE}[a-z]* ?{_SEP}? ?(\d{{1,2}})", s):
        y, mon, d = m.groups()
        out.update(filter(None, [_mk(int(y), _month(mon), int(d))]))
        return _Reading(tuple(out), False) if out else None
    if m := re.fullmatch(rf"{_MONTH_RE}[a-z]* ?{_SEP}? ?(\d{{4}})", s):
        mon, y = m.groups()
        return _Reading((date(int(y), _month(mon), 1),), True)
    if m := re.fullmatch(r"(\d{4})[-/.](\d{1,2})", s):
        yr, mo = map(int, m.groups())
        return _Reading((date(yr, mo, 1),), True) if 1 <= mo <= 12 else None
    if m := re.fullmatch(r"(\d{1,2})[-/.](\d{4})", s):
        mo, yr = map(int, m.groups())
        return _Reading((date(yr, mo, 1),), True) if 1 <= mo <= 12 else None
    if m := re.fullmatch(r"(\d{1,2})[-/](\d{2})", s):  # mm-yy
        mo, y = int(m.group(1)), m.group(2)
        return _Reading(tuple(date(yy, mo, 1) for yy in _years(y)), True) if 1 <= mo <= 12 else None
    if re.fullmatch(r"\d{6}", s):  # yymmdd (MRZ style) / ddmmyy / mmddyy
        a, b, c = s[:2], s[2:4], s[4:]
        for yy in _years(a):
            out.update(filter(None, [_mk(yy, int(b), int(c))]))
        for yy in _years(c):
            out.update(filter(None, [_mk(yy, int(b), int(a)), _mk(yy, int(a), int(b))]))
        return _Reading(tuple(out), False) if out else None
    if re.fullmatch(r"\d{4}", s):
        return _Reading((date(int(s), 1, 1),), True)
    if re.fullmatch(r"\d{8}", s):  # yyyymmdd / ddmmyyyy / mmddyyyy
        out.update(
            filter(
                None,
                [
                    _mk(int(s[:4]), int(s[4:6]), int(s[6:])),
                    _mk(int(s[4:]), int(s[2:4]), int(s[:2])),
                    _mk(int(s[4:]), int(s[:2]), int(s[2:4])),
                ],
            )
        )
        return _Reading(tuple(out), False) if out else None
    return None


def normalise_date(value: str) -> str | None:
    """ISO ``YYYY-MM-DD`` when ``value`` names exactly one full date, else ``None``."""
    if not isinstance(value, str):
        return None
    reading = _read_date(value)
    if reading is None or reading.partial or len(reading.candidates) != 1:
        return None
    return reading.candidates[0].isoformat()


def _add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 Feb
        return d.replace(year=d.year + years, day=28)


def _date_range(name: str, today: date) -> tuple[date, date]:
    if name in DOB_FIELDS:
        return date(1900, 1, 1), today
    if name in EXPIRY_FIELDS:
        return _add_years(today, -60), _add_years(today, 30)
    if name in ISSUE_FIELDS:
        return date(1900, 1, 1), _add_years(today, 1)
    return date(1900, 1, 1), _add_years(today, 50)


def _check_date(name: str, value: str, today: date) -> FieldIssue | None:
    if _clean_date_text(value) in NON_DATE_PHRASES or value.strip().casefold() in NON_DATE_PHRASES:
        return None
    reading = _read_date(value)
    if reading is None:
        return FieldIssue(name, "date_unparseable", f"{value[:40]!r} is not a recognisable date")
    lo, hi = _date_range(name, today)
    if not any(lo <= c <= hi for c in reading.candidates):
        shown = ", ".join(sorted(c.isoformat() for c in reading.candidates))
        return FieldIssue(name, "date_implausible", f"{value!r} reads as {shown}, outside {lo}..{hi}")
    return None


# --------------------------------------------------------------------------- identifiers

_ID_ALLOWED = re.compile(r"[A-Za-z0-9 \-/.#*]+")
_PUNCT_RUN = re.compile(r"[-/.#]{2,}|[-/.#] [-/.#]")
_MASK = re.compile(r"[xX*•]{2,}")
_CONFUSABLE_LETTERS = set("OILSBZGDQ")


def _check_identifier(name: str, value: str) -> FieldIssue | None:
    v = value.strip()
    if "\n" in v or len(v) > 40:
        return FieldIssue(name, "id_junk_chars", "multi-line or over-long identifier")
    if not _ID_ALLOWED.fullmatch(v):
        bad = "".join(sorted({c for c in v if not _ID_ALLOWED.fullmatch(c)}))
        return FieldIssue(name, "id_junk_chars", f"unexpected characters {bad!r} in {v!r}")
    if _PUNCT_RUN.search(v):
        return FieldIssue(name, "id_junk_chars", f"run of punctuation in {v!r}")
    core = _MASK.sub("", v)  # masked digits ("XXXX1234", "****1234") are deliberate
    alnum = re.sub(r"[^A-Za-z0-9]", "", core)
    digits = sum(c.isdigit() for c in alnum)
    letters = [c for c in alnum if c.isalpha()]
    if digits and any(c.islower() for c in letters):
        return FieldIssue(name, "id_lowercase_mixed", f"lowercase letter among digits in {v!r}")
    if name in NUMERIC_ID_FIELDS and len(alnum) >= 8 and len(letters) == 1:
        i = next(j for j, c in enumerate(alnum) if c.isalpha())
        if 0 < i < len(alnum) - 1 and alnum[i - 1].isdigit() and alnum[i + 1].isdigit():
            return FieldIssue(name, "id_confusable_char", f"lone letter {alnum[i]!r} inside digits in {v!r}")
    if len(alnum) >= 6 and letters and digits / len(alnum) > 0.8:
        interior = [c for j, c in enumerate(alnum) if c.isalpha() and 0 < j < len(alnum) - 1]
        if interior and len(interior) == len(letters) and all(c.upper() in _CONFUSABLE_LETTERS for c in letters):
            return FieldIssue(name, "id_confusable_char", f"digit-like letters {''.join(letters)!r} in {v!r}")
    return None


# --------------------------------------------------------------------------- names

_NAME_ALLOWED = re.compile(r"[^\W\d_]|[ \-'’.,]")  # noqa: RUF001 - typographic apostrophe is valid in names


def _check_person_name(name: str, value: str) -> FieldIssue | None:
    v = unicodedata.normalize("NFC", value.strip())
    if "\n" in v:
        return FieldIssue(name, "name_junk", "multi-line name")
    bad = {c for c in v if not _NAME_ALLOWED.fullmatch(c)}
    if bad:
        return FieldIssue(name, "name_junk", f"unexpected characters {''.join(sorted(bad))!r} in {v!r}")
    tokens = [t for t in re.split(r"[ ,]+", v) if any(c.isalpha() for c in t)]
    capitalised = [t for t in tokens if next(c for c in t if c.isalpha()).isupper()]
    if capitalised:
        for t in tokens:
            first = next(c for c in t if c.isalpha())
            if first.islower() and t.strip(".'’-").casefold() not in NAME_PARTICLES:  # noqa: RUF001
                return FieldIssue(name, "name_case", f"lowercase token {t!r} in {v!r}")
    for t in tokens:
        letters = [c for c in t.casefold() if c.isalpha()]
        initials = re.fullmatch(r"(?:[A-Z]\.){2,5}|[A-Z]{2,4}\.?", t)  # "J.R.", "MRS", "DR."
        if len(letters) > 3 and not any(c in _VOWELS for c in letters) and not initials:
            return FieldIssue(name, "name_gibberish", f"token without vowels {t!r} in {v!r}")
        if len(letters) > 20:
            return FieldIssue(name, "name_gibberish", f"over-long token {t!r} in {v!r}")
    return None


def _check_org_name(name: str, value: str) -> FieldIssue | None:
    v = value.strip()
    if "\n" in v:
        return FieldIssue(name, "org_junk", "multi-line name")
    bad = {c for c in v if c in _ORG_JUNK}
    if bad:
        return FieldIssue(name, "org_junk", f"unexpected characters {''.join(sorted(bad))!r} in {v!r}")
    return None


# --------------------------------------------------------------------------- ICAO 9303 MRZ

_MRZ_VALUES = {**{str(i): i for i in range(10)}, **{chr(65 + i): 10 + i for i in range(26)}, "<": 0}


def mrz_check_digit(field: str) -> int:
    """ICAO 9303 check digit (weights 7, 3, 1)."""
    return sum(_MRZ_VALUES.get(c, 0) * (7, 3, 1)[i % 3] for i, c in enumerate(field)) % 10


@dataclass(frozen=True)
class MRZ:
    document_number: str
    number_ok: bool
    surname: str
    birth: str  # YYMMDD
    birth_ok: bool
    expiry: str
    expiry_ok: bool


def _mrz_lines(text: str) -> list[str]:
    lines = []
    for raw in text.splitlines():
        s = re.sub(r"\s+", "", raw.upper()).replace("«", "<").replace("‹", "<")  # noqa: RUF001 - OCR renders MRZ fillers as guillemets
        if len(s) >= 28 and re.fullmatch(r"[A-Z0-9<]+", s) and s.count("<") >= 2:
            lines.append(s)
    return lines


def _digit_ok(field: str, check: str, numeric: bool = False) -> bool:
    if numeric and not field.isdigit():  # a date field with letters in it was misread
        return False
    return check.isdigit() and mrz_check_digit(field) == int(check)


def find_mrz(text: str) -> MRZ | None:
    """Parse a TD3 (passport, 2x44) or TD1 (ID card, 3x30) machine-readable zone from OCR text."""
    lines = _mrz_lines(text)
    for i in range(len(lines) - 1):
        l1, l2 = lines[i], lines[i + 1]
        if l1.startswith("P") and 40 <= len(l1) <= 46 and 40 <= len(l2) <= 46:
            l1, l2 = l1[:44].ljust(44, "<"), l2[:44].ljust(44, "<")
            surname = l1[5:].split("<<")[0].replace("<", " ").strip()
            return MRZ(
                document_number=l2[0:9].replace("<", ""),
                number_ok=_digit_ok(l2[0:9], l2[9]),
                surname=surname,
                birth=l2[13:19],
                birth_ok=_digit_ok(l2[13:19], l2[19], numeric=True),
                expiry=l2[21:27],
                expiry_ok=_digit_ok(l2[21:27], l2[27], numeric=True),
            )
    for i in range(len(lines) - 2):
        l1, l2, l3 = lines[i], lines[i + 1], lines[i + 2]
        if l1[0] in "IAC" and all(28 <= len(x) <= 32 for x in (l1, l2, l3)):
            l1, l2, l3 = (x[:30].ljust(30, "<") for x in (l1, l2, l3))
            return MRZ(
                document_number=l1[5:14].replace("<", ""),
                number_ok=_digit_ok(l1[5:14], l1[14]),
                surname=l3.split("<<")[0].replace("<", " ").strip(),
                birth=l2[0:6],
                birth_ok=_digit_ok(l2[0:6], l2[6], numeric=True),
                expiry=l2[8:14],
                expiry_ok=_digit_ok(l2[8:14], l2[14], numeric=True),
            )
    return None


_TRANSLIT = {"Ä": "AE", "Ö": "OE", "Ü": "UE", "ß": "SS", "Ø": "OE", "Å": "AA", "Æ": "AE", "Œ": "OE", "Þ": "TH"}


def _mrz_name(value: str) -> str:
    s = "".join(_TRANSLIT.get(c, c) for c in value.upper())
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Z]", "", s)


def _yymmdd(value: str) -> set[str]:
    reading = _read_date(value) if isinstance(value, str) else None
    return {c.strftime("%y%m%d") for c in reading.candidates} if reading and not reading.partial else set()


def _mrz_checks(document_type: str, data: dict[str, Any], mrz: MRZ) -> list[FieldIssue]:
    issues: list[FieldIssue] = []
    number_field = "passport_number" if document_type == "passport" else "id_number"
    pairs = [
        (number_field, mrz.number_ok, "document number"),
        ("date_of_birth", mrz.birth_ok, "birth date"),
        ("expiry_date", mrz.expiry_ok, "expiry date"),
    ]
    for fname, ok, label in pairs:
        if not ok and data.get(fname):
            issues.append(FieldIssue(fname, "mrz_check_digit", f"MRZ {label} fails its check digit (OCR misread)"))
    num = data.get(number_field)
    if isinstance(num, str) and mrz.number_ok and re.sub(r"[^A-Z0-9]", "", num.upper()) != mrz.document_number:
        issues.append(FieldIssue(number_field, "mrz_mismatch", f"{num!r} vs MRZ {mrz.document_number!r}"))
    for fname, ok, mrz_val in (("date_of_birth", mrz.birth_ok, mrz.birth), ("expiry_date", mrz.expiry_ok, mrz.expiry)):
        v = data.get(fname)
        if isinstance(v, str) and ok and (cands := _yymmdd(v)) and mrz_val not in cands:
            issues.append(FieldIssue(fname, "mrz_mismatch", f"{v!r} vs MRZ {mrz_val}"))
    sur = data.get("surname") if document_type == "passport" else None
    zone_readable = mrz.number_ok or mrz.birth_ok or mrz.expiry_ok  # names carry no check digit
    if (
        isinstance(sur, str)
        and zone_readable
        and mrz.surname
        and fuzz.ratio(_mrz_name(sur), _mrz_name(mrz.surname)) < 85
    ):
        issues.append(FieldIssue("surname", "mrz_mismatch", f"{sur!r} vs MRZ {mrz.surname!r}"))
    return issues


# --------------------------------------------------------------------------- entry point


def _scalars(data: dict[str, Any]) -> Iterable[tuple[str, str]]:
    for k, v in data.items():
        if isinstance(v, str) and v.strip():
            yield k, v


def validate_fields(
    document_type: str, data: dict[str, Any], ocr_text: str, today: date | None = None
) -> list[FieldIssue]:
    """Plausibility issues for the top-level scalar fields of one extraction (empty list = none)."""
    today = today or date.today()
    issues: list[FieldIssue] = []
    for name, value in _scalars(data):
        issue: FieldIssue | None = None
        if _is_date_field(name):
            issue = _check_date(name, value, today)
        elif name in IDENTIFIER_FIELDS:
            issue = _check_identifier(name, value)
        elif name in PERSON_NAME_FIELDS:
            issue = _check_person_name(name, value)
        elif name in ORG_NAME_FIELDS:
            issue = _check_org_name(name, value)
        if issue:
            issues.append(issue)
    if document_type in ("passport", "national_id") and ocr_text and (mrz := find_mrz(ocr_text)):
        issues.extend(_mrz_checks(document_type, data, mrz))
    return issues
