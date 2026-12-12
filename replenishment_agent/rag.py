"""Documents people upload, searchable, with questions answered FROM those documents (RAG).

Accepted files: PDF (with a text layer), Word .docx, Excel .xlsx, CSV, TXT / Markdown, HTML, email .eml.
Scanned PDFs and photos have no text: they are stored as "no_text" (a person types the content, or OCR later).

  add_file()   a PERSON uploads a file (quote, price list, spec, CoA, MSDS, contract), optionally linked to a
               supplier / RFQ / material. A copy is kept in documents/ next to the database file (named by its
               sha256); the same file twice is stored once. The text is split into overlapping chunks.
  search()     BM25 keyword ranking over the chunks (works offline, English and Arabic: Arabic letters and digits
               are normalised). Returns passages with a reference like D3#2 (document 3, chunk 2).
  ask()        search, then (if an AI is configured) the AI answers ONLY from those passages and cites them.
               GUARDRAIL: the AI answer is refused if it cites a passage that was not given, or contains any number
               that is not written in the cited passages. Then the passages themselves are returned instead.
               Without an AI: the best passages are returned (no generated text).
  quote_from_document()   a supplier's quote file for an RFQ -> the normal reply parser -> a DRAFT quote a
               person confirms. Nothing from a document is used in a purchase order before a person confirms it.
"""
from __future__ import annotations
import csv, hashlib, io, json, math, os, re, zipfile
from collections import Counter

import workflow as wf
from db import now_utc, tx

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BYTES = 25 * 1024 * 1024
TYPES = {".pdf": "pdf", ".docx": "docx", ".xlsx": "xlsx", ".xlsm": "xlsx", ".csv": "csv", ".txt": "text",
         ".md": "text", ".html": "html", ".htm": "html", ".eml": "eml", ".png": "image", ".jpg": "image",
         ".jpeg": "image", ".webp": "image", ".tif": "image", ".tiff": "image"}
KINDS = ("quote", "price_list", "spec", "coa", "msds", "contract", "other")
CHUNK, OVERLAP = 900, 150
AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")
AR_NORM = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي"})
DIACRITICS = re.compile(r"[ً-ْـ]")
TOKEN = re.compile(r"[a-z0-9]+|[ء-ي]+")
STOP = {"the", "a", "an", "of", "for", "to", "and", "or", "in", "on", "is", "are", "what", "which", "how", "much",
        "many", "does", "do", "with", "by", "from", "per", "this", "that", "it", "be", "at", "as", "we", "our", "us",
        "من", "في", "على", "الى", "إلى", "عن", "ما", "هو", "هي", "كم", "هل", "و", "او", "أو", "مع", "لكل"}


class DocumentError(wf.InvalidInput):
    pass


# ------------------------------------------------------------------ reading files
def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1256", "latin-1"):             # cp1256 = Arabic Windows (old Excel CSVs)
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def extract(file_name: str, data: bytes) -> tuple[str, list[tuple[int | None, str]]]:
    """(file type, [(page or None, text)])."""
    ext = os.path.splitext(file_name.lower())[1]
    typ = TYPES.get(ext)
    if typ is None:
        raise DocumentError(f"file type {ext or '(none)'} is not accepted; use one of {', '.join(sorted(TYPES))}")
    if typ == "image":
        return typ, []
    if typ == "pdf":
        try:
            from pypdf import PdfReader
        except ImportError:
            raise DocumentError("PDF needs the pypdf package: pip install pypdf")
        try:
            reader = PdfReader(io.BytesIO(data))
            return typ, [(i + 1, p.extract_text() or "") for i, p in enumerate(reader.pages)]
        except Exception as e:
            raise DocumentError(f"cannot read this PDF ({type(e).__name__}: {e})")
    if typ == "docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                xml = z.read("word/document.xml").decode("utf-8")
        except Exception as e:
            raise DocumentError(f"cannot read this Word file ({type(e).__name__})")
        paras = []
        for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
            cells = re.sub(r"</w:tc>", " | ", p)
            t = "".join(re.findall(r"<w:t[^>]*>(.*?)</w:t>", cells, re.S))
            paras.append(_unxml(t))
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(paras))
        return typ, [(None, text)]
    if typ == "xlsx":
        from openpyxl import load_workbook
        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as e:
            raise DocumentError(f"cannot read this Excel file ({type(e).__name__})")
        pages = []
        for n, ws in enumerate(wb.worksheets, 1):
            rows = [" | ".join("" if v is None else str(v) for v in row) for row in ws.iter_rows(values_only=True)]
            rows = [r for r in rows if r.strip(" |")]
            pages.append((n, f"[sheet {ws.title}]\n" + "\n".join(rows)))
        return typ, pages
    text = _decode(data)
    if typ == "csv":
        rows = list(csv.reader(io.StringIO(text)))
        head = rows[0] if rows else []
        out = [" | ".join(head)] + [" | ".join(f"{h}: {v}" if h else v for h, v in zip(head, r)) for r in rows[1:]]
        return typ, [(None, "\n".join(out))]
    if typ == "html":
        from bs4 import BeautifulSoup
        return typ, [(None, BeautifulSoup(text, "html.parser").get_text("\n"))]
    if typ == "eml":
        from mailer import Mailer
        m = Mailer({})._parse(data, file_name)
        return typ, [(None, f"From: {m['sender']}\nSubject: {m['subject']}\nDate: {m['date']}\n\n{m['text']}")]
    return typ, [(None, text)]


