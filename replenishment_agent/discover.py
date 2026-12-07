"""Find companies that may sell a material: Gemini searches Google, the result is a CSV a PERSON checks.

  1. search(material)   Gemini (with Google Search grounding) lists Egyptian companies for the material.
  2. clean()            keeps only rows with a name AND a source page (http...), normalises Egyptian phones,
                        drops malformed emails, removes duplicates and marks companies already in our list.
  3. write_csv()        discovered/<material>_<date>.csv with an EMPTY verified_by column.
  4. A person opens the CSV, checks each company on its source page (and by phone for important ones),
     deletes wrong rows and writes their name in verified_by.
  5. companies.import_csv() imports ONLY rows with verified_by filled in. Then the normal flow:
     companies --material, rfq-companies, approve, send.
Nothing found by the AI is ever contacted before step 4. The AI can be wrong or out of date: that is why.
Needs GEMINI_API_KEY (see llm.py). Google Search grounding has its own free quota, then it is paid.
"""
from __future__ import annotations
import csv, io, json, os, re
from datetime import date

import companies as co
import llm

HERE = os.path.dirname(os.path.abspath(__file__))
COLUMNS = ["name", "city", "phone", "whatsapp", "email", "website", "category", "products", "source_url",
           "found_by", "already_in_list", "verified_by", "check_notes"]
KIND_WORDS = {"chemical": "cosmetic raw material / chemical", "primary_packaging": "cosmetic packaging (bottles, tubes, jars)",
              "closure_packaging": "caps, closures, pumps and sprays for cosmetic packaging"}


def prompt_for(material: str, kind: str, city: str | None, limit: int) -> str:
    readable = material.replace("_", " ").replace("PK-", "")
    return (
        f"Use Google Search to find up to {limit} companies in Egypt{' (' + city + ')' if city else ''} that sell or "
        f"distribute \"{readable}\" ({KIND_WORDS.get(kind, kind)}) to factories. Prefer manufacturers, importers and "
        "distributors with a website or a business-directory page (for example yellowpages.com.eg, alfehris.com).\n"
        "Return ONLY a JSON list, no other text. One object per company:\n"
        '{"name": str, "city": str|null, "phone": str|null, "whatsapp": str|null, "email": str|null, '
        '"website": str|null, "products": str|null, "source_url": str}\n'
        "Rules: copy contact details exactly as written on the page you found; use null when a detail is not on a "
        "page; never guess an email or phone number; source_url must be the page where you found the company.")


def _json_list(text: str) -> list:
    a, b = text.find("["), text.rfind("]")
    if a < 0 or b <= a:
        raise llm.LLMError("the AI did not return a JSON list")
    data = json.loads(text[a:b + 1])
    if not isinstance(data, list):
        raise llm.LLMError("the AI did not return a JSON list")
    return [d for d in data if isinstance(d, dict)]


def clean(rows: list[dict], existing_names: set[str], kind: str) -> tuple[list[dict], list[str]]:
    """Keep only rows we can check: a name and a real source page. Returns (rows, reasons for dropped rows)."""
    out, dropped, seen = [], [], set()
    for d in rows:
        name = re.sub(r"\s+", " ", str(d.get("name") or "")).strip()
        src = str(d.get("source_url") or "").strip()
        if not name:
            dropped.append("a row without a company name")
            continue
        if not re.match(r"https?://\S+\.\S+", src):
            dropped.append(f"{name}: no source page")
            continue
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        email = str(d.get("email") or "").strip().lower()
        phones = [p for p in (co.egypt_phone(x) for x in re.split(r"[|;,/]", str(d.get("phone") or ""))) if p]
        wa = co.egypt_phone(str(d.get("whatsapp") or "")) or next((p for p in phones if co.is_mobile(p)), None)
        out.append(dict(name=name, city=d.get("city") or "", phone=" | ".join(phones), whatsapp=wa or "",
                        email=email if co.EMAIL.fullmatch(email or "-") else "", website=d.get("website") or "",
                        category=KIND_WORDS.get(kind, kind), products=d.get("products") or "", source_url=src,
                        found_by="gemini_search", already_in_list="yes" if name in existing_names else "",
                        verified_by="", check_notes=""))
    return out, dropped


def search(con, env_id, material: str, kind: str, city: str | None = None, limit: int = 15, post=None) -> dict:
    """Ask Gemini (with Google Search) for candidate companies. Nothing is saved in the database."""
    if llm.provider() != "gemini":
        raise llm.LLMError("company search needs Gemini: set GEMINI_API_KEY (and LLM_PROVIDER is not 'none')")
    text, sources = llm.gemini_search(prompt_for(material, kind, city, limit), post=post)
    raw = _json_list(text)
    existing = {r[0] for r in con.execute("SELECT name FROM ext_companies WHERE environment_id=?", (env_id,))}
    rows, dropped = clean(raw, existing, kind)
    return dict(material=material, rows=rows, dropped=dropped, google_sources=sources, raw_count=len(raw))


def to_csv_text(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=COLUMNS)
    w.writeheader()
    for r in rows:
        w.writerow({k: r.get(k, "") for k in COLUMNS})
    return buf.getvalue()


def write_csv(rows: list[dict], material: str, folder: str | None = None) -> str:
    folder = folder or os.path.join(HERE, "discovered")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{re.sub(r'[^A-Za-z0-9_.-]+', '_', material)}_{date.today().isoformat()}.csv")
    with open(path, "w", encoding="utf-8-sig", newline="") as f:       # utf-8-sig: Excel shows Arabic correctly
        f.write(to_csv_text(rows))
    return path
