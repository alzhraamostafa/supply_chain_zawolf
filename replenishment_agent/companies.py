"""Companies that may sell our raw materials, beyond the 10 registered suppliers.

Where they come from
  1. CSV import (always works): name, phone, whatsapp, email, website, form_url, city, category, products, source_url.
     Copy a list from Yellow Pages / Al Fehris / a trade fair / a colleague into a spreadsheet and save as CSV.
  2. Business directories (directories.json): a polite reader (robots.txt respected, delay between pages) that opens
     a search / sector page, follows the company-profile links and reads name, phones, email, WhatsApp and website.
     Each directory is OFF until someone has checked that site's terms of use and switched it on.
  3. One by one (add_company).

Then: matching(material) lists the companies whose category / products / name fit the material, the agent drafts
one RFQ per company (rfq.create_sourcing_rfqs), a person approves them (one by one or in a batch), and they are
sent by email or handed over as WhatsApp links. A company that asks not to be contacted is set to do_not_contact.
Ordering from a company that is not in the suppliers master needs the data team to register it first.
"""
from __future__ import annotations
import csv, io, json, os, re
from urllib.parse import urljoin, urlparse

import scraper
import workflow as wf
from db import now_utc, tx
from workflow import InvalidInput, NotFound

HERE = os.path.dirname(os.path.abspath(__file__))
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<!\d)(?:\+?20[\s-]?)?0?(1[0125](?:[\s-]?\d){8}|[2-9](?:[\s-]?\d){7,8})(?!\d)")
AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
KIND_WORDS = {
    "chemical": r"كيماو|كيميا|خام|خامات|مستحضرات|تجميل|عطور|زيوت|مواد فعالة|chemical|raw material|cosmetic|"
                r"fragrance|aroma|surfactant|essential oil|extract",
    "primary_packaging": r"عبوات|تعبئة|تغليف|بلاستيك|زجاج|انابيب|أنابيب|علب|packag|bottle|plastic|tube|jar|glass|pet\b",
    "closure_packaging": r"اغطية|أغطية|غطاء|بلف|طلمب|سبراي|cap|closure|pump|spray|lid|roll.?on",
}
CSV_FIELDS = ("name", "phone", "whatsapp", "email", "website", "form_url", "city", "category", "products", "source_url")
# a CSV that has a verified_by column (every file written by discover.py) imports ONLY the rows a person signed


# ------------------------------------------------------------------ phones
def egypt_phone(raw: str) -> str | None:
    """'0103-3330-150' -> '+201033330150'; landlines '02 2345 6789' -> '+20223456789'. None if not a phone."""
    d = re.sub(r"\D", "", (raw or "").translate(AR_DIGITS))
    if d.startswith("0020"):
        d = d[4:]
    elif d.startswith("20") and len(d) >= 11:
        d = d[2:]
    d = d.lstrip("0")
    if re.fullmatch(r"1[0125]\d{8}", d) or re.fullmatch(r"[2-9]\d{7,8}", d):
        return "+20" + d
    return None


def is_mobile(e164: str | None) -> bool:
    return bool(e164 and re.fullmatch(r"\+201[0125]\d{8}", e164))


# ------------------------------------------------------------------ adding
def _next_id(con):
    n = con.execute("SELECT COUNT(*) FROM ext_companies").fetchone()[0] + 1
    while con.execute("SELECT 1 FROM ext_companies WHERE company_id=?", (f"CO-{n:05d}",)).fetchone():
        n += 1
    return f"CO-{n:05d}"


def add_company(con, env_id, by, name, source="manual", phone=None, whatsapp=None, email=None, website=None,
                form_url=None, city=None, category=None, products=None, source_url=None,
                verified_by=None) -> tuple[str, bool]:
    """Returns (company_id, created). An existing company with the same name is updated with any new details."""
    name = re.sub(r"\s+", " ", (name or "")).strip()
    if not name:
        raise InvalidInput("company name is required")
    phones = [p for p in (egypt_phone(x) for x in re.split(r"[|;,/]", phone or "")) if p]
    wa = egypt_phone(whatsapp) if whatsapp else next((p for p in phones if is_mobile(p)), None)
    email = (email or "").strip().lower() or None
    if email and not EMAIL.fullmatch(email):
        email = None
    vals = dict(city=city, category=category, products=products, phone=" | ".join(phones) or None, whatsapp=wa,
                email=email, website=website, form_url=form_url, source_url=source_url)
    if verified_by:
        vals.update(verified_by=verified_by.strip(), verified_at_utc=now_utc())
    old = con.execute("SELECT * FROM ext_companies WHERE environment_id=? AND name=?", (env_id, name)).fetchone()
    with tx(con):
        if old:
            upd = {k: v for k, v in vals.items() if v and not old[k]}
            if upd:
                con.execute(f"UPDATE ext_companies SET {', '.join(f'{k}=?' for k in upd)}, updated_by=?, updated_at_utc=? "
                            "WHERE company_id=?", (*upd.values(), by, now_utc(), old["company_id"]))
            return old["company_id"], False
        cid = _next_id(con)
        con.execute("INSERT INTO ext_companies(company_id,environment_id,name,city,category,products,phone,whatsapp,email,"
                    "website,form_url,source,source_url,status,added_by,added_at_utc,verified_by,verified_at_utc) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?,?,?,?)",
                    (cid, env_id, name, city, category, products, vals["phone"], wa, email, website, form_url, source,
                     source_url, by, now_utc(), vals.get("verified_by"), vals.get("verified_at_utc")))
    return cid, True


