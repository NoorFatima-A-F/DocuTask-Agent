"""Download the real-world evaluation set described in ``README.md``.

    pip install remotezip pyarrow pandas pypdfium2
    python evals/realworld/build.py                 # everything (about 1000 documents)
    python evals/realworld/build.py --only invoice,receipt

Documents are written to ``evals/realworld/data/<type>/`` (git-ignored: third-party licences) and
described in ``evals/realworld/manifest/<type>.jsonl``: source URL, licence, provenance
(``real``, ``specimen``, ``mock`` or ``synthetic``) and the ground truth. Only fields that the
source labels are present in ``truth``; an explicit ``null`` means "the document does not state
this". Selection uses a fixed seed and caps documents per vendor/template.
"""

# mypy: disable-error-code="import-untyped,import-not-found"
# ruff: noqa: S311  (seeded sampling, not cryptography)
from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import json
import random
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DATA, MANIFEST, CACHE = HERE / "data", HERE / "manifest", HERE / ".cache"
SEED = 20261224
HF = "https://huggingface.co/datasets/"
IDL_API = "https://metadata.idl.ucsf.edu/solr/ltdl3/select"
IDL_FILES = "https://ucsf-idl-dataset.s3.amazonaws.com/"
IDL_LICENCE = "UCSF Industry Documents Library: public archive, research/fair use; copyright stays with authors"

Rec = dict[str, Any]


def get(url: str, tries: int = 4) -> bytes:
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "docutask-evals/1.0"})  # noqa: S310
            with urllib.request.urlopen(req, timeout=90) as r:  # noqa: S310
                return r.read()  # type: ignore[no-any-return]
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))
    raise AssertionError


def cached(url: str, name: str) -> Path:
    CACHE.mkdir(exist_ok=True)
    p = CACHE / name
    if not p.exists():
        p.write_bytes(get(url))
    return p


def rec(doc_id: str, ext: str, source: str, url: str, licence: str, provenance: str, truth: Rec, **kw: Any) -> Rec:
    return {
        "id": doc_id,
        "ext": ext,
        "source": source,
        "url": url,
        "licence": licence,
        "provenance": provenance,
        "truth": truth,
        **kw,
    }


# ------------------------------------------------------------------ UCSF Industry Documents Library


def idl(query: str, rows: int = 100, pages: int = 1) -> list[Rec]:
    out: list[Rec] = []
    for p in range(pages):
        q = urllib.parse.urlencode(
            {
                "q": f"({query}) AND availability:public",
                "rows": rows,
                "start": p * rows,
                "wt": "json",
                "fl": "id,ti,dt,dd,au,rc,pg",
                "sort": "id asc",
            }
        )
        docs = json.loads(get(f"{IDL_API}?{q}"))["response"]["docs"]
        out += [d for d in docs if d["id"] not in REVIEWED_OUT]
        if len(docs) < rows:
            break
    return out


def idl_url(i: str) -> str:
    return f"{IDL_FILES}{i[0]}/{i[1]}/{i[2]}/{i[3]}/{i}/{i}.pdf"


def idl_date(d: Rec) -> str | None:
    """Catalogue date, only when it is a single exact day."""
    try:
        return datetime.strptime(d.get("dd", ""), "%Y %B %d").date().isoformat()
    except ValueError:
        return None


def org(names: list[str] | None) -> str | None:
    """First organisation in an author/recipient list ('HARRELL M # WALT KLEIN ASSOC' -> 'WALT KLEIN ASSOC')."""
    for n in names or []:
        n = n.split("#")[-1]
        if "," in n:  # 'PMUSA, PHILIP MORRIS USA' and 'Dixon, Federal Trade Commission', but not 'Cook, Louise'
            n = n.split(",")[-1].strip()
            if " " not in n:
                continue
        n = re.sub(r"^[A-Z][A-Za-z]+-[A-Z]{1,2} ", "", n).strip()
        if n.startswith("XX") or len(n) < 4:
            continue
        return n
    return None


