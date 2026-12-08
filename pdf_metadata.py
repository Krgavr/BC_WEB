"""Ověřitelná metadata PDF a kontrola duplicit pro samostatný modul analýzy."""

import hashlib
import html
import json
import re
import unicodedata
from difflib import SequenceMatcher
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

METADATA_VERSION = 2
PDF_ID_RE = re.compile(r"[0-9a-f]{32}\.pdf\Z")
DOI_RE = re.compile(r"(?<!\w)10\.\d{4,9}/[^\s<>\"'\]}]+", re.IGNORECASE)
ABSTRACT_HEADING_RE = re.compile(r"(?im)^\s*(?:abstract|abstrakt|souhrn)\s*[:.\-–]?\s*(.*)$")
END_SECTION_RE = re.compile(
    r"(?im)^\s*(?:(?:\d+(?:\.\d+)*\.?|[IVX]+\.)\s+)?"
    r"(?:keywords?|key\s+words|index\s+terms|klíčová\s+slova|"
    r"introduction|úvod|references|bibliography|acknowledg(?:e)?ments)\b"
    r"(?:\s*[:.\-–]|\s*$)"
)
BAD_TITLE_RE = re.compile(r"(?i)(?:\.indd\b|\.(?:docx?|pptx?|pdf)\b|^untitled$|^document$|^microsoft word$|^article$|^final version$)")
BAD_AUTHOR_RE = re.compile(r"(?i)^(?:unknown|author|user|admin|microsoft|acrobat|latex|elsevier|springer)$")
COPYRIGHT_RE = re.compile(
    r"(?i)(?:all rights reserved|permission(?:s)? (?:from|to|is)|"
    r"copy otherwise|redistribute|copyright|©|creative commons license|"
    r"this (?:article|work) is (?:licensed|distributed)|published by the|"
    r"publication rights|licensee|terms and conditions|"
    r"requests? permissions|doi\.org|(?:^|\n)issn\b)"
)


def _clean(value, limit=500):
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\x00", " ").split())[:limit]


def _valid_title(value):
    title = _clean(value)
    if not (12 <= len(title) <= 500) or BAD_TITLE_RE.search(title):
        return False
    if title.count("/") > 4 or title.isdigit():
        return False
    return True


def _doi(text):
    match = DOI_RE.search(text or "")
    return match.group(0).rstrip(".,;:)]}>").lower() if match else ""


def _find_doi_in_opening(pages):
    # Identifikátor článku bývá na prvních stránkách, nikoli v seznamu literatury.
    for page in pages[:2]:
        if not isinstance(page, dict):
            continue
        text = str(page.get("text", ""))
        text = re.split(r"(?im)^\s*(?:references|bibliography|literatura)\s*$", text, maxsplit=1)[0]
        # DOI bývá rozdělen na konci řádku, ale nespájujeme libovolná slova.
        first = text[:11000]
        candidate = _doi(first)
        if candidate:
            return candidate
        collapsed = re.sub(r"(10\.\d{4,9}/[^\s]{1,140})\s*\n\s*([^\s]{1,100})", r"\1\2", first)
        candidate = _doi(collapsed)
        if candidate:
            return candidate
    return ""


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _abstract_is_plausible(text):
    normal = _clean(text, 5000)
    if not 30 <= len(normal.split()) <= 650:
        return False
    # Copyright / vydavatelská hlavička není abstrakt. Nezaměňovat za text studie.
    if COPYRIGHT_RE.search(normal[:450]):
        return False
    if len(re.findall(r"\b(?:https?://|www\.|@)\b", normal[:450], re.I)) > 1:
        return False
    return True


def _abstract_from_pages(pages):
    # Pouze explicitně označený oddíl. Nikdy nehádáme abstrakt z náhodného odstavce.
    raw = "\n".join(str(p.get("text", "")) for p in pages[:3] if isinstance(p, dict))
    for match in ABSTRACT_HEADING_RE.finditer(raw):
        start = match.start(1)
        candidate = raw[start:start + 5500]
        stop = END_SECTION_RE.search(candidate)
        if stop:
            candidate = candidate[:stop.start()]
        # Strukturované abstrakty mohou obsahovat Methods, Results, Conclusion.
        candidate = re.split(r"(?im)^\s*(?:1\.|I\.)\s+[A-Z][^\n]{3,100}$", candidate, maxsplit=1)[0]
        candidate = _clean(candidate, 4000)
        if _abstract_is_plausible(candidate):
            return candidate
    return ""


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _crossref_abstract(text):
    if not isinstance(text, str) or not text:
        return ""
    parser = _PlainText()
    parser.feed(html.unescape(text))
    cleaned = _clean(" ".join(parser.parts), 4000)
    return cleaned if _abstract_is_plausible(cleaned) else ""


def _fetch_crossref(url):
    req = Request(url, headers={
        "User-Agent": "BC-WEB-academic-prototype/1.1 (bibliographic metadata lookup)",
        "Accept": "application/json",
    })
    with urlopen(req, timeout=7) as resp:
        return json.load(resp).get("message", {})


def _crossref_fields(data):
    authors = []
    for person in (data.get("author") or [])[:35]:
        if not isinstance(person, dict):
            continue
        name = _clean(" ".join(filter(None, [person.get("given", ""), person.get("family", "")])), 120)
        if name:
            authors.append(name)
    year = ""
    for field in ("published", "issued", "published-print", "published-online"):
        date = data.get(field)
        parts = date.get("date-parts", [[]]) if isinstance(date, dict) else [[]]
        if parts and parts[0] and isinstance(parts[0][0], int):
            year = str(parts[0][0])
            break
    titles = data.get("title") or []
    title = _clean(titles[0]) if isinstance(titles, list) and titles else ""
    return {
        "title": title if _valid_title(title) else "",
        "authors": _clean("; ".join(authors), 2000),
        "year": year,
        "doi": _doi(str(data.get("DOI", ""))),
        "abstract": _crossref_abstract(data.get("abstract", "")),
    }