def _unxml(t: str) -> str:
    return (t.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"').replace("&apos;", "'")
            .replace("&amp;", "&"))


def chunks(pages: list[tuple[int | None, str]]) -> list[tuple[int | None, str]]:
    out = []
    for page, text in pages:
        text = re.sub(r"[ \t]+", " ", text or "").strip()
        start = 0
        while start < len(text):
            end = min(len(text), start + CHUNK)
            if end < len(text):                          # end on a line / sentence break when there is one
                cut = max(text.rfind("\n", start + CHUNK // 2, end), text.rfind(". ", start + CHUNK // 2, end))
                end = cut + 1 if cut > 0 else end
            piece = text[start:end].strip()
            if piece:
                out.append((page, piece))
            if end >= len(text):
                break
            start = max(end - OVERLAP, start + 1)
    return out


# ------------------------------------------------------------------ storing
def add_file(con, env_id, path_or_name, by, data: bytes | None = None, kind="other", supplier_id=None, rfq_id=None,
             material=None, store_dir=None) -> dict:
    """A person uploads a file. path_or_name: a local path, or the file name when data (bytes) is given."""
    by = wf.require_human(by, "upload a document")
    if kind not in KINDS:
        raise DocumentError(f"kind must be one of {KINDS}")
    if data is None:
        with open(path_or_name, "rb") as f:
            data = f.read()
    name = os.path.basename(path_or_name)
    if not data:
        raise DocumentError("the file is empty")
    if len(data) > MAX_BYTES:
        raise DocumentError(f"file too large ({len(data) / 1e6:.1f} MB); the limit is {MAX_BYTES // 1024 // 1024} MB")
    if rfq_id is not None:
        r = wf.get_rfq(con, rfq_id)
        if r["environment_id"] != env_id:
            raise wf.NotFound("RFQ not found")
        supplier_id = supplier_id or r["supplier_id"]
    sha = hashlib.sha256(data).hexdigest()
    old = con.execute("SELECT * FROM ext_documents WHERE environment_id=? AND sha256=?", (env_id, sha)).fetchone()
    if old:
        n = con.execute("SELECT COUNT(*) FROM ext_document_chunks WHERE document_id=?", (old["document_id"],)).fetchone()[0]
        return dict(document_id=old["document_id"], file_name=old["file_name"], status=old["status"], chunks=n,
                    text_chars=old["text_chars"], note="this exact file was already uploaded; nothing added")
    typ, pages = extract(name, data)
    parts = chunks(pages)
    chars = sum(len(t) for _, t in parts)
    status = "indexed" if chars >= 20 else "no_text"
    note = None if status == "indexed" else (
        "no text found (scanned PDF or a photo): a person types the content, or add OCR later")
    db_file = con.execute("PRAGMA database_list").fetchone()[2]
    folder = store_dir or os.path.join(os.path.dirname(db_file) if db_file else HERE, "documents")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, sha + os.path.splitext(name)[1].lower()), "wb") as f:
        f.write(data)
    with tx(con):
        cur = con.execute("INSERT INTO ext_documents(environment_id,file_name,sha256,file_type,size_bytes,kind,"
                          "supplier_id,rfq_id,material,status,text_chars,note,uploaded_by,uploaded_at_utc,full_text) "
                          "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (env_id, name, sha, typ, len(data), kind, supplier_id, rfq_id, material, status, chars,
                           note, by, now_utc(), "\n\n".join(t for _, t in pages)))
        did = cur.lastrowid
        if status == "indexed":
            con.executemany("INSERT INTO ext_document_chunks(document_id,seq,page,text) VALUES (?,?,?,?)",
                            [(did, i + 1, p, t) for i, (p, t) in enumerate(parts)])
    return dict(document_id=did, file_name=name, status=status, chunks=len(parts) if status == "indexed" else 0,
                text_chars=chars, note=note)