#: Removed after looking at every page: the scan is not the document its catalogue title names.
REVIEWED_OUT = frozenset(
    [
        "sphb0091",
        "lmyn0058",
        "rgjn0038",
        "sgyy0199",
        "zrpb0065",
        "hzpx0226",
        "kggp0094",
        "fpfv0116",
        "nfpg0129",
        "ssyg0129",
        "hxxl0010",
        "zfhn0134",
        "ggyg0129",
        "yskd0053",
        "szpg0129",
        "jybj0110",
        "yrkc0122",
        "xgkx0130",
        "msmb0066",
        "htyg0129",
        "mnfv0116",
        "jzxx0087",
        "pxpg0129",
        "jsdp0102",
        "mmvf0221",
        "xxpg0129",
        "tmmx0123",
        "tjlj0110",
        "sknb0108",
        "snfv0116",
        "jrdc0108",
        "zjlj0110",
        "rrmb0066",
        "rnlj0110",
        "rhxl0010",
        "rknp0115",
    ]
)

#: Same check on the final sample; removed after sampling so the reviewed selection stays stable.
REVIEWED_OUT_AFTER = frozenset(
    f"idl-{i}"
    for i in [
        "jlyv0086",
        "gqyl0180",
        "glyl0100",
        "zjwm0030",
        "jqdg0041",
        "pljp0115",
        "mxpg0129",
        "zgkx0218",
        "mgbn0231",
        "lthm0061",
        "hfbx0164",
        "ythl0098",
        "kxph0015",
    ]
)

#: Indexer typos found by comparing labels with the page images (36 labels audited, see README.md).
LABEL_FIXES: dict[str, Rec] = {
    "idl-xpbj0062": {"invoice_date": "1996-12-31"},
    "idl-trpb0065": {"invoice_date": "1992-12-31"},
    "idl-ttxv0074": {"po_number": "5068"},
    "idl-ffmj0086": {"vendor_name": "NFO Research"},
}

LETTER = re.compile(r"^\s*(?:dear|subject:|gentlemen|re:)\b", re.I | re.M)


def page_text(ids: list[str]) -> dict[str, str]:
    """The archive's own OCR text, used only to reject wrong document types."""
    out: dict[str, str] = {}
    for i in range(0, len(ids), 40):
        q = urllib.parse.urlencode(
            {"q": "id:(" + " OR ".join(ids[i : i + 40]) + ")", "rows": 40, "wt": "json", "fl": "id,ot"}
        )
        out |= {d["id"]: str(d.get("ot", "")) for d in json.loads(get(f"{IDL_API}?{q}"))["response"]["docs"]}
    return out


def capped(docs: list[Rec], key: Callable[[Rec], Any], cap: int, n: int) -> list[Rec]:
    docs = sorted(docs, key=lambda d: d["id"])
    random.Random(SEED).shuffle(docs)
    seen: Counter[Any] = Counter()
    out = []
    for d in docs:
        if seen[key(d)] < cap:
            seen[key(d)] += 1
            out.append(d)
    return out[:n]


def idl_rec(d: Rec, truth: Rec) -> Rec:
    return rec(
        f"idl-{d['id']}",
        ".pdf",
        "UCSF IDL",
        idl_url(d["id"]),
        IDL_LICENCE,
        "real",
        truth,
        label_origin="archive catalogue (human-indexed)",
        catalogue_title=d.get("ti"),
    )


def invoices() -> list[Rec]:
    with_amount, plain = [], []
    base = 'dt:invoice AND pg:[1 TO 2] AND ti:("invoice number" OR "invoice no")'
    for d in idl(base + " AND ti:amount", pages=3) + idl(base + " AND pg:1 AND au:*", pages=60):
        ti = d.get("ti") or ""
        nums = re.findall(r"INVOICE (?:NUMBER|NO\.?):?\s+(?:NO\.?\s+)?([A-Z0-9][A-Z0-9/-]*\d[A-Z0-9/-]*)", ti, re.I)
        if len(set(nums)) != 1 or "//" in ti or not idl_date(d):
            continue
        truth: Rec = {"invoice_number": nums[0], "invoice_date": idl_date(d)}
        if v := org(d.get("au")):
            truth["vendor_name"] = v
        amt = re.findall(r"AMOUNT:?\s+\$\s?([\d,]+\.\d\d)\b", ti, re.I)
        d["truth"], d["vendor"] = truth, v
        if len(amt) == 1:
            truth["total_amount"] = float(amt[0].replace(",", ""))
            with_amount.append(d)
        elif v:
            plain.append(d)
    a = capped(with_amount, lambda d: d["vendor"], 8, 70)
    ids = {d["id"] for d in a}
    b = capped([d for d in plain if d["id"] not in ids], lambda d: d["vendor"], 3, 115 - len(a))
    return [idl_rec(d, d["truth"]) for d in a + b]