def import_csv(con, env_id, text: str, by, source="csv") -> dict:
    """CSV with a header row; column names as in CSV_FIELDS (Arabic headers الاسم/التليفون/واتساب/الايميل also work)."""
    alias = {"الاسم": "name", "اسم الشركة": "name", "التليفون": "phone", "الهاتف": "phone", "تليفون": "phone",
             "واتساب": "whatsapp", "الايميل": "email", "البريد": "email", "الموقع": "website", "المدينة": "city",
             "التصنيف": "category", "المنتجات": "products", "company": "name", "mobile": "phone", "e-mail": "email"}
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    rows = list(reader)
    if not rows:
        raise InvalidInput("the CSV is empty or has no header row")
    needs_check = "verified_by" in [(h or "").strip().lower() for h in (reader.fieldnames or [])]
    created = updated = skipped = unverified = 0
    ids, waiting = [], []
    for r in rows:
        r = {alias.get((k or "").strip().lower(), alias.get((k or "").strip(), (k or "").strip().lower())): (v or "").strip()
             for k, v in r.items()}
        if not r.get("name"):
            skipped += 1
            continue
        if needs_check and not r.get("verified_by"):
            unverified += 1                         # found (e.g. by the AI) but nobody checked it yet
            waiting.append(r["name"])
            continue
        cid, new = add_company(con, env_id, by, r["name"], r.get("found_by") or source,
                               verified_by=r.get("verified_by") or None,
                               **{k: r.get(k) or None for k in CSV_FIELDS if k != "name"})
        ids.append(cid)
        created += new
        updated += not new
    return dict(created=created, updated_or_existing=updated, skipped=skipped, not_verified_not_imported=unverified,
                waiting_for_check=waiting, company_ids=ids)


def set_status(con, company_id, status, by, env_id):
    by = wf.require_human(by, "change a company")
    if status not in ("active", "do_not_contact", "rejected"):
        raise InvalidInput("status must be active, do_not_contact or rejected")
    get(con, company_id, env_id)
    with tx(con):
        con.execute("UPDATE ext_companies SET status=?, updated_by=?, updated_at_utc=? WHERE company_id=?",
                    (status, by, now_utc(), company_id))


def get(con, company_id, env_id):
    r = con.execute("SELECT * FROM ext_companies WHERE company_id=? AND environment_id=?", (company_id, env_id)).fetchone()
    if r is None:
        raise NotFound(f"company {company_id} not found")
    return r


# ------------------------------------------------------------------ who sells what
def matching(con, env_id, material: str, kind: str, include_inactive=False) -> list[dict]:
    """Companies that may sell the material: its name in their products (strong), or their category / products fit
    the kind of material (broad: a person reviews the RFQ list before approving it)."""
    out = []
    for r in con.execute("SELECT * FROM ext_companies WHERE environment_id=?" +
                         ("" if include_inactive else " AND status='active'"), (env_id,)):
        text = " ".join(x for x in (r["name"], r["category"], r["products"]) if x)
        strong = any(scraper.match_score(material, part) >= 0.6 for part in re.split(r"[,،;|\n]", r["products"] or "") if part.strip())
        broad = bool(re.search(KIND_WORDS.get(kind, "$^"), text, re.I))
        if strong or broad:
            out.append(dict(dict(r), match="product" if strong else "category",
                            can_contact_by=[c for c in ("email", "whatsapp", "form_url", "phone") if r[c]]))
    out.sort(key=lambda d: (d["match"] != "product", not d["email"], not d["whatsapp"], d["name"]))
    return out


def contact(r) -> dict:
    """Best RFQ channel for a company: email, then WhatsApp, then its web form, else phone (a person calls)."""
    if r["email"]:
        return dict(channel="email", recipient=r["email"], language="ar")
    if r["whatsapp"]:
        return dict(channel="whatsapp", recipient=r["whatsapp"], language="ar")
    if r["form_url"]:
        return dict(channel="web_form", recipient=r["form_url"], language="ar")
    return dict(channel="manual", recipient=r["phone"], language="ar")


def verify(con, env_id, company_id, by):
    """A person checked the company and its contact details (source page / phone call) and vouches for them.
    Only verified companies can receive a real email (sender.py)."""
    import workflow as wf
    by = wf.require_human(by, "verify a company")
    r = con.execute("SELECT 1 FROM ext_companies WHERE company_id=? AND environment_id=?", (company_id, env_id)).fetchone()
    if r is None:
        raise NotFound(f"company {company_id} not found")
    with tx(con):
        con.execute("UPDATE ext_companies SET verified_by=?, verified_at_utc=?, updated_by=?, updated_at_utc=? "
                    "WHERE company_id=?", (by, now_utc(), by, now_utc(), company_id))