def documents(con, env_id) -> list[dict]:
    return [dict(r) for r in con.execute(
        "SELECT d.document_id, d.file_name, d.file_type, d.kind, d.status, d.supplier_id, d.rfq_id, d.material, "
        "d.size_bytes, d.text_chars, d.note, d.uploaded_by, d.uploaded_at_utc, "
        "(SELECT COUNT(*) FROM ext_document_chunks c WHERE c.document_id=d.document_id) chunks "
        "FROM ext_documents d WHERE environment_id=? ORDER BY document_id", (env_id,))]


def document_text(con, document_id) -> str:
    r = con.execute("SELECT full_text FROM ext_documents WHERE document_id=?", (document_id,)).fetchone()
    return r[0] if r else ""


# ------------------------------------------------------------------ search (BM25)
def normalise(text: str) -> str:
    t = DIACRITICS.sub("", (text or "").translate(AR_DIGITS)).translate(AR_NORM).lower()
    return t


def tokens(text: str) -> list[str]:
    out = []
    for w in TOKEN.findall(normalise(text)):
        if w.startswith("ال") and len(w) > 4:            # Arabic article
            w = w[2:]
        if w in STOP:
            continue
        out.append(w)
    return out


def search(con, env_id, query: str, k: int = 5, supplier_id=None, rfq_id=None, material=None, kind=None) -> list[dict]:
    q = tokens(query)
    if not q:
        raise DocumentError("the question has no searchable words")
    sql = ("SELECT c.chunk_id, c.document_id, c.seq, c.page, c.text, d.file_name, d.kind, d.supplier_id, d.rfq_id "
           "FROM ext_document_chunks c JOIN ext_documents d USING(document_id) WHERE d.environment_id=?")
    p = [env_id]
    for col, val in (("supplier_id", supplier_id), ("rfq_id", rfq_id), ("material", material), ("kind", kind)):
        if val is not None:
            sql, p = sql + f" AND d.{col}=?", p + [val]
    rows = con.execute(sql, p).fetchall()
    if not rows:
        return []
    docs = [Counter(tokens(r["text"] + " " + r["file_name"])) for r in rows]
    n, avg = len(docs), sum(sum(d.values()) for d in docs) / len(docs) or 1
    df = Counter(t for d in docs for t in set(d))
    k1, b = 1.5, 0.75
    scored = []
    for r, d in zip(rows, docs):
        length = sum(d.values()) or 1
        s = 0.0
        for t in set(q):
            if t in d:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                s += idf * d[t] * (k1 + 1) / (d[t] + k1 * (1 - b + b * length / avg))
        if s > 0:
            scored.append((s, r))
    scored.sort(key=lambda x: -x[0])
    return [dict(ref=f"D{r['document_id']}#{r['seq']}", document_id=r["document_id"], chunk=r["seq"], page=r["page"],
                 file_name=r["file_name"], kind=r["kind"], supplier_id=r["supplier_id"], rfq_id=r["rfq_id"],
                 score=round(s, 3), text=r["text"]) for s, r in scored[:k]]