def _normal_title(value):
    norm = unicodedata.normalize("NFKD", value).casefold()
    norm = "".join(c for c in norm if not unicodedata.combining(c))
    return " ".join(re.findall(r"[a-z0-9]+", norm))


def _verified_title_match(wanted, candidate):
    left, right = _normal_title(wanted), _normal_title(candidate)
    if not left or not right:
        return False
    if left == right:
        return True
    # Přísné ověření proti přiřazení jiné publikace podle prvního výsledku.
    return min(len(left), len(right)) >= 30 and SequenceMatcher(None, left, right).ratio() >= 0.96


def _crossref_lookup(doi="", title=""):
    """DOI lookup, případně přísně ověřené hledání podle názvu."""
    if doi:
        try:
            data = _fetch_crossref("https://api.crossref.org/works/" + quote(doi, safe=""))
            result = _crossref_fields(data)
            if result["doi"] == doi:
                return result
        except (OSError, ValueError, TypeError, KeyError, TimeoutError):
            pass
        return {}
    if not _valid_title(title):
        return {}
    try:
        qs = urlencode({"query.title": title, "rows": 5})
        data = _fetch_crossref("https://api.crossref.org/works?" + qs)
        for item in data.get("items", []):
            if not isinstance(item, dict):
                continue
            found = _crossref_fields(item)
            if found["doi"] and _verified_title_match(title, found["title"]):
                return found
    except (OSError, ValueError, TypeError, KeyError, TimeoutError):
        pass
    return {}


def _pdf_info(pdf_path, pages_path):
    from pypdf import PdfReader
    title = authors = year = doi = abstract = ""
    reader = PdfReader(str(pdf_path))
    meta = reader.metadata
    if meta:
        candidate = _clean(str(meta.title or ""))
        if _valid_title(candidate):
            title = candidate
        candidate = _clean(str(meta.author or ""), 2000)
        if candidate and not BAD_AUTHOR_RE.fullmatch(candidate):
            authors = candidate
        for key, value in meta.items():
            if "doi" in str(key).lower() and value:
                doi = _doi(str(value)) or doi

    pages = []
    if pages_path.is_file():
        loaded = json.loads(pages_path.read_text(encoding="utf-8"))
        pages = loaded if isinstance(loaded, list) else []
        if not doi:
            doi = _find_doi_in_opening(pages)
        abstract = _abstract_from_pages(pages)

    verified = _crossref_lookup(doi, title)
    if verified:
        source = "Crossref (DOI)" if doi else "Crossref (ověřený název)"
    else:
        source = "PDF metadata / úvodní strany" if title or authors or doi or abstract else "Nenalezeno"
    return {
        "title": verified.get("title") or title,
        "authors": verified.get("authors") or authors,
        "year": verified.get("year") or year,
        "doi": verified.get("doi") or doi,
        "abstract": abstract or verified.get("abstract", ""),
        "metadata_source": source,
        "metadata_note": "Neověřené údaje PDF před citováním zkontrolujte; chybějící údaje nejsou domýšleny.",
        "metadata_version": METADATA_VERSION,
    }


def detect_metadata_and_duplicates(batch_dir: Path, documents: list, progress_callback=None):
    prepared = []
    for index, item in enumerate(documents, start=1):
        doc = dict(item)
        stored_name = doc.get("stored_name", "")
        if not isinstance(stored_name, str) or not PDF_ID_RE.fullmatch(stored_name):
            raise ValueError("Neplatný identifikátor PDF.")
        pdf_path = batch_dir / stored_name
        if not pdf_path.is_file():
            raise ValueError("Chybí jeden z nahraných dokumentů PDF.")
        pages_path = batch_dir / f"{stored_name[:-4]}_pages.json"
        try:
            bibliography = _pdf_info(pdf_path, pages_path)
        except (OSError, ValueError, TypeError, KeyError):
            bibliography = {
                "title": "", "authors": "", "year": "", "doi": "", "abstract": "",
                "metadata_source": "", "metadata_note": "Metadata nelze z PDF přečíst.",
                "metadata_version": METADATA_VERSION,
            }
        doc["bibliography"] = bibliography
        doc["sha256"] = _sha256(pdf_path)
        prepared.append(doc)
        if progress_callback:
            progress_callback(index, len(documents))

    hashes, dois = {}, {}
    duplicates = 0
    for doc in prepared:
        digest, doi = doc["sha256"], doc["bibliography"].get("doi", "").lower()
        original = hashes.get(digest)
        method = "SHA-256" if original else ""
        if not original and doi:
            original = dois.get(doi)
            method = "DOI" if original else ""
        if original:
            duplicates += 1
            doc["duplicate"] = {
                "status": "duplicate", "method": method,
                "original_stored_name": original["stored_name"],
                "original_name": original.get("name", ""),
            }
        else:
            doc["duplicate"] = {
                "status": "unique", "method": "", "original_stored_name": "", "original_name": "",
            }
        hashes.setdefault(digest, original or doc)
        if doi:
            dois.setdefault(doi, original or doc)
    stats = {
        "total": len(prepared), "duplicates": duplicates, "unique": len(prepared) - duplicates,
        "with_doi": sum(bool(d["bibliography"].get("doi")) for d in prepared),
        "with_title": sum(bool(d["bibliography"].get("title")) for d in prepared),
        "with_abstract": sum(bool(d["bibliography"].get("abstract")) for d in prepared),
        "metadata_version": METADATA_VERSION,
    }
    return prepared, stats
