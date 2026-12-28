# Real-world test set

1,052 documents covering all 14 document types, with ground truth. Built by `build.py`, tested by `run.py`.
Results: [RESULTS.md](RESULTS.md).

| Type | Docs | Real? | Source | Labels come from |
|---|---:|---|---|---|
| invoice | 97 | real | [UCSF Industry Documents Library](https://www.industrydocuments.ucsf.edu/) | archive catalogue |
| receipt | 110 | real | [ICDAR2019 SROIE](https://huggingface.co/datasets/jsdnrs/ICDAR2019-SROIE) (75), [CORD v2](https://huggingface.co/datasets/naver-clova-ix/cord-v2) (35) | dataset annotators |
| purchase_order | 76 | real | UCSF library | archive catalogue |
| contract | 90 | real | [CUAD v1](https://huggingface.co/datasets/theatticusproject/cuad) | lawyers |
| insurance_form | 72 | real | UCSF library | archive catalogue |
| research_paper | 80 | real | [arXiv](https://arxiv.org) (CC BY papers only) | author metadata |
| resume | 80 | real, anonymised by publisher | [opensporks/resumes](https://huggingface.co/datasets/opensporks/resumes) | web page markup |
| generic | 75 | real (press releases) | UCSF library | archive catalogue |
| bank_statement | 70 | 10 real, 60 synthetic | UCSF library, [AgamiAI](https://huggingface.co/datasets/AgamiAI/Indian-Bank-Statements) | catalogue / generator |
| utility_bill | 16 | 5 real, 11 published specimens | utilities' websites, [DocuBench](https://huggingface.co/datasets/DocuPipe/DocuBench), UCSF library | read by hand |
| passport | 72 | mock | [MIDV-2020](https://arxiv.org/abs/2107.00396) | dataset annotators |
| national_id | 70 | mock | MIDV-2020 | dataset annotators |
| driver_license | 70 | synthetic | [driverlicense1k](https://huggingface.co/datasets/felipebandeira/driverlicense1k) | generator |
| medical_report | 74 | synthetic | [lab-report-corpus](https://huggingface.co/datasets/lifefrom/lab-report-corpus) (40), [synthetic medical benchmark](https://huggingface.co/datasets/morzel85/synthetic-medical-document-recognition-benchmark) (34) | generator |

Total: 695 real, 11 specimen, 142 mock, 204 synthetic. Real identity documents and patient records are never used.

## Use

```bash
pip install remotezip pyarrow pandas
python evals/realworld/build.py                          # downloads about 830 MB into data/ (git-ignored)
python evals/realworld/run.py ocr                        # about 45 min on 2 cores, resumable
python evals/realworld/run.py live                       # today's chunk of Gemini calls, see below
python evals/realworld/run.py report
```

## Daily chunks for the free tier

979 documents need a Gemini call (the other 73 have no extracted text, so DocuTask fails before calling Gemini).
They are divided in `chunks/flash.csv` and `chunks/flash-lite.csv`; each chunk fits in one day's free quota.

| Plan | Model | Free quota | Chunks |
|---|---|---|---|
| `flash` (default) | gemini-3.8-flash, DocuTask's default | 20 requests a day | 55 of 18 documents |
| `flash-lite` | gemini-3.5-flash-lite | 500 requests a day | 3 of 330 documents |

```bash
python evals/realworld/run.py live                       # next chunk with 3.8 Flash, about 5 minutes or more
python evals/realworld/run.py live --plan flash-lite     # next chunk with Flash-Lite, about 40 minutes or more
python evals/realworld/run.py live --chunk 7             # one specific chunk
python evals/realworld/run.py status                     # progress
```

Run the same command once a day. Unfinished documents come first the next day, temporary Google errors are repeated
with the spare requests, and a run stops by itself at the quota. Each chunk mixes document types. The quotas are per
Google project and model, so both plans can run on the same day. They reset at midnight Pacific time (13:00 in
Pakistan in winter). Quotas are third-party readings from October 2026; check yours in Google AI Studio.

`live` needs only the OCR recordings in `runs/`, not the documents. The plan sets the model; `GEMINI_MODEL` is ignored.

## Comparing confidence gates

```bash
python evals/realworld/run.py gate-compare --plan flash-lite    # offline: no Gemini calls
```

Scores the same recorded answers with the frozen gate v1 (`gate_v1.py`, the gate at ecb652df) and with the
application's current gate. Per gate and split it prints documents, auto-accepted, false accepts (auto-accepted with
at least one wrong required field), the false-accept rate among auto-accepted, and needless reviews (sent to review
though every labelled required field was right). Chunk 1 was used to design gate changes (`dev`); later chunks are
the `holdout` and are the numbers to trust.

Word confidences: `run.py ocr --words` OCRs again the 697 documents with pages that Tesseract reads (images, scans, and
scans with an embedded text layer) and writes
`runs/ocr-words/` with per-page `[[word, confidence], ...]`; `report` and `gate-compare` prefer those records, and
pass the words to a gate whose `assess()` accepts `ocr_words`. It needs the documents in `data/` (not kept with the
recordings; `build.py --only <types>` downloads them). Run `build.py` only when no live run is in progress, or back
up `manifest/` first: it rewrites the manifest and drops any document whose download fails.

Null labels are not scored (resume names were removed by the publisher but some remain in the text); answers given
where the label is null are listed as `answered_where_label_is_null`. Organisation names also match catalogue
abbreviations ("WALT KLEIN ASSOC" for "Walt Klein & Associates, Inc.").

## Limits of the labels

- Labels are partial: only the fields the source annotates are scored. An archive invoice usually has number, date
  and vendor; about half have the total.
- 36 archive labels whose value DocuTask missed were compared with the page images: 29 were right, 7 were wrong or
  unfair (indexer typos, wrong document). Those 7 were fixed or removed (`LABEL_FIXES`, `REVIEWED_OUT_AFTER`).
  Expect some similar errors among the unaudited misses of the three archive types (invoice, PO, insurance).
- Archive documents are mostly US tobacco-industry paperwork from the 1970s to 2000s: harder than modern PDFs.
- Archive files are public but copyright stays with their authors. They are downloaded, never committed.
- On Google's unpaid tier, submitted text may be read by reviewers and used to improve products. Do not add
  documents with private personal data to this set while using a free key.