# ------------------------------------------------------------------ questions
NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
REF = re.compile(r"\[?D\d+#\d+\]?")


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in NUMBER.findall((text or "").translate(AR_DIGITS))}


def check_answer(answer: str, hits: list[dict]) -> list[str]:
    """Problems with an AI answer: unknown citations, numbers not written in the cited passages."""
    given = {h["ref"]: h for h in hits}
    cited = [c.strip("[]") for c in REF.findall(answer)]
    problems = [f"cites {c}, which was not given" for c in cited if c not in given]
    if not cited and not re.search(r"not (?:in|found in) the documents|غير موجود", answer, re.I):
        problems.append("no source cited")
    allowed = set()
    for c in cited or given:
        if c in given:
            allowed |= _numbers(given[c]["text"]) | _numbers(given[c]["file_name"])
    for num in _numbers(REF.sub(" ", answer)):
        if num not in allowed:
            problems.append(f"number {num} is not in the cited passages")
    return problems


def _extractive(question: str, hits: list[dict]) -> str:
    q = set(tokens(question))
    lines = []
    for h in hits[:3]:
        sents = re.split(r"(?<=[.!?؟])\s+|\n", h["text"])
        best = sorted(sents, key=lambda s: -len(q & set(tokens(s))))[:2]
        lines.append(f"[{h['ref']}] {h['file_name']}: " + " … ".join(s.strip() for s in best if s.strip()))
    return "Most relevant passages (no generated text):\n" + "\n".join(lines)


def ask(con, env_id, question: str, llm=None, k: int = 5, **filters) -> dict:
    hits = search(con, env_id, question, k, **filters)
    if not hits:
        return dict(answer="Nothing about this was found in the uploaded documents.", sources=[], method="search",
                    refused=None)
    if llm is None:
        import llm as llm_mod
        llm = llm_mod.default()
    if llm is None:
        return dict(answer=_extractive(question, hits), sources=hits, method="search only (no AI configured)",
                    refused=None)
    ctx = "\n\n".join(f"[{h['ref']}] (file {h['file_name']}, page {h['page'] or '-'})\n{h['text']}" for h in hits)
    prompt = ("You answer questions for a procurement team using ONLY the passages below from their documents.\n"
              "Rules: use only facts written in the passages; after every fact put the passage reference in square "
              "brackets, e.g. [D3#2]; copy numbers exactly as written; do not calculate, convert or estimate; if "
              "the passages do not answer the question, say 'not in the documents'. Answer in the language of the "
              f"question, briefly.\n\nPASSAGES:\n{ctx}\n\nQUESTION: {question}\nANSWER:")
    try:
        answer = (llm(prompt) or "").strip()
    except Exception as e:
        return dict(answer=_extractive(question, hits), sources=hits, method="search only (AI failed)",
                    refused=f"{type(e).__name__}: {e}"[:300])
    problems = check_answer(answer, hits)
    if problems:
        return dict(answer=_extractive(question, hits), sources=hits, method="search only (AI answer refused)",
                    refused="; ".join(problems)[:500])
    cited = {c.strip("[]") for c in REF.findall(answer)}
    return dict(answer=answer, sources=[h for h in hits if h["ref"] in cited] or hits, method="ai (checked against "
                "the passages)", refused=None)


def quote_from_document(con, document_id, rfq_id, actor, llm=None) -> dict:
    """A supplier's quote file -> the reply parser -> a DRAFT quote (a person confirms it)."""
    import quotes
    d = con.execute("SELECT * FROM ext_documents WHERE document_id=?", (document_id,)).fetchone()
    if d is None:
        raise wf.NotFound("document not found")
    if d["status"] != "indexed":
        raise DocumentError(f"{d['file_name']} has no text; type the quote in by hand (POST /quotes)")
    r = wf.get_rfq(con, rfq_id)
    if r["status"] not in ("sent", "no_response", "quote_received", "replied_needs_review"):
        raise wf.WorkflowError(f"RFQ {r['rfq_number']} is {r['status']}; a quote can only be added after it was sent")
    text = document_text(con, document_id)
    return quotes.ingest(con, rfq_id, text, f"document:{d['file_name']}", None, actor=actor, llm=llm,
                         document_id=document_id)