def purchase_orders() -> list[Rec]:
    out = []
    for d in idl(
        'pg:[1 TO 3] AND (dt:"purchase order" OR ti:"purchase order no" OR ti:"purchase order number")', pages=30
    ):
        ti = d.get("ti") or ""
        m = re.findall(r"ORDER\.?\s*(?:NO\.?|NUMBER|#):?\s*:?\s*((?:[A-Z]{1,3}[ -]?)?\d[\w-]*)", ti, re.I)
        if len(set(m)) != 1 or re.search(r"change notice|requisition no|letter|re:|memo|invoice", ti, re.I):
            continue
        truth: Rec = {"po_number": m[0]}
        if idl_date(d):
            truth["order_date"] = idl_date(d)
        buyer = " ".join(d.get("au") or [])
        if re.search(r"B&W|ATCo", buyer) and (v := org(d.get("rc"))) and not re.search(r"B&W|B>W|ATC", v):
            truth["vendor_name"] = v
        d["truth"] = truth
        out.append(d)
    text = page_text([d["id"] for d in out])
    out = [
        d
        for d in out
        if re.search(r"purchase\s+order", text[d["id"]], re.I)
        and not LETTER.search(text[d["id"]])
        and not re.search(r"\binvoice\s*(?:#|no|number|:|\*)|remittance address|amount due", text[d["id"]], re.I)
    ]
    return [idl_rec(d, d["truth"]) for d in capped(out, lambda d: str(d.get("rc")) + str(d.get("au")), 5, 85)]


def insurance() -> list[Rec]:
    out = []
    q = (
        'pg:[1 TO 4] AND ti:"policy number" AND (ti:"certificate of insurance" OR ti:declarations '
        'OR ti:"policy period" OR ti:endorsement OR ti:certificate)'
    )
    for d in idl(q, pages=10):
        ti = d.get("ti") or ""
        nums = re.findall(
            r"POLICY (?:NUMBER|NO\.?):?\s+((?:[A-Z]{1,4}[ -])?[A-Z]{0,4}\d[\w-]*(?: \d[\w-]*)*)", ti, re.I
        )
        if len(set(nums)) != 1 or re.search(r"claimant|d/l|report|letter|re:", ti, re.I):
            continue
        if len(re.sub(r"\W", "", nums[0])) < 5 or nums[0].endswith("-") or len(re.findall(r"\w{8,}", nums[0])) > 1:
            continue  # truncated in the catalogue, or several policies on one certificate
        truth: Rec = {"policy_number": nums[0]}
        if p := re.search(r"(?:PERIOD|EFFECTIVE)\D{0,14}(\d{6}|\d{8})\s*(?:TO|-|EXP\w*)\s*(\d{8}|\d{6})", ti, re.I):
            for k, v in zip(("start_date", "end_date"), p.groups(), strict=True):
                try:
                    fmt = "%Y%m%d" if len(v) == 8 else "%y%m%d"
                    truth[k] = datetime.strptime(v, fmt).date().isoformat()
                except ValueError:
                    pass
        d["truth"] = truth
        out.append(d)
    # One document per policy number: the archive holds many photocopies of the same certificate.
    text = page_text([d["id"] for d in out])
    uniq = {d["truth"]["policy_number"]: d for d in out if not LETTER.search(text[d["id"]])}
    return [idl_rec(d, d["truth"]) for d in capped(list(uniq.values()), lambda d: str(d.get("au")), 8, 75)]


