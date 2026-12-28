"""Unit tests for app.ai.field_validators (pure, no I/O)."""

from datetime import date

import pytest

from app.ai.field_validators import find_mrz, mrz_check_digit, normalise_date, validate_fields

TODAY = date(2026, 12, 25)


def rules(doc_type, data, text=""):
    return {(i.field, i.rule) for i in validate_fields(doc_type, data, text, TODAY)}


@pytest.mark.parametrize(
    ("raw", "iso"),
    [
        ("2026-03-01", "2026-03-01"),
        ("1st day of April, 2007", "2007-04-01"),
        ("19th day of January, 2001", "2001-01-19"),
        ("Oct . 20, 1979", "1979-10-20"),
        ("26-OCT-2023", "2023-10-26"),
        ("November 09,1992", "1992-11-09"),
        ("27-01-2018 04:32:13 PM", "2018-01-27"),
        ("23/07/1946", "1946-07-23"),
        ("11/07/97", None),  # dd/mm vs mm/dd and two-digit year
        ("05.08.84", None),
        ("March 2018", None),  # partial
        ("2026", None),
        ("38 8!", None),
        ("", None),
    ],
)
def test_normalise_date(raw, iso):
    assert normalise_date(raw) == iso


@pytest.mark.parametrize("value", ["38 8!", "1704/2028", "91/2/0/86", "23 9fi", "03/01/2018\nCashier : USER"])
def test_unparseable_dates_flagged(value):
    assert ("order_date", "date_unparseable") in rules("purchase_order", {"order_date": value})


@pytest.mark.parametrize(
    "value", ["11/07/97", "05.08.84", "4 17 86", "07-99", "5/ 13/94", "August __, 2019", "UPON RECEIPT", "910813"]
)
def test_legitimate_date_layouts_pass(value):
    assert rules("invoice", {"invoice_date": value}) == set()


def test_date_plausibility_per_field():
    assert ("date_of_birth", "date_implausible") in rules("passport", {"date_of_birth": "2030-01-01"})
    assert ("expiry_date", "date_implausible") in rules("passport", {"expiry_date": "1890-01-01"})
    assert rules("passport", {"date_of_birth": "1974-08-12", "expiry_date": "2031-04-15"}) == set()
    # two-digit years: some reading must be plausible
    assert rules("driver_license", {"date_of_birth": "05.08.84"}) == set()


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        ("78H439336112", "id_confusable_char"),
        ("7J29..,..3Z.3k", "id_junk_chars"),
        ("SR--003423", "id_junk_chars"),
        ("pO110", "id_lowercase_mixed"),
        ("12345\n678", "id_junk_chars"),
        ("4O1234S5678", "id_confusable_char"),
    ],
)
def test_misread_identifiers_flagged(value, rule):
    data = {"policy_number": value} if rule != "id_confusable_char" or "H" not in value else {"account_number": value}
    doc = "insurance_form" if "policy_number" in data else "bank_statement"
    assert (next(iter(data)), rule) in rules(doc, data)


@pytest.mark.parametrize(
    "value", ["7729 37 54", "S21-003783", "3MG 036822-00", "ECP-050634", "XXXX-1234", "****5678", "19GL038863", "AM96"]
)
def test_real_identifiers_pass(value):
    assert rules("insurance_form", {"policy_number": value}) == set()


def test_lone_letter_rule_only_for_numeric_fields():
    assert rules("insurance_form", {"policy_number": "86C0001844"}) == set()
    assert ("account_number", "id_confusable_char") in rules("bank_statement", {"account_number": "86C0001844"})


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        ("Douglas oaduocion Mbadi¢ ‘cock", "name_junk"),  # noqa: RUF001 - real OCR output
        ("Suzanne on flidlieshy", "name_case"),
        ("inde AUBRVELLE", "name_case"),
        ("John Smth7", "name_junk"),
        ("Brkxtv Jones", "name_gibberish"),
    ],
)
def test_junk_names_flagged(value, rule):
    assert ("full_name", rule) in rules("driver_license", {"full_name": value})


@pytest.mark.parametrize(
    "value",
    [
        "Inès AUBRVILLE",
        "Ludwig van Beethoven",
        "Mary-Jane O'Neil",
        "Dr. J.R. Ewing",
        "SMITH, JOHN",
        "Abdullah bin Zayed",
    ],
)
def test_real_names_pass(value):
    assert rules("driver_license", {"full_name": value}) == set()


def test_org_names():
    assert ("store_name", "org_junk") in rules("receipt", {"store_name": "MR. D.I.Y ~ SDN¢"})
    assert rules("insurance_form", {"policyholder_name": "PREFERRED BAR & TAVERN 2"}) == set()


# ICAO Doc 9303 Part 4 specimen (Utopia, Anna Maria Eriksson)
TD3 = "P<UTOERIKSSON<<ANNA<MARIA<<<<<<<<<<<<<<<<<<<\nL898902C36UTO7408122F1204159ZE184226B<<<<<10\n"


def test_mrz_check_digits_known_vectors():
    assert mrz_check_digit("L898902C3") == 6
    assert mrz_check_digit("740812") == 2
    assert mrz_check_digit("120415") == 9


def test_find_mrz_td3():
    mrz = find_mrz("PASSPORT\nsome header\n" + TD3.replace("<<<<<<<<<<<<", "<<<<<< <<<<<<"))
    assert mrz is not None
    assert (mrz.document_number, mrz.surname, mrz.birth, mrz.expiry) == ("L898902C3", "ERIKSSON", "740812", "120415")
    assert mrz.number_ok and mrz.birth_ok and mrz.expiry_ok


def test_mrz_cross_check():
    good = {
        "passport_number": "L898902C3",
        "surname": "Eriksson",
        "date_of_birth": "12 Aug 1974",
        "expiry_date": "15.04.2012",
    }
    assert {r for r in rules("passport", good, TD3) if r[1].startswith("mrz")} == set()
    bad = {**good, "passport_number": "L898902G3", "surname": "ERIKSOM", "date_of_birth": "1974-08-13"}
    found = rules("passport", bad, TD3)
    assert {
        ("passport_number", "mrz_mismatch"),
        ("surname", "mrz_mismatch"),
        ("date_of_birth", "mrz_mismatch"),
    } <= found


def test_mrz_misread_zone_reports_check_digit_not_mismatch():
    garbled = TD3.replace("7408122", "7408I22")  # letter in the birth date
    found = rules("passport", {"date_of_birth": "1974-08-13"}, garbled)
    assert ("date_of_birth", "mrz_check_digit") in found
    assert ("date_of_birth", "mrz_mismatch") not in found


def test_td1_id_card():
    td1 = "I<UTOD231458907<<<<<<<<<<<<<<<\n7408122F1204159UTO<<<<<<<<<<<6\nERIKSSON<<ANNA<MARIA<<<<<<<<<<\n"
    mrz = find_mrz(td1)
    assert mrz is not None and mrz.document_number == "D23145890" and mrz.number_ok
    assert ("id_number", "mrz_mismatch") in rules("national_id", {"id_number": "D23145B90"}, td1)


def test_non_string_and_empty_values_ignored():
    assert (
        validate_fields("invoice", {"total_amount": 12.5, "invoice_date": None, "invoice_number": ""}, "", TODAY) == []
    )