# ------------------------------------------------------------------ business directories
def load_directories() -> dict:
    p = os.path.join(HERE, "directories.json")
    if not os.path.exists(p):
        return {}
    with open(p, encoding="utf-8") as f:
        return {k: v for k, v in json.load(f).items() if not k.startswith("_")}


def extract_profile(html: str, url: str, cfg: dict | None = None) -> dict:
    """Name, phones, emails, WhatsApp, website and description from one company page (generic: works without
    selectors; give name_selector / products_selector in directories.json for better results)."""
    from bs4 import BeautifulSoup
    cfg = cfg or {}
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    pick = lambda sel: (soup.select_one(sel).get_text(" ", strip=True) if sel and soup.select_one(sel) else None)
    name = pick(cfg.get("name_selector")) or pick("h1") or (soup.title.get_text(strip=True) if soup.title else None)
    text = soup.get_text("\n", strip=True).translate(AR_DIGITS)
    emails, phones, wa, sites = set(), [], None, []
    for a in soup.find_all("a", href=True):
        h = a["href"].strip()
        if h.lower().startswith("mailto:"):
            emails.add(h[7:].split("?")[0].lower())
        elif h.lower().startswith("tel:"):
            phones.append(h[4:])
        elif "wa.me/" in h or "whatsapp.com/send" in h:
            m = re.search(r"(?:wa\.me/|phone=)(\+?\d+)", h)
            wa = wa or (m and egypt_phone(m.group(1)))
        elif h.startswith("http") and urlparse(h).netloc and urlparse(h).netloc != urlparse(url).netloc and \
                not re.search(r"facebook|instagram|twitter|x\.com|linkedin|youtube|google|tiktok|apple|play\.", h):
            sites.append(h)
    emails |= {e.lower() for e in EMAIL.findall(text)}
    phones += [m.group(0) for m in PHONE.finditer(text)]
    phones = list(dict.fromkeys(p for p in (egypt_phone(x) for x in phones) if p))
    products = pick(cfg.get("products_selector")) or " ".join(
        p.get_text(" ", strip=True) for p in soup.find_all(["p", "li"])[:15])[:1000]
    return dict(name=name, phones=phones, emails=sorted(emails), whatsapp=wa or next((p for p in phones if is_mobile(p)), None),
                website=sites[0] if sites else None, products=products, url=url)


def profile_links(html: str, url: str, pattern: str) -> tuple[list[str], str | None]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    rx = re.compile(pattern)
    links = list(dict.fromkeys(urljoin(url, a["href"]) for a in soup.find_all("a", href=True) if rx.search(a["href"])))
    nxt = soup.find("a", attrs={"rel": "next"}) or soup.find("a", string=re.compile(r"^\s*(next|التالي|»|›)\s*$", re.I))
    return links, (urljoin(url, nxt["href"]) if nxt and nxt.get("href") else None)


def scrape_directory(con, env_id, name: str, start_url: str, by, cfg: dict | None = None, fetcher=None,
                     category=None) -> dict:
    """Read a directory search / sector page, follow the company links, store each company."""
    cfg = cfg if cfg is not None else load_directories().get(name)
    if cfg is None:
        raise NotFound(f"directory {name} is not in directories.json")
    if not cfg.get("enabled"):
        raise wf.NotAllowed(f"directory {name} is switched off: check its terms of use, then set enabled=true "
                            "in directories.json (or import a CSV instead)")
    host = urlparse(start_url).netloc
    if cfg.get("domain") and not host.endswith(cfg["domain"]):
        raise InvalidInput(f"{start_url} is not on {cfg['domain']}")
    fetcher = fetcher or scraper.Fetcher(delay_seconds=float(cfg.get("delay_seconds", 3.0)))
    url, pages, found, ids, errors = start_url, 0, 0, [], []
    while url and pages < int(cfg.get("max_pages", 3)):
        try:
            html = fetcher.get(url, cfg.get("render", "static"))
        except Exception as e:
            errors.append(f"{url}: {e}")
            break
        pages += 1
        links, url = profile_links(html, url, cfg["profile_link_pattern"])
        for link in links[: int(cfg.get("max_companies_per_page", 30))]:
            try:
                p = extract_profile(fetcher.get(link, cfg.get("render", "static")), link, cfg)
            except Exception as e:
                errors.append(f"{link}: {e}")
                continue
            if not p["name"]:
                continue
            cid, _ = add_company(con, env_id, by, p["name"], name, phone=" | ".join(p["phones"]),
                                 whatsapp=p["whatsapp"], email=p["emails"][0] if p["emails"] else None,
                                 website=p["website"], category=category, products=p["products"], source_url=link)
            ids.append(cid)
            found += 1
    return dict(directory=name, pages=pages, companies=found, company_ids=list(dict.fromkeys(ids)), errors=errors)