def generic() -> list[Rec]:
    """Press releases: public by nature, so no private correspondence is sent to a model."""
    docs = [
        d
        for d in idl('dt:"press release" AND pg:[1 TO 4] AND au:* AND ti:*', pages=20)
        if org(d.get("au")) and len(d["ti"]) > 25
    ]
    return [
        idl_rec(d, {"mentions": [org(d["au"])], "topic": d["ti"]}) for d in capped(docs, lambda d: org(d["au"]), 3, 75)
    ]


def bank_statements() -> list[Rec]:
    real, seen = [], set()
    for d in idl('ti:"bank statement period" AND pg:[1 TO 6]'):
        m = re.search(r"PERIOD (\d+/\d+/\d+) TO (\d+/\d+/\d+)", d["ti"])
        if m and m.groups() not in seen:
            seen.add(m.groups())
            real.append(idl_rec(d, {"bank_name": "NationsBank", "statement_period": " - ".join(m.groups())}))
    out = real
    repo = "AgamiAI/Indian-Bank-Statements"
    kinds = ["Digital_Type1", "Digital_Type2", "Scanned_Type1", "Scanned_Type2"]
    rng = random.Random(SEED)
    for k in kinds:
        for i in sorted(rng.sample(range(1, 101), 15)):
            stem = f"{HF}{repo}/resolve/main/train/India_Bank_Statement_{k}/{i:05d}"
            t = json.loads(get(stem + ".json"))
            truth = {
                f: t[f] for f in ("bank_name", "account_number", "account_holder", "opening_balance", "closing_balance")
            }
            truth["statement_period"] = f"{t['start_date']} - {t['end_date']}"
            out.append(
                rec(
                    f"agami-{k.lower()}-{i:05d}",
                    ".pdf",
                    repo,
                    stem + ".pdf",
                    "Apache-2.0",
                    "synthetic",
                    truth,
                    label_origin="generator",
                )
            )
    return out


# ------------------------------------------------------------------ labelled public datasets


def _parquet(repo: str, path: str) -> Any:
    import pandas as pd

    name = (repo + "_" + path).replace("/", "_")
    return pd.read_parquet(cached(f"{HF}{repo}/resolve/main/{path}", name))


def _num(v: Any) -> float | None:
    s = re.sub(r"[^\d.,-]", "", str(v))
    return float(s.replace(",", "")) if re.search(r"\d", s) else None


def idr(v: Any) -> float | None:
    """Rupiah amounts: both '.' and ',' are thousands separators and no decimals are in use."""
    return float(re.sub(r"\D", "", v)) if isinstance(v, str) and re.search(r"\d", v) else None


def file_key(name: str) -> str:
    return re.sub(r"\W+", "", name.rsplit("/", 1)[-1].lower().removesuffix(".pdf"))


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def receipts() -> list[Rec]:
    from dateutil import parser

    out = []
    df = _parquet("jsdnrs/ICDAR2019-SROIE", "data/test-00000-of-00001.parquet")
    idx = sorted(random.Random(SEED).sample(range(len(df)), 75))
    for _, r in df.iloc[idx].iterrows():
        e = r["entities"]
        truth: Rec = {"store_name": e["company"], "total_amount": _num(e["total"])}
        with contextlib.suppress(ValueError, OverflowError):
            truth["transaction_date"] = parser.parse(e["date"], dayfirst=True).date().isoformat()
        out.append(
            rec(
                f"sroie-{r['key']}",
                ".jpg",
                "ICDAR2019 SROIE",
                f"{HF}jsdnrs/ICDAR2019-SROIE",
                "CC-BY-4.0",
                "real",
                truth,
                content=r["image"]["bytes"],
                label_origin="dataset annotators",
            )
        )
    df = _parquet("naver-clova-ix/cord-v2", "data/test-00000-of-00001-9c204eb3f4e11791.parquet")
    for i, r in df.iterrows():
        g = json.loads(r["ground_truth"])["gt_parse"]
        total, sub = g.get("total"), g.get("sub_total")
        if not isinstance(total, dict) or not isinstance(total.get("total_price"), str):
            continue
        truth = {"total_amount": idr(total["total_price"])}
        if isinstance(sub, dict):
            for src, dst in (("subtotal_price", "subtotal"), ("tax_price", "tax")):
                if (v := idr(sub.get(src))) is not None:
                    truth[dst] = v
        out.append(
            rec(
                f"cord-{i:04d}",
                ".png",
                "CORD v2",
                f"{HF}naver-clova-ix/cord-v2",
                "CC-BY-4.0",
                "real",
                truth,
                content=r["image"]["bytes"],
                label_origin="dataset annotators",
            )
        )
    return out[:75] + out[75:][:35]


