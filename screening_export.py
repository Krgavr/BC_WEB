"""Jednotný auditovatelný CSV report dvoufázového screeningu a ZIP export."""
import csv
import io
import json
import re
import zipfile
from pathlib import Path

CSV_FIELDS = [
    "Název článku", "Autoři", "Rok vydání", "DOI", "Soubor PDF",
    "Duplicita", "Metoda duplicity", "Původní PDF", "Abstrakt", "Zdroj metadat",
    "Screening názvu a abstraktu", "Důvod – název a abstrakt",
    "Posouzení plného textu", "Důvod – plný text", "Zdrojové stránky – plný text",
    "Klíčové informace", "Konečný návrh", "Použitý model", "Výzkumná otázka", "Kritéria zařazení", "Kritéria vyřazení",
]
STATUS = {"include": "Zařadit", "exclude": "Vyřadit", "uncertain": "Nelze rozhodnout", "error": "Chyba analýzy"}


def _cell(value):
    value = str(value if value is not None else "").replace("\x00", "")
    if value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + value
    return value


def _csv(rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS, delimiter=";", extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({f: _cell(row.get(f, "")) for f in CSV_FIELDS})
    return stream.getvalue().encode("utf-8-sig")


def _read_list(path):
    value = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    if not isinstance(value, list):
        raise ValueError("Neplatný formát výsledků.")
    return value


def _pages(record):
    return ", ".join(sorted({str(e["page"]) for e in record.get("evidence", [])
                             if isinstance(e, dict) and isinstance(e.get("page"), int) and e["page"] > 0}, key=int))


def make_report_rows(batch_dir: Path):
    documents = _read_list(batch_dir / "manifest.json")
    ta = {x.get("stored_name"): x for x in _read_list(batch_dir / "title_abstract_results.json") if isinstance(x, dict)}
    ft = {x.get("stored_name"): x for x in _read_list(batch_dir / "fulltext_results.json") if isinstance(x, dict)}
    config = batch_dir / "screening_settings.json"
    settings = json.loads(config.read_text(encoding="utf-8")) if config.is_file() else {}
    rows = []
    for doc in documents:
        if not isinstance(doc, dict) or not re.fullmatch(r"[0-9a-f]{32}\.pdf", str(doc.get("stored_name", ""))):
            continue
        stored = doc["stored_name"]
        bib, dup = doc.get("bibliography", {}), doc.get("duplicate", {})
        t, f = ta.get(stored, {}), ft.get(stored, {})
        duplicate = dup.get("status") == "duplicate"
        ta_status = t.get("decision", "")
        ft_status = f.get("decision", "")
        if duplicate:
            final = "Duplicita"
            full_label = "Neprovedeno – duplicita"
            ta_label = "Neprovedeno – duplicita"
        elif ta_status == "exclude":
            final = "Vyřadit"
            ta_label = STATUS["exclude"]
            full_label = "Neprovedeno – vyřazeno po názvu a abstraktu"
        elif ft_status in ("include", "exclude", "uncertain"):
            final = STATUS[ft_status]
            ta_label = STATUS.get(ta_status, "Nezpracováno")
            full_label = STATUS[ft_status]
        else:
            final = "Nezpracováno" if ft_status != "error" else "Chyba analýzy"
            ta_label = STATUS.get(ta_status, "Nezpracováno")
            full_label = STATUS.get(ft_status, "Neprovedeno")
        rows.append({
            "Název článku": bib.get("title", ""), "Autoři": bib.get("authors", ""),
            "Rok vydání": bib.get("year", ""), "DOI": bib.get("doi", ""),
            "Soubor PDF": doc.get("name", ""),
            "Duplicita": "Ano" if duplicate else "Ne" if dup else "Nezkontrolováno",
            "Metoda duplicity": dup.get("method", ""), "Původní PDF": dup.get("original_name", ""),
            "Abstrakt": bib.get("abstract", ""), "Zdroj metadat": bib.get("metadata_source", ""),
            "Screening názvu a abstraktu": ta_label,
            "Důvod – název a abstrakt": t.get("reason", ""),
            "Posouzení plného textu": full_label, "Důvod – plný text": f.get("reason", ""),
            "Zdrojové stránky – plný text": _pages(f),
            "Klíčové informace": f.get("key_information", "") or t.get("key_information", ""),
            "Konečný návrh": final, "Použitý model": f.get("model", "") or t.get("model", ""),
            "Výzkumná otázka": settings.get("question", ""), "Kritéria zařazení": settings.get("inclusion", ""),
            "Kritéria vyřazení": settings.get("exclusion", ""),
        })
    return rows


def export_screening_zip(batch_dir: Path):
    rows = make_report_rows(batch_dir)
    if not rows:
        raise ValueError("Nejsou k dispozici dokumenty pro export.")
    config = batch_dir / "screening_settings.json"
    settings = json.loads(config.read_text(encoding="utf-8")) if config.is_file() else {}
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("vsechny_studie.csv", _csv(rows))
        archive.writestr("zarazene_studie.csv", _csv([r for r in rows if r["Konečný návrh"] == "Zařadit"]))
        archive.writestr("vyrazene_studie.csv", _csv([r for r in rows if r["Konečný návrh"] == "Vyřadit"]))
        summary = {
            "vyzkumna_otazka": settings.get("question", ""),
            "kriteria_zarazeni": settings.get("inclusion", ""),
            "kriteria_vyrazeni": settings.get("exclusion", ""),
            "pdf_celkem": len(rows),
            "duplicity": sum(r["Konečný návrh"] == "Duplicita" for r in rows),
            "screening_nazvu_abstraktu": sum(r["Screening názvu a abstraktu"] in ("Zařadit", "Vyřadit", "Nelze rozhodnout") for r in rows),
            "vyrazeno_nazev_abstrakt": sum(r["Screening názvu a abstraktu"] == "Vyřadit" for r in rows),
            "posouzeno_plnych_textu": sum(r["Posouzení plného textu"] in ("Zařadit", "Vyřadit", "Nelze rozhodnout") for r in rows),
            "vyrazeno_plny_text": sum(r["Posouzení plného textu"] == "Vyřadit" for r in rows),
            "navrzeno_k_zarazeni": sum(r["Konečný návrh"] == "Zařadit" for r in rows),
            "nerozhodnuto": sum(r["Konečný návrh"] == "Nelze rozhodnout" for r in rows),
            "nedokonceno": sum(r["Konečný návrh"] in ("Nezpracováno", "Chyba analýzy") for r in rows),
            "poznámka": "Čísla se vztahují pouze na PDF nahraná uživatelem. Nejsou záznamy o vyhledávání ve Web of Science ani o nezískaných plných textech.",
        }
        archive.writestr("souhrn_prisma.json", json.dumps(summary, ensure_ascii=False, indent=2).encode("utf-8"))
    data.seek(0)
    return data
