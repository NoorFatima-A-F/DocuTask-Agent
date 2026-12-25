# Real-world test results, 2026-12-25

**Tested:** text extraction and the confidence gate, on 1,052 documents (code at `ecb652df`).
**Not tested yet:** Gemini's own accuracy. `.env` holds a placeholder key, so no model call was made.

## Headline

| | Result |
|---|---:|
| Labelled documents whose required values are all readable in DocuTask's text | 490 of 897 (55%) |
| ...and would be auto-accepted at best, even with a perfect model | 371 of 897 (41%) |
| Documents that fail with `OCR_NO_TEXT` | 73 of 1,052 (7%) |
| Wrong value accepted by the grounding check: one digit changed | 14 of 1,771 (0.8%) |
| Wrong value accepted by the grounding check: value from another document | 23 of 2,593 (0.9%) |
| Crashes or untyped errors | 0 |

The gate does its main job on real documents: bad text leads to human review, not to silently wrong data.
The weak point is reading. No language model can extract a value that is missing from the text it receives.

## By type

"Readable" = labelled values present in the extracted text (tolerant search). "Best-case auto-accept" = documents
whose labelled required fields are all readable and pass DocuTask's own check.

| Type | Docs | Values readable | Best-case auto-accept |
|---|---:|---:|---:|
| resume | 80 | 100% | not labelled |
| contract | 90 | 100% | 74 of 90 |
| research_paper | 80 | 99% | 76 of 80 |
| bank_statement | 70 | 90% | 43 of 70 |
| utility_bill | 16 | 86% | 12 of 16 |
| invoice | 97 | 75% | 27 of 97 |
| generic | 75 | 75% | not labelled |
| driver_license (synthetic) | 70 | 71% | 0 of 70 |
| medical_report (synthetic) | 74 | 65% | 39 of 74 |
| receipt | 110 | 63% | 37 of 110 |
| purchase_order | 76 | 56% | 21 of 76 |
| insurance_form | 72 | 52% | 33 of 72 |
| passport (mock) | 72 | 44% | 9 of 72 |
| national_id (mock) | 70 | 37% | 0 of 70 |

Digital PDFs work well. Scans, phone photos and ID cards do not.

## Problems found

1. **Tesseract cannot read ID scans and photos.** 55 of 71 flat-bed ID scans return no text at all, though a person
   reads them easily. DocuTask never sends the image to Gemini, so nothing can recover the value.
   *Fix: send the page image to Gemini when OCR is empty or low-confidence.* Probably the biggest gain, not yet measured.
2. **Garbled text is scored 1.0.** A PDF page with more than 10 embedded characters skips OCR and gets confidence 1.0
   (`app/ocr/providers/pdf.py`). All 333 archive scans hit this ("NationsBank" arrives as "Nafioet cBank"); 139 of
   257 labelled ones miss a required value while reporting 1.0. The grounding check still sends them to review, but
   the reported number is false. Re-running Tesseract gives an honest score (medians 0.73 to 0.91) but not more values
   (476 vs 470 of 699), so problem 1's fix applies here too. *Fix: detect scanned pages with a text layer and score them.*
3. **Correct names are rejected on ID cards.** If first and last name are on separate lines, `full_name` never passes:
   0 accepted of 81 readable. Every driver license and national ID therefore goes to review.
   *Fix: accept a name when each of its words is grounded.*
4. **Correct dates are rejected in contracts.** "19th day of January, 2001" and "June 1st, 2020" are not recognised:
   15 of 58 readable effective dates. *Fix: extend `_DATE_CANDIDATE_RE`.*
5. **Split amounts are rejected.** "22 .20" and "1 .036 .89": 18 of 33 readable invoice totals.
   *Fix: tolerate spaces in `_NUMBER_RE`.*
6. **Scans are slow.** Six-page scanned statements take about 90 s (max 130 s) on one core. Tesseract runs twice per
   page (`image_to_string` and `image_to_data`). *Fix: build the text from the `image_to_data` result.*
7. **List fields are never checked.** Line items, contract parties, authors and transactions are not grounded, so an
   invented party would not be noticed.

## Next: Gemini accuracy

979 documents need a Gemini call, about 3.4 million input tokens. They are divided into daily free-tier chunks
(see README.md): 55 days with gemini-3.8-flash, or 3 days with gemini-3.5-flash-lite. On a paid key my estimate is
$5-15 for 3.8 Flash (its prices double on 2027-01-01).

## Confidence gate v2 (2026-12-25): catching OCR misreads the model copies faithfully

Day 1 of the live Gemini 3.5 Flash-Lite run showed that grounding alone cannot see OCR misreads:
29 of 111 auto-accepted documents (26%) had a wrong required value that was present, misread,
in the OCR text. Gate v2 adds three evidence sources (all deterministic, no extra LLM calls):

1. **Field plausibility** (`app/ai/field_validators.py`): dates must be one real, plausible date;
   identifiers reject junk characters, lowercase/digit mixes and digit-lookalike letters inside digit
   runs; person and organisation names reject OCR junk; passports/IDs cross-check the ICAO 9303 MRZ
   (`mrz_mismatch` blocks, a failing MRZ check digit alone is advisory).
2. **Read confidence** (`app/ai/span_confidence.py`): each required value is located in Tesseract's
   word stream and scored by its weakest word; below `OCR_SPAN_CONFIDENCE_MIN` (0.80) → review.
3. **Independent second read of scanned PDFs** (`app/ocr/providers/pdf.py`): pages with an embedded
   text layer over a full-page image keep that text for the model, but are re-read by Tesseract at
   200 dpi; required identifiers/amounts the second read does not contain are "unverified" → review.
   The page confidence is Tesseract's, not 1.0.

`run.py gate-compare --plan flash-lite`, day 1 (word caches in `runs/ocr-words/`):

| gate | auto-accepted | false accepts | false-accept rate | needless reviews (required fields) |
|---|---|---|---|---|
| v1 | 111 | 29 | 26.1% | 57 |
| v2 | 71 | 4 | 5.6% | 72 |

Remaining false accepts: two values read confidently but wrong field picked (agami-scanned_type2-00042,
dl1k-0026), one confidently misread receipt total (sroie-X51007579725), one borderline label
(idl-gnjj0062 "AM96" vs "AM96/CRTR"). Most of the 15 extra reviews are archive scans whose embedded
text layer disagrees with an independent read, which is the intended behaviour.

Caveat: rules and the 0.80 threshold were tuned on day 1 only (330 documents). Chunks 2-3 are the
holdout; for them, re-run OCR with words after the live run finishes
(`build.py --only ...` then `run.py ocr --words`, see README) before trusting the read-confidence numbers.