def contracts() -> list[Rec]:
    import pandas as pd

    repo = "theatticusproject/cuad"
    df = pd.read_csv(cached(f"{HF}{repo}/resolve/main/CUAD_v1/master_clauses.csv", "cuad.csv"))
    files = [s["rfilename"] for s in json.loads(get("https://huggingface.co/api/datasets/" + repo))["siblings"]]
    by_name = {file_key(f): f for f in files if f.lower().endswith(".pdf")}
    rows = [r for _, r in df.iterrows() if file_key(r["Filename"]) in by_name]
    out = []
    for r in random.Random(SEED).sample(rows, 90):
        f = by_name[file_key(r["Filename"])]
        truth: Rec = {}
        if names := ast.literal_eval(r["Document Name"]):
            truth["contract_title"] = names[0]
        if isinstance(r["Parties-Answer"], str):
            parties = [re.sub(r"\(.*", "", p).strip(' ,"') for p in r["Parties-Answer"].split(";")]
            truth["parties_involved"] = [p for p in parties if len(p) > 2]
        for col, k in (("Effective Date-Answer", "effective_date"), ("Expiration Date-Answer", "expiration_date")):
            with contextlib.suppress(ValueError):
                truth[k] = datetime.strptime(str(r[col]), "%m/%d/%y").date().isoformat()
        if isinstance(r["Governing Law-Answer"], str):
            truth["governing_law"] = r["Governing Law-Answer"]
        digest = hashlib.sha256(f.encode()).hexdigest()[:10]
        out.append(
            rec(
                f"cuad-{digest}",
                ".pdf",
                "CUAD v1",
                f"{HF}{repo}/resolve/main/{urllib.parse.quote(f)}",
                "CC-BY-4.0",
                "real",
                truth,
                label_origin="lawyer-reviewed annotations",
                original_name=f,
            )
        )
    return out


def resumes() -> list[Rec]:
    """livecareer.com resumes, anonymised by the publisher (names and employers removed)."""
    import pandas as pd

    repo = "opensporks/resumes"
    df = pd.read_csv(cached(f"{HF}{repo}/resolve/main/Resume/Resume.csv", "resumes.csv"))

    def spans(html: str, cls: str) -> list[str]:
        found = re.findall(rf'<span class="{cls}"[^>]*>(.*?)</span>', html, re.S)
        return [t for f in found if (t := re.sub(r"\s+", " ", unescape(re.sub("<.*?>", "", f))).strip(" ,:"))]

    out: list[Rec] = []
    cats = sorted(df["Category"].unique())
    for i in range(80):
        sub = df[df["Category"] == cats[i % len(cats)]]
        r = sub.iloc[random.Random(SEED + i).randrange(len(sub))]
        if f"livecareer-{r['ID']}" in {o["id"] for o in out}:
            continue
        titles, degrees = spans(r["Resume_html"], "jobtitle"), spans(r["Resume_html"], "degree")
        if not titles:
            continue
        url = f"{HF}{repo}/resolve/main/data/data/{r['Category']}/{r['ID']}.pdf"
        out.append(
            rec(
                f"livecareer-{r['ID']}",
                ".pdf",
                repo,
                url,
                "CC0-1.0",
                "real",
                {"full_name": None, "job_titles": titles, "degrees": degrees},
                label_origin="source web page markup",
                note="anonymised by publisher",
            )
        )
    return out


def papers() -> list[Rec]:
    ns = {"o": "http://www.openarchives.org/OAI/2.0/", "a": "http://arxiv.org/OAI/arXiv/"}
    found = []
    for day in ("2026-09-02", "2026-09-09", "2026-09-16"):
        q = f"verb=ListRecords&metadataPrefix=arXiv&from={day}&until={day}"
        root = ET.fromstring(cached(f"https://oaipmh.arxiv.org/oai?{q}", f"oai-{day}.xml").read_bytes())  # noqa: S314
        for m in root.iterfind(".//a:arXiv", ns):
            t = {c.tag.split("}")[1]: (c.text or "").strip() for c in m}
            if "creativecommons.org/licenses/by/4.0" not in t.get("license", "") or not t["id"].startswith("26"):
                continue
            authors = [
                " ".join(filter(None, (a.findtext("a:forenames", "", ns), a.findtext("a:keyname", "", ns))))
                for a in m.iterfind(".//a:author", ns)
            ]
            found.append(
                {
                    "id": t["id"],
                    "cat": t["categories"].split()[0].split(".")[0],
                    "truth": {"title": squash(t["title"]), "authors": authors, "abstract": squash(t["abstract"])},
                }
            )
    return [
        rec(
            f"arxiv-{d['id']}",
            ".pdf",
            "arXiv",
            f"https://arxiv.org/pdf/{d['id']}",
            "CC-BY-4.0",
            "real",
            d["truth"],
            label_origin="author-submitted metadata",
        )
        for d in capped(found, lambda d: d["cat"], 25, 80)
    ]


# ------------------------------------------------------------------ identity documents (never real people)


def _midv(codes: list[str], per: int, fields: dict[str, list[str]]) -> Iterator[Rec]:
    from dateutil import parser
    from remotezip import RemoteZip

    repo = "AmAFakePerson123/TrialforGeneratedIDs"
    with RemoteZip(f"{HF}{repo}/resolve/main/dataset.zip") as z:
        for code in codes:
            meta = json.loads(z.read(f"dataset/templates/annotations/{code}.json"))["_via_img_metadata"]
            vals = {
                m["filename"]: {
                    r["region_attributes"].get("field_name"): r["region_attributes"].get("value") for r in m["regions"]
                }
                for m in meta.values()
            }
            for j, fn in enumerate(sorted(random.Random(SEED).sample(sorted(vals), per))):
                v = vals[fn]
                truth: Rec = {}
                for dst, srcs in fields.items():
                    parts = [str(v[s]).strip() for s in srcs if v.get(s)]
                    if not parts:
                        continue
                    val = " ".join(parts)
                    if dst.endswith("_date") or dst == "date_of_birth":
                        try:
                            val = (
                                parser.parse(
                                    re.sub(r"[ .]+", ".", val.strip(" .")).replace(".", " ")
                                    if re.search("[A-Za-z]", val)
                                    else re.sub(r"\D+", ".", val.strip(" .")),
                                    dayfirst=True,
                                )
                                .date()
                                .isoformat()
                            )
                        except (ValueError, OverflowError):
                            continue
                    truth[dst] = val
                # Alternate the clean template crop with the flat-bed A4 scan of the printed mock.
                kind = "templates" if j % 2 else "scan_upright"
                yield rec(
                    f"midv2020-{code}-{Path(fn).stem}-{kind.split('_')[0]}",
                    ".jpg",
                    "MIDV-2020",
                    "https://arxiv.org/abs/2107.00396",
                    "CC-BY-SA (via Wikimedia Commons templates)",
                    "mock",
                    truth,
                    content=z.read(f"dataset/{kind}/images/{code}/{fn}"),
                    label_origin="dataset annotators",
                    mirror=HF + repo,
                    variant=kind,
                )


def passports() -> list[Rec]:
    f = {
        "passport_number": ["number"],
        "date_of_birth": ["birth_date"],
        "issue_date": ["issue_date"],
        "expiry_date": ["expiry_date"],
    }
    out = list(
        _midv(["aze_passport", "grc_passport"], 18, f | {"surname": ["surname_eng"], "given_names": ["name_eng"]})
    )
    return out + list(
        _midv(["lva_passport", "srb_passport"], 18, f | {"surname": ["surname"], "given_names": ["name"]})
    )


def national_ids() -> list[Rec]:
    f = {"date_of_birth": ["birth_date"], "expiry_date": ["expiry_date"]}
    out = list(
        _midv(["alb_id", "est_id", "svk_id"], 14, f | {"id_number": ["id_number"], "full_name": ["name", "surname"]})
    )
    out += _midv(["fin_id"], 14, f | {"id_number": ["number"], "full_name": ["name", "surname"]})
    return out + list(
        _midv(["esp_id"], 14, f | {"id_number": ["number"], "full_name": ["name", "surname", "surname_second"]})
    )


def driver_licenses() -> list[Rec]:
    import pandas as pd

    repo = "felipebandeira/driverlicense1k"
    df = pd.concat(
        [
            _parquet(repo, "data/test-00000-of-00001-7975602550912364.parquet"),
            _parquet(repo, "data/validation-00000-of-00001-196c3225eaeb6a2d.parquet"),
        ]
    )
    out = []
    for i in range(min(70, len(df))):
        g = json.loads(df.iloc[i]["ground_truth"])["gt_parse"]
        truth: Rec = {
            "license_number": g["License Number"],
            "full_name": f"{g['First Name']} {g['Last Name']}",
            "address": g["Address"],
        }
        dates = (("Date of Birth", "date_of_birth"), ("Date of Issue", "issue_date"), ("Date of Expiry", "expiry_date"))
        for src, dst in dates:
            truth[dst] = datetime.strptime(g[src], "%d.%m.%y").date().isoformat()
        out.append(
            rec(
                f"dl1k-{i:04d}",
                ".jpg",
                repo,
                HF + repo,
                "MIT",
                "synthetic",
                truth,
                label_origin="generator",
                content=df.iloc[i]["image"]["bytes"],
                two_digit_years=True,
            )
        )
    return out


# ------------------------------------------------------------------ medical (never real patients)


def _lab_truth(text: str) -> Rec:
    """Header fields from the digital twin of the scanned page (English, German, French, Spanish, Italian, ...)."""
    head = text[:1500]
    truth: Rec = {}
    if m := re.search(r"^Pa[tcz]\w+(?:\(e\))?:\s*(.+?)(?:\s{2,}|\s+\S+(?:\s\S+)?:|$)", head, re.M):
        name = m[1].strip()
        if name.endswith(","):  # 'Haffmann, Ilka Auftragsnr.: ...'
            name = " ".join(head[m.start(1) :].split()[:2])
        truth["patient_name"] = name
    us = "DOB:" in head
    dates = re.findall(r"\b(\d{2})[/.-](\d{2})[/.-](\d{4})\b", head)
    for k, (a, b, y) in zip(("patient_dob", "visit_date"), dates[:2], strict=False):
        truth[k] = f"{y}-{a}-{b}" if us else f"{y}-{b}-{a}"
    return truth


def medical_reports() -> list[Rec]:
    import pypdfium2

    out = []
    repo = "lifefrom/lab-report-corpus"
    files = [s["rfilename"] for s in json.loads(get("https://huggingface.co/api/datasets/" + repo))["siblings"]]
    photos = {m[1] for f in files if (m := re.match(r"data/test/(lrc-1-\d+)_p1_photo", f))}
    multi_page = {m[1] for f in files if (m := re.search(r"(lrc-1-\d+)_p2_", f))}
    ids = sorted(photos - multi_page)
    for j, i in enumerate(sorted(random.Random(SEED).sample(ids, 40))):
        text = (
            pypdfium2.PdfDocument(get(f"{HF}{repo}/resolve/main/pdf/test/{i}.pdf"))[0].get_textpage().get_text_range()
        )
        kind = ("scan_clean", "scan_noisy", "photo")[j % 3]
        name = next((f for f in files if f.startswith(f"data/test/{i}_p1_{kind}")), f"data/test/{i}_p1_photo.jpg")
        out.append(
            rec(
                f"labreport-{i}-{kind}",
                Path(name).suffix,
                repo,
                f"{HF}{repo}/resolve/main/{name}",
                "CC-BY-4.0",
                "synthetic",
                _lab_truth(text),
                label_origin="embedded text of the source PDF",
                variant=kind,
            )
        )
    repo = "morzel85/synthetic-medical-document-recognition-benchmark"
    files = [s["rfilename"] for s in json.loads(get("https://huggingface.co/api/datasets/" + repo))["siblings"]]
    pdfs = sorted(f for f in files if f.lower().endswith(".pdf"))
    people = {}
    for f in files:
        if f.startswith("data/fhir/patients/"):
            key = f.rsplit("_", 1)[1][:8]
            blob = json.loads(get(f"{HF}{repo}/resolve/main/{urllib.parse.quote(f)}"))
            p = (
                blob
                if blob.get("resourceType") == "Patient"
                else next(e["resource"] for e in blob["entry"] if e["resource"]["resourceType"] == "Patient")
            )
            n = p["name"][0]
            people[key] = {"patient_name": f"{n['given'][0]} {n['family']}", "patient_dob": p["birthDate"]}
    for f in random.Random(SEED).sample(pdfs, min(35, len(pdfs))):
        key = next(k for k in people if k in f)
        out.append(
            rec(
                "synmed-" + re.sub(r"\W+", "_", Path(f).stem)[-60:],
                ".pdf",
                repo,
                f"{HF}{repo}/resolve/main/{urllib.parse.quote(f)}",
                "CC-BY-4.0",
                "synthetic",
                people[key],
                label_origin="FHIR record behind the document",
                original_name=f,
            )
        )
    return out


def utility_bills() -> list[Rec]:
    """Sample bills published by utilities, plus company bills in the archive (labels read off the pages by hand)."""
    spec = json.loads((HERE / "utility_bills.json").read_text(encoding="utf-8"))
    return [
        rec(
            f"utility-{r['name']}",
            ".pdf",
            r["publisher"],
            r["url"],
            r["licence"],
            r["provenance"],
            r["truth"],
            label_origin="read from the page by hand",
        )
        for r in spec
    ]


BUILDERS: dict[str, Callable[[], list[Rec]]] = {
    "invoice": invoices,
    "receipt": receipts,
    "purchase_order": purchase_orders,
    "contract": contracts,
    "insurance_form": insurance,
    "utility_bill": utility_bills,
    "bank_statement": bank_statements,
    "resume": resumes,
    "research_paper": papers,
    "passport": passports,
    "national_id": national_ids,
    "driver_license": driver_licenses,
    "medical_report": medical_reports,
    "generic": generic,
}


def save(doc_type: str, r: Rec) -> Rec | None:
    path = DATA / doc_type / (r["id"] + r["ext"])
    r["truth"] |= LABEL_FIXES.get(r["id"], {})
    content = r.pop("content", None)
    if not path.exists():
        try:
            path.write_bytes(content or get(r["url"]))
        except Exception as exc:
            print(f"  skipped {r['id']}: {exc}")
            return None
    blob = path.read_bytes()
    r.update(
        document_type=doc_type, file=f"{doc_type}/{path.name}", bytes=len(blob), sha256=hashlib.sha256(blob).hexdigest()
    )
    return r


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated document types")
    args = ap.parse_args()
    MANIFEST.mkdir(exist_ok=True)
    for t in args.only.split(",") if args.only else BUILDERS:
        (DATA / t).mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(3 if t == "research_paper" else 8) as ex:
            recs = [
                r
                for r in ex.map(
                    lambda r, t=t: save(t, r), [b for b in BUILDERS[t]() if b["id"] not in REVIEWED_OUT_AFTER]
                )
                if r
            ]
        # Identical files (the archive holds photocopies) are kept once.
        uniq = list({r["sha256"]: r for r in recs}.values())
        (MANIFEST / f"{t}.jsonl").write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in uniq), encoding="utf-8"
        )
        keep = {Path(r["file"]).name for r in uniq}
        for stale in (p for p in (DATA / t).iterdir() if p.name not in keep):
            stale.unlink()
        print(f"{t}: {len(uniq)} documents, {sum(r['bytes'] for r in uniq) / 1e6:.0f} MB", flush=True)


if __name__ == "__main__":
    main()
