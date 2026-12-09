import os
import re
from pathlib import Path
import zipfile
import threading
import json
import shutil
from uuid import uuid4
from secrets import token_urlsafe

from cachelib.file import FileSystemCache
from dotenv import load_dotenv
from flask import (
    Flask,
    jsonify,
    abort,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from flask_session import Session

from wos_doi.wos_connection import check_wos_connection
from wos_doi.wos_api import search_dois, WosSearchError
from download_pdfs import download_pdfs_for_run, read_dois_from_csv
from config.settings import (
    MAX_ANALYSIS_FILES,
    MAX_ANALYSIS_FILE_MB,
    MAX_ANALYSIS_UPLOAD_MB,
    MAX_ANALYSIS_FILE_BYTES,
    MAX_ANALYSIS_UPLOAD_BYTES,
    EMBEDDING_MODEL,
)


# Načtení proměnných prostředí ze souboru .env
load_dotenv()


# Absolutní cesta ke kořenové složce projektu
BASE_DIR = Path(__file__).resolve().parent

# Složka pro ukládání serverových relací
SESSION_DIRECTORY = BASE_DIR / ".flask_session"

# Složka pro ukládání výsledků vyhledávání
RUNS_DIRECTORY = BASE_DIR / "results" / "runs"

# Samostatné úložiště pro druhý modul (nezávislé na vyhledávání DOI)
ANALYSIS_DIRECTORY = BASE_DIR / "results" / "analysis_uploads"

# Vytvoření potřebných složek
SESSION_DIRECTORY.mkdir(parents=True, exist_ok=True)
RUNS_DIRECTORY.mkdir(parents=True, exist_ok=True)
ANALYSIS_DIRECTORY.mkdir(parents=True, exist_ok=True)


# Vytvoření instance aplikace Flask
app = Flask(__name__)


# =========================
# SPRÁVA STAHOVÁNÍ PDF
# =========================

DOWNLOAD_TASKS = {}
DOWNLOAD_TASKS_LOCK = threading.Lock()
ACTIVE_DOWNLOAD_RUN_ID = None

# API klíče OpenAI uchováváme pouze v paměti běžícího procesu.
# Do souborových Flask relací ukládáme jen náhodné identifikátory.
OPENAI_KEYS = {}
OPENAI_KEYS_LOCK = threading.Lock()

# Jedna aktivní analytická úloha pro každou dávku PDF; stav bez API klíče.
ANALYSIS_TASKS = {}
ANALYSIS_TASKS_LOCK = threading.Lock()



def _get_openai_key():
    """Vrátí klíč propojený s aktuální relací, nikoli uložený na disku."""
    token = session.get("openai_connection_token")
    if not isinstance(token, str):
        return None
    with OPENAI_KEYS_LOCK:
        return OPENAI_KEYS.get(token)


def run_pdf_download_in_background(
    run_id,
    doi_csv,
    run_directory,
    rules_file,
):
    """
    Spustí stahování na pozadí
    a aktualizuje průběžné statistiky.
    """

    global ACTIVE_DOWNLOAD_RUN_ID

    with DOWNLOAD_TASKS_LOCK:
        task = DOWNLOAD_TASKS[run_id]

        if task["stop_event"].is_set():
            task["status"] = "stopping"
        else:
            task["status"] = "running"

    def update_progress(summary, total_dois):
        with DOWNLOAD_TASKS_LOCK:
            task["total"] = total_dois
            task["processed"] = summary["total"]
            task["downloaded"] = summary["downloaded"]
            task["failed"] = summary["failed"]
            task["error_counts"] = summary["error_counts"]

    try:
        summary = download_pdfs_for_run(
            doi_csv=str(doi_csv),
            run_dir=str(run_directory),
            rules_file=str(rules_file),
            delay_seconds=1.0,
            progress_callback=update_progress,
            stop_event=task["stop_event"],
        )

        with DOWNLOAD_TASKS_LOCK:
            task["summary"] = summary

            if summary["cancelled"]:
                task["status"] = "stopped"
            else:
                task["status"] = "completed"

    except Exception as error:
        app.logger.exception(
            "Chyba při stahování PDF na pozadí"
        )

        with DOWNLOAD_TASKS_LOCK:
            task["error"] = str(error)
            task["status"] = "error"

    finally:
        with DOWNLOAD_TASKS_LOCK:
            if ACTIVE_DOWNLOAD_RUN_ID == run_id:
                ACTIVE_DOWNLOAD_RUN_ID = None


def valid_download_run(run_id):
    """
    Ověří identifikátor běhu
    a existenci vstupního souboru DOI.
    """

    pattern = (
        r"run_\d{4}-\d{2}-\d{2}_"
        r"\d{2}-\d{2}-\d{2}"
    )

    if not re.fullmatch(pattern, run_id):
        abort(404)

    run_directory = RUNS_DIRECTORY / run_id
    doi_csv = run_directory / "doi_only.csv"

    if not doi_csv.is_file():
        abort(404)

    return run_directory, doi_csv

#===========

# Načtení tajného klíče ze souboru .env
secret_key = os.getenv("FLASK_SECRET_KEY")

if not secret_key:
    raise RuntimeError(
        "V souboru .env chybí proměnná FLASK_SECRET_KEY."
    )


# Nastavení tajného klíče aplikace
app.config["SECRET_KEY"] = secret_key

# Relace budou ukládány na straně serveru
app.config["SESSION_TYPE"] = "cachelib"

# Relace nebude trvalá
app.config["SESSION_PERMANENT"] = False

# Nastavení souborového úložiště relací
app.config["SESSION_CACHELIB"] = FileSystemCache(
    cache_dir=str(SESSION_DIRECTORY),
    threshold=500,
)

# Aktivace serverových relací
Session(app)


# Výchozí úplný dotaz ve formátu Web of Science Starter API
DEFAULT_QUERY = 'TS=("machine learning" OR "artificial intelligence") AND TS="healthcare"' 


@app.route("/")
def index():
    """Úvodní stránka s výběrem modulu aplikace."""
    return render_template("index.html")


def get_uploaded_analysis_documents():
    """Načte seznam PDF pouze z aktuální uživatelské relace."""
    batch_id = session.get("analysis_batch_id", "")
    if not re.fullmatch(r"[0-9a-f]{32}", batch_id):
        return []

    manifest = ANALYSIS_DIRECTORY / batch_id / "manifest.json"
    if not manifest.is_file():
        return []

    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        app.logger.warning("Nelze načíst seznam nahraných PDF.")
        return []


def _analysis_task_snapshot(batch_dir):
    with ANALYSIS_TASKS_LOCK:
        data = ANALYSIS_TASKS.get(batch_dir.name)
        return dict(data) if data else None


def _analysis_worker(batch_dir, api_key, question, inclusion, exclusion):
    """Běží mimo HTTP požadavek; heslo zůstává pouze v paměti procesu."""
    from analysis_pipeline import run_pipeline

    def progress(stage, message, done, total):
        with ANALYSIS_TASKS_LOCK:
            task = ANALYSIS_TASKS[batch_dir.name]
            task.update(stage=stage, message=message, done=done, total=total)

    try:
        run_pipeline(batch_dir, api_key, question, inclusion, exclusion, progress)
    except Exception:
        app.logger.exception("Automatická analýza PDF selhala")
        with ANALYSIS_TASKS_LOCK:
            task = ANALYSIS_TASKS[batch_dir.name]
            task.update(status="error", message="Analýza nebyla dokončena. Zkontrolujte terminál a spusťte ji znovu.")
    else:
        with ANALYSIS_TASKS_LOCK:
            task = ANALYSIS_TASKS[batch_dir.name]
            task.update(status="completed", message="Analýza byla dokončena.", stage="complete")


@app.route("/analysis/run", methods=["POST"])
def start_automatic_analysis():
    batch_dir = _active_analysis_batch_dir()
    api_key = _get_openai_key()
    if not api_key:
        session["screening_notice"] = {"ok": False, "message": "Nejprve připojte OpenAI."}
        return redirect(url_for("analysis"), code=303)
    question = request.form.get("research_question", "").strip()
    inclusion = request.form.get("inclusion_criteria", "").strip()
    exclusion = request.form.get("exclusion_criteria", "").strip()
    if not question or len(question) > 2000 or not inclusion or len(inclusion) > 4000 or len(exclusion) > 4000:
        session["screening_notice"] = {"ok": False, "message": "Zadejte výzkumnou otázku a platná kritéria zařazení a vyřazení."}
        return redirect(url_for("analysis"), code=303)
    with ANALYSIS_TASKS_LOCK:
        current = ANALYSIS_TASKS.get(batch_dir.name)
        if current and current["status"] == "running":
            session["screening_notice"] = {"ok": False, "message": "Analýza této sady PDF již probíhá."}
            return redirect(url_for("analysis"), code=303)
        ANALYSIS_TASKS[batch_dir.name] = {"status": "running", "stage": "start", "message": "Příprava analýzy", "done": 0, "total": 1}
    worker = threading.Thread(target=_analysis_worker, args=(batch_dir, api_key, question, inclusion, exclusion), daemon=True)
    worker.start()
    return redirect(url_for("analysis"), code=303)


@app.route("/analysis/run/status")
def automatic_analysis_status():
    batch_dir = _active_analysis_batch_dir()
    task = _analysis_task_snapshot(batch_dir)
    return jsonify(task or {"status": "idle", "message": ""})


@app.route("/analysis", methods=["GET", "POST"])
def analysis():
    """Nahraje vybrané PDF a zobrazí jejich přehled bez analýzy LLM."""
    error = None
    success = request.args.get("uploaded") == "1"

    if request.method == "POST":
        success = False
        files = [f for f in request.files.getlist("pdf_files") if f.filename]
        if not files:
            error = "Vyberte alespoň jeden soubor PDF."
        elif len(files) > MAX_ANALYSIS_FILES:
            error = f"Lze nahrát maximálně {MAX_ANALYSIS_FILES} PDF souborů najednou."
        elif request.content_length and request.content_length > MAX_ANALYSIS_UPLOAD_BYTES:
            error = f"Celková velikost požadavku překračuje {MAX_ANALYSIS_UPLOAD_MB} MB."
        else:
            batch_id = uuid4().hex
            batch_dir = ANALYSIS_DIRECTORY / batch_id
            batch_dir.mkdir(parents=True, exist_ok=False)
            documents = []
            total_bytes = 0

            try:
                for file in files:
                    # Původní jméno používáme jen pro zobrazení, ne pro cestu na disku.
                    original_name = file.filename.replace("\\", "/").split("/")[-1]
                    if not original_name.lower().endswith(".pdf"):
                        raise ValueError(f"Soubor '{original_name}' nemá příponu .pdf.")

                    stored_name = f"{uuid4().hex}.pdf"
                    target = batch_dir / stored_name
                    size = 0
                    with target.open("wb") as destination:
                        first_chunk = True
                        while True:
                            chunk = file.stream.read(1024 * 1024)
                            if not chunk:
                                break
                            if first_chunk:
                                first_chunk = False
                                if not chunk.startswith(b"%PDF-"):
                                    raise ValueError(f"Soubor '{original_name}' není platný PDF (chybí hlavička).")
                            size += len(chunk)
                            total_bytes += len(chunk)
                            if size > MAX_ANALYSIS_FILE_BYTES:
                                raise ValueError(f"Soubor '{original_name}' překračuje limit {MAX_ANALYSIS_FILE_MB} MB.")
                            if total_bytes > MAX_ANALYSIS_UPLOAD_BYTES:
                                raise ValueError(f"Celková velikost PDF překračuje limit {MAX_ANALYSIS_UPLOAD_MB} MB.")
                            destination.write(chunk)
                    if size == 0:
                        raise ValueError(f"Soubor '{original_name}' je prázdný.")
                    documents.append({"name": original_name, "size": size, "stored_name": stored_name})

                (batch_dir / "manifest.json").write_text(
                    json.dumps(documents, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                session["analysis_batch_id"] = batch_id
                # PRG: obnovení stránky nezpůsobí opakované nahrání.
                return redirect(url_for("analysis", uploaded=1), code=303)
            except (OSError, ValueError) as exc:
                shutil.rmtree(batch_dir, ignore_errors=True)
                error = str(exc)

    batch_id = session.get("analysis_batch_id", "")
    batch_dir = ANALYSIS_DIRECTORY / batch_id if re.fullmatch(r"[0-9a-f]{32}", batch_id) else None
    rag_stats = None
    if batch_dir and (batch_dir / "index_info.json").is_file():
        try:
            rag_stats = json.loads((batch_dir / "index_info.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass

    metadata_stats = None
    if batch_dir and (batch_dir / "metadata_stats.json").is_file():
        try:
            metadata_stats = json.loads((batch_dir / "metadata_stats.json").read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass

    screening_settings = {}
    ta_results = []
    full_results = []
    if batch_dir:
        try:
            settings_file = batch_dir / "screening_settings.json"
            if settings_file.is_file():
                screening_settings = json.loads(settings_file.read_text(encoding="utf-8"))
            for filename, target in (("title_abstract_results.json", "ta"), ("fulltext_results.json", "full")):
                path = batch_dir / filename
                if path.is_file():
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if target == "ta":
                        ta_results = loaded
                    else:
                        full_results = loaded
        except (OSError, ValueError):
            app.logger.warning("Nelze načíst výsledky screeningu.")
    docs = get_uploaded_analysis_documents()
    unique = [d for d in docs if d.get("duplicate", {}).get("status") == "unique" and d.get("extraction", {}).get("status") == "ok"]
    ta_count = sum(r.get("decision") in ("include", "exclude", "uncertain") for r in ta_results)
    full_count = sum(r.get("decision") in ("include", "exclude", "uncertain") for r in full_results)
    ta_by_id = {r.get("stored_name"): r for r in ta_results}
    full_total = sum(ta_by_id.get(d["stored_name"], {}).get("decision") in ("include", "uncertain") for d in unique)
    full_by_id = {r.get("stored_name"): r for r in full_results}
    report_preview = []
    for d in docs:
        stored = d.get("stored_name", "")
        ta, ft = ta_by_id.get(stored, {}), full_by_id.get(stored, {})
        duplicate = d.get("duplicate", {}).get("status") == "duplicate"
        report_preview.append({
            "name": d.get("name", ""), "duplicate": duplicate,
            "title_abstract": ta.get("decision", "") if not duplicate else "duplicate",
            "full_text": ft.get("decision", "") if not duplicate else "duplicate",
        })
    screening_counts = {
        "include": sum(r.get("decision") == "include" for r in full_results),
        "exclude": sum(r.get("decision") == "exclude" for r in full_results) + sum(r.get("decision") == "exclude" for r in ta_results),
        "uncertain": sum(r.get("decision") == "uncertain" for r in full_results),
        "error": sum(r.get("decision") == "error" for r in full_results + ta_results),
    }
    return render_template(
        "analysis.html",
        metadata_stats=metadata_stats,
        metadata_notice=session.pop("metadata_notice", None),
        rag_stats=rag_stats,
        analysis_task=_analysis_task_snapshot(batch_dir) if batch_dir else None,
        screening_settings=screening_settings,
        screening_results=full_results,
        ta_results=ta_results,
        screening_completed=full_count,
        ta_completed=ta_count,
        ta_total=len(unique),
        full_total=full_total,
        report_preview=report_preview,
        screening_counts=screening_counts,
        screening_total=full_total,
        screening_notice=session.pop("screening_notice", None),
        openai_connected=bool(_get_openai_key()),
        openai_notice=session.pop("openai_notice", None),
        rag_notice=session.pop("rag_notice", None),
        rag_results=session.pop("rag_results", []),
        error=error,
        success=success,
        documents=get_uploaded_analysis_documents(),
        extracted=request.args.get("extracted") == "1",
        max_files=MAX_ANALYSIS_FILES,
        max_file_mb=MAX_ANALYSIS_FILE_MB,
        max_upload_mb=MAX_ANALYSIS_UPLOAD_MB,
    )


@app.route("/analysis/extract", methods=["POST"])
def extract_analysis_text():
    """Zpracuje nahrané PDF po stránkách bez použití OpenAI API."""
    batch_id = session.get("analysis_batch_id", "")
    if not re.fullmatch(r"[0-9a-f]{32}", batch_id):
        return redirect(url_for("analysis"), code=303)

    batch_dir = ANALYSIS_DIRECTORY / batch_id
    manifest_path = batch_dir / "manifest.json"
    if not manifest_path.is_file():
        abort(404)

    try:
        documents = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(documents, list):
            abort(400)
    except (OSError, ValueError):
        abort(400)

    from pdf_processing import extract_pdf_pages

    for document in documents:
        stored_name = document.get("stored_name", "")
        if not re.fullmatch(r"[0-9a-f]{32}\.pdf", stored_name):
            abort(400)

        pdf_path = batch_dir / stored_name
        output_path = batch_dir / f"{stored_name[:-4]}_pages.json"
        if not pdf_path.is_file():
            document["extraction"] = {
                "status": "error",
                "message": "Soubor PDF nebyl nalezen."
            }
            continue

        try:
            summary = extract_pdf_pages(pdf_path, output_path)
            document["extraction"] = summary
        except (OSError, ValueError, ImportError, RuntimeError) as exc:
            app.logger.warning("Extrahování PDF se nezdařilo: %s", type(exc).__name__)
            document["extraction"] = {
                "status": "error",
                "message": str(exc) if isinstance(exc, ImportError) else "Text se nepodařilo načíst. Soubor může být poškozený nebo chráněný."
            }

    # Atomický zápis přehledu výsledků; původní PDF zůstávají beze změny.
    temp_manifest = batch_dir / "manifest.tmp"
    temp_manifest.write_text(
        json.dumps(documents, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temp_manifest.replace(manifest_path)
    return redirect(url_for("analysis", extracted=1), code=303)


@app.route("/analysis/metadata", methods=["POST"])
def analyze_pdf_metadata():
    """Získá lokální metadata a označí duplicity bez mazání PDF."""
    batch_dir = _active_analysis_batch_dir()
    manifest_path = batch_dir / "manifest.json"
    try:
        from pdf_metadata import detect_metadata_and_duplicates
        docs = get_uploaded_analysis_documents()
        enriched, stats = detect_metadata_and_duplicates(batch_dir, docs)
        tmp_manifest = batch_dir / "manifest.metadata.tmp"
        tmp_manifest.write_text(json.dumps(enriched, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_manifest.replace(manifest_path)
        # Změny v identifikaci studií zneplatňují dřívější výsledky screeningu.
        for old_stage in ("title_abstract_results.json", "fulltext_results.json"):
            (batch_dir / old_stage).unlink(missing_ok=True)
        (batch_dir / "metadata_stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
        session["metadata_notice"] = {"ok": True, "message": f"Kontrola dokončena: {stats['unique']} jedinečných dokumentů, {stats['duplicates']} duplicit."}
    except Exception:
        app.logger.exception("Kontrola metadat a duplicit se nezdařila")
        session["metadata_notice"] = {"ok": False, "message": "Kontrola metadat a duplicit se nezdařila. Zkontrolujte PDF soubory."}
    return redirect(url_for("analysis"), code=303)


def _active_analysis_batch_dir():
    """Omezí práci s indexem na aktuální uživatelskou relaci."""
    batch_id = session.get("analysis_batch_id", "")
    if not re.fullmatch(r"[0-9a-f]{32}", batch_id):
        abort(404)
    batch_dir = ANALYSIS_DIRECTORY / batch_id
    if not (batch_dir / "manifest.json").is_file():
        abort(404)
    return batch_dir


@app.route("/analysis/openai/connect", methods=["POST"])
def connect_openai():
    """Ověří klíč OpenAI a uchová ho pouze v paměti serveru."""
    api_key = request.form.get("openai_api_key", "").strip()
    if not api_key or len(api_key) > 512:
        session["openai_notice"] = {"ok": False, "message": "Zadejte platný OpenAI API klíč."}
        return redirect(url_for("analysis"), code=303)

    try:
        # Drobný testovací požadavek zároveň ověří oprávnění k embeddings.
        from openai import OpenAI, AuthenticationError, PermissionDeniedError, RateLimitError, APIConnectionError, APIStatusError
        client = OpenAI(api_key=api_key, timeout=20.0, max_retries=0)
        client.embeddings.create(model=EMBEDDING_MODEL, input="Connection test")
    except (AuthenticationError, PermissionDeniedError):
        message = "API klíč je neplatný nebo nemá potřebná oprávnění."
    except RateLimitError:
        message = "OpenAI odmítlo požadavek kvůli limitu nebo dostupnému kreditu."
    except APIConnectionError:
        message = "Nelze se připojit k OpenAI. Zkontrolujte internetové připojení."
    except APIStatusError:
        message = "OpenAI momentálně odmítlo ověřovací požadavek. Zkuste to znovu."
    except Exception:
        app.logger.exception("Ověření připojení k OpenAI se nezdařilo (bez výpisu klíče).")
        message = "Ověření připojení k OpenAI se nezdařilo."
    else:
        old_token = session.pop("openai_connection_token", None)
        token = token_urlsafe(32)
        with OPENAI_KEYS_LOCK:
            if old_token:
                OPENAI_KEYS.pop(old_token, None)
            OPENAI_KEYS[token] = api_key
        session["openai_connection_token"] = token
        session["openai_notice"] = {"ok": True, "message": "OpenAI bylo úspěšně připojeno."}
        return redirect(url_for("analysis"), code=303)

    session["openai_notice"] = {"ok": False, "message": message}
    return redirect(url_for("analysis"), code=303)


@app.route("/analysis/openai/disconnect", methods=["POST"])
def disconnect_openai():
    """Zruší připojení OpenAI bez odpojení Web of Science."""
    token = session.pop("openai_connection_token", None)
    if token:
        with OPENAI_KEYS_LOCK:
            OPENAI_KEYS.pop(token, None)
    session["openai_notice"] = {"ok": True, "message": "OpenAI bylo odpojeno."}
    return redirect(url_for("analysis"), code=303)


@app.route("/analysis/index", methods=["POST"])
def index_analysis_documents():
    """Vytvoří embeddings a lokální vyhledávací index."""
    batch_dir = _active_analysis_batch_dir()
    api_key = _get_openai_key()
    if not api_key:
        session["rag_notice"] = {"ok": False, "message": "Nejprve připojte OpenAI API klíč."}
        return redirect(url_for("analysis"), code=303)
    try:
        from rag_indexing import build_vector_index
        documents = get_uploaded_analysis_documents()
        stats = build_vector_index(batch_dir, documents, api_key=api_key)
        session["rag_notice"] = {
            "ok": True,
            "message": f"Index vytvořen: {stats['documents']} dokumentů, {stats['chunks']} úryvků."
        }
    except Exception as exc:
        app.logger.exception("Chyba při vytváření vektorového indexu")
        session["rag_notice"] = {
            "ok": False,
            "message": str(exc) if isinstance(exc, (ValueError, ImportError)) else "Indexování se nezdařilo. Zkontrolujte OpenAI API klíč, kredit a připojení."
        }
    return redirect(url_for("analysis"), code=303)


@app.route("/analysis/semantic-search", methods=["POST"])
def search_analysis_documents():
    """Testovací sémantické vyhledávání nad indexovanými PDF."""
    batch_dir = _active_analysis_batch_dir()
    api_key = _get_openai_key()
    if not api_key:
        session["rag_notice"] = {"ok": False, "message": "Nejprve připojte OpenAI API klíč."}
        return redirect(url_for("analysis"), code=303)
    try:
        from rag_indexing import search_vector_index
        session["rag_results"] = search_vector_index(batch_dir, request.form.get("rag_query", ""), api_key=api_key)
        session["rag_notice"] = {"ok": True, "message": "Nalezené úryvky jsou uvedeny níže."}
    except Exception as exc:
        app.logger.exception("Chyba při sémantickém vyhledávání")
        session["rag_notice"] = {
            "ok": False,
            "message": str(exc) if isinstance(exc, (ValueError, ImportError)) else "Vyhledávání se nezdařilo. Zkontrolujte API připojení."
        }
    return redirect(url_for("analysis"), code=303)


def _screening_request_settings(batch_dir):
    inclusion = request.form.get("inclusion_criteria", "").strip()
    exclusion = request.form.get("exclusion_criteria", "").strip()
    if not inclusion or len(inclusion) > 4000 or len(exclusion) > 4000:
        raise ValueError("Zadejte platná kritéria zařazení a vyřazení.")
    settings = {"inclusion": inclusion, "exclusion": exclusion}
    path = batch_dir / "screening_settings.json"
    old = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    if old != settings:
        # Při změně kritérií nelze míchat staré a nové výsledky.
        for name in ("title_abstract_results.json", "fulltext_results.json"):
            (batch_dir / name).unlink(missing_ok=True)
        path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    return inclusion, exclusion


@app.route("/analysis/screening", methods=["POST"])
def run_analysis_screening():
    """První fáze: title/abstract. Legacy výsledky zůstávají oddělené."""
    batch_dir = _active_analysis_batch_dir()
    api_key = _get_openai_key()
    if not api_key:
        session["screening_notice"] = {"ok": False, "message": "Nejprve připojte OpenAI."}
        return redirect(url_for("analysis"), code=303)
    try:
        documents = get_uploaded_analysis_documents()
        if any("duplicate" not in d or "bibliography" not in d for d in documents):
            raise ValueError("Nejprve proveďte kontrolu metadat a duplicit.")
        inclusion, exclusion = _screening_request_settings(batch_dir)
        from screening import run_title_abstract_batch
        records = run_title_abstract_batch(batch_dir, documents, api_key, inclusion, exclusion)
        completed = sum(r.get("decision") in ("include", "exclude", "uncertain") for r in records)
        eligible = sum(d.get("duplicate", {}).get("status") == "unique" and d.get("extraction", {}).get("status") == "ok" for d in documents)
        session["screening_notice"] = {"ok": True, "message": f"Screening názvu a abstraktu: {completed} z {eligible} studií."}
    except (ValueError, OSError, ImportError) as exc:
        session["screening_notice"] = {"ok": False, "message": str(exc) if isinstance(exc, ValueError) else "Screening názvu a abstraktu se nezdařil."}
    except Exception:
        app.logger.exception("Chyba title/abstract screeningu")
        session["screening_notice"] = {"ok": False, "message": "Screening se nezdařil."}
    return redirect(url_for("analysis"), code=303)


@app.route("/analysis/screening/fulltext", methods=["POST"])
def run_analysis_fulltext_screening():
    """Druhá fáze: pouze include/uncertain z title/abstract."""
    batch_dir = _active_analysis_batch_dir()
    api_key = _get_openai_key()
    if not api_key:
        session["screening_notice"] = {"ok": False, "message": "Nejprve připojte OpenAI."}
        return redirect(url_for("analysis"), code=303)
    try:
        config = batch_dir / "screening_settings.json"
        if not config.is_file():
            raise ValueError("Nejprve spusťte screening názvu a abstraktu.")
        settings = json.loads(config.read_text(encoding="utf-8"))
        from screening import run_fulltext_batch
        records = run_fulltext_batch(batch_dir, get_uploaded_analysis_documents(), api_key, settings["inclusion"], settings.get("exclusion", ""))
        completed = sum(r.get("decision") in ("include", "exclude", "uncertain") for r in records)
        session["screening_notice"] = {"ok": True, "message": f"Posouzení plného textu dokončeno u {completed} studií."}
    except (ValueError, OSError, ImportError) as exc:
        session["screening_notice"] = {"ok": False, "message": str(exc) if isinstance(exc, ValueError) else "Analýza plného textu se nezdařila."}
    except Exception:
        app.logger.exception("Chyba fulltext screeningu")
        session["screening_notice"] = {"ok": False, "message": "Analýza plného textu se nezdařila."}
    return redirect(url_for("analysis"), code=303)


@app.route("/analysis/screening/export", methods=["GET"])
def export_analysis_screening():
    """Stáhne výsledky aktivní relace ve třech CSV souborech v ZIP archivu."""
    batch_dir = _active_analysis_batch_dir()
    from screening_export import export_screening_zip
    try:
        archive = export_screening_zip(batch_dir)
    except (OSError, ValueError, KeyError, TypeError):
        abort(404)
    return send_file(
        archive,
        mimetype="application/zip",
        as_attachment=True,
        download_name="vysledky_analyzy.zip",
    )


@app.route("/connect", methods=["GET", "POST"])
def connect():
    """
    Zobrazí formulář pro připojení k Web of Science
    a ověří zadaný API klíč.
    """

    error = None

    if request.method == "POST":
        # Získání API klíče z formuláře
        api_key = request.form.get("api_key", "").strip()

        # Ověření připojení
        success, connection_error = check_wos_connection(api_key)

        if success:
            # Obnovení WoS klíče bez zásahu do připojení OpenAI.
            session.pop("wos_api_key", None)

            # Uložení API klíče do serverové relace
            session["wos_api_key"] = api_key

            return redirect(url_for("search"))

        error = connection_error

    return render_template(
        "connect.html",
        error=error,
    )


@app.route("/search", methods=["GET", "POST"])
def search():
    """
    Zobrazí vyhledávací formulář a zpracuje vyhledávání DOI.
    """

    # Uživatel musí být nejprve připojen k Web of Science
    if not session.get("wos_api_key"):
        return redirect(url_for("connect"))

    result = None
    error = None

    # Výchozí hodnoty formuláře
    form_values = {
        "query": DEFAULT_QUERY,
        "start_page": 1,
        "end_page": 5,
        "limit": 50,
    }

    if request.method == "POST":
        # Načtení hodnot z HTML formuláře
        query_text = request.form.get("query", "")
        start_page_text = request.form.get("start_page", "1")
        end_page_text = request.form.get("end_page", "5")
        limit_text = request.form.get("limit", "50")

        # Zachování hodnot ve formuláři po odeslání
        form_values = {
            "query": query_text,
            "start_page": start_page_text,
            "end_page": end_page_text,
            "limit": limit_text,
        }

        try:
            # Převod textových hodnot na celá čísla
            start_page = int(start_page_text)
            end_page = int(end_page_text)
            limit = int(limit_text)

            # Spuštění vyhledávání ve Web of Science
            result = search_dois(
                api_key=session["wos_api_key"],
                query=query_text,
                start_page=start_page,
                end_page=end_page,
                limit=limit,
                output_root=RUNS_DIRECTORY,
            )

        except ValueError:
            error = (
                "Počáteční stránka, konečná stránka "
                "a počet záznamů musí být celá čísla."
            )

        except WosSearchError as search_error:
            error = str(search_error)

        except Exception as unexpected_error:
            error = (
                "Při zpracování požadavku došlo "
                f"k neočekávané chybě: {unexpected_error}"
            )

    return render_template(
        "search.html",
        result=result,
        error=error,
        form_values=form_values,
    )


@app.route("/download/<run_id>")
def download_csv(run_id):
    """
    Umožní stažení CSV souboru vybraného vyhledávání.
    """

    # Stažení je dostupné pouze připojenému uživateli
    if not session.get("wos_api_key"):
        return redirect(url_for("connect"))

    # Kontrola formátu identifikátoru vyhledávání
    run_id_pattern = r"run_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}"

    if not re.fullmatch(run_id_pattern, run_id):
        abort(404)

    run_directory = RUNS_DIRECTORY / run_id
    csv_path = run_directory / "doi_only.csv"

    # Kontrola existence výsledného souboru
    if not csv_path.is_file():
        abort(404)

    return send_from_directory(
        directory=str(run_directory),
        path="doi_only.csv",
        as_attachment=True,
        download_name=f"{run_id}_doi.csv",
    )

@app.route("/download-pdfs/<run_id>", methods=["POST"])
def download_full_texts(run_id):
    """
    Spustí stahování PDF na pozadí.
    """

    global ACTIVE_DOWNLOAD_RUN_ID

    if not session.get("wos_api_key"):
        return redirect(url_for("connect"))

    run_directory, doi_csv = valid_download_run(run_id)

    rules_file = (
        BASE_DIR / "config" / "site_rules.json"
    )

    if not rules_file.is_file():
        return render_template(
            "download_result.html",
            summary=None,
            error="Konfigurační soubor nebyl nalezen.",
            run_id=run_id,
        )

    with DOWNLOAD_TASKS_LOCK:

        current = DOWNLOAD_TASKS.get(run_id)

        if current and current["status"] in (
            "queued",
            "running",
            "stopping",
        ):
            return redirect(
                url_for("download_progress", run_id=run_id),
                code=303,
            )

        if ACTIVE_DOWNLOAD_RUN_ID is not None:
            return render_template(
                "download_result.html",
                summary=None,
                error="Jiné stahování právě probíhá.",
                run_id=run_id,
            ), 409

        total_dois = len(
            read_dois_from_csv(str(doi_csv))
        )

        DOWNLOAD_TASKS[run_id] = {
            "status": "queued",
            "total": total_dois,
            "processed": 0,
            "downloaded": 0,
            "failed": 0,
            "error_counts": {},
            "summary": None,
            "error": None,
            "stop_event": threading.Event(),
        }

        ACTIVE_DOWNLOAD_RUN_ID = run_id

    worker = threading.Thread(
        target=run_pdf_download_in_background,
        args=(
            run_id,
            doi_csv,
            run_directory,
            rules_file,
        ),
        daemon=True,
    )

    worker.start()

    return redirect(
        url_for("download_progress", run_id=run_id),
        code=303,
    )


@app.route("/download-progress/<run_id>")
def download_progress(run_id):

    if not session.get("wos_api_key"):
        return redirect(url_for("connect"))

    valid_download_run(run_id)

    with DOWNLOAD_TASKS_LOCK:
        if run_id not in DOWNLOAD_TASKS:
            abort(404)

    return render_template(
        "download_progress.html",
        run_id=run_id,
    )


@app.route("/download-status/<run_id>")
def download_status(run_id):

    if not session.get("wos_api_key"):
        abort(403)

    valid_download_run(run_id)

    with DOWNLOAD_TASKS_LOCK:
        task = DOWNLOAD_TASKS.get(run_id)

        if task is None:
            abort(404)

        return jsonify({
            "status": task["status"],
            "total": task["total"],
            "processed": task["processed"],
            "downloaded": task["downloaded"],
            "failed": task["failed"],
            "error": task["error"],
        })


@app.route("/stop-download/<run_id>", methods=["POST"])
def stop_download(run_id):

    if not session.get("wos_api_key"):
        abort(403)

    valid_download_run(run_id)

    with DOWNLOAD_TASKS_LOCK:
        task = DOWNLOAD_TASKS.get(run_id)

        if task is None:
            abort(404)

        if task["status"] in (
            "queued",
            "running",
            "stopping",
        ):
            task["stop_event"].set()
            task["status"] = "stopping"

        return jsonify({
            "status": task["status"],
        })


@app.route("/download-summary/<run_id>")
def download_summary(run_id):

    if not session.get("wos_api_key"):
        return redirect(url_for("connect"))

    valid_download_run(run_id)

    with DOWNLOAD_TASKS_LOCK:
        task = DOWNLOAD_TASKS.get(run_id)

        if (
            task is None
            or task["status"] not in ("completed", "stopped")
        ):
            abort(404)

        summary = dict(task["summary"])

    return render_template(
        "download_result.html",
        summary=summary,
        error=None,
        run_id=run_id,
    )


@app.route("/analysis/import-download/<run_id>", methods=["POST"])
def import_downloaded_pdfs(run_id):
    """Předá stažená PDF do samostatné dávky analýzy."""
    if not session.get("wos_api_key"):
        return redirect(url_for("connect"))

    run_directory, _ = valid_download_run(run_id)
    with DOWNLOAD_TASKS_LOCK:
        task = DOWNLOAD_TASKS.get(run_id)
        if not task or task["status"] not in ("completed", "stopped"):
            abort(409)
        summary = dict(task["summary"])

    # Nepřepínáme aktivní dávku během probíhající analýzy.
    with ANALYSIS_TASKS_LOCK:
        active = ANALYSIS_TASKS.get(session.get("analysis_batch_id", ""))
        if active and active["status"] == "running":
            return render_template("download_result.html", summary=summary,
                                   error="Nejprve dokončete probíhající analýzu.", run_id=run_id), 409

    pdf_directory = run_directory / "pdf"
    batch_id = uuid4().hex
    batch_dir = ANALYSIS_DIRECTORY / batch_id
    try:
        files = sorted(path for path in pdf_directory.rglob("*")
                       if path.is_file() and not path.is_symlink()
                       and path.suffix.lower() == ".pdf"
                       and path.resolve().is_relative_to(pdf_directory.resolve()))
        if not files:
            raise ValueError("Nejsou k dispozici žádné stažené PDF soubory.")
        if len(files) > MAX_ANALYSIS_FILES:
            raise ValueError(f"Lze analyzovat maximálně {MAX_ANALYSIS_FILES} PDF souborů najednou.")
        batch_dir.mkdir(parents=True, exist_ok=False)
        documents = []
        total_bytes = 0
        for source in files:
            stored_name = f"{uuid4().hex}.pdf"
            size = 0
            with source.open("rb") as stream, (batch_dir / stored_name).open("wb") as destination:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    if size == 0 and not chunk.startswith(b"%PDF-"):
                        raise ValueError(f"Soubor '{source.name}' není platný PDF (chybí hlavička).")
                    size += len(chunk)
                    total_bytes += len(chunk)
                    if size > MAX_ANALYSIS_FILE_BYTES:
                        raise ValueError(f"Soubor '{source.name}' překračuje limit {MAX_ANALYSIS_FILE_MB} MB.")
                    if total_bytes > MAX_ANALYSIS_UPLOAD_BYTES:
                        raise ValueError(f"Celková velikost PDF překračuje limit {MAX_ANALYSIS_UPLOAD_MB} MB.")
                    destination.write(chunk)
            if size == 0:
                raise ValueError(f"Soubor '{source.name}' je prázdný.")
            documents.append({"name": source.name, "size": size, "stored_name": stored_name})

        (batch_dir / "manifest.json").write_text(
            json.dumps(documents, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except (OSError, ValueError) as exc:
        shutil.rmtree(batch_dir, ignore_errors=True)
        app.logger.warning("Import stažených PDF se nezdařil: %s", type(exc).__name__)
        message = str(exc) if isinstance(exc, ValueError) else "Stažené PDF se nepodařilo předat k analýze."
        return render_template("download_result.html", summary=summary,
                               error=message, run_id=run_id), 400

    session["analysis_batch_id"] = batch_id
    return redirect(url_for("analysis", uploaded=1), code=303)


@app.route("/download-results/<run_id>")
def download_results_zip(run_id):
    """
    Vytvoří ZIP archiv s výsledky vyhledávání
    a odešle jej uživateli ke stažení.
    """

    # Kontrola, zda je uživatel připojen k Web of Science
    if not session.get("wos_api_key"):
        return redirect(url_for("connect"))

    # Kontrola formátu identifikátoru vyhledávání
    run_id_pattern = (
        r"run_\d{4}-\d{2}-\d{2}_"
        r"\d{2}-\d{2}-\d{2}"
    )

    if not re.fullmatch(run_id_pattern, run_id):
        abort(404)

    # Složka konkrétního vyhledávání
    run_directory = RUNS_DIRECTORY / run_id

    if not run_directory.is_dir():
        abort(404)

    # Cesta k výslednému ZIP archivu
    zip_path = run_directory / f"{run_id}_results.zip"

    # Soubory a složky, které mají být vloženy do archivu
    doi_csv = run_directory / "doi_only.csv"
    pdf_directory = run_directory / "pdf"
    reports_directory = run_directory / "reports"

    # Vytvoření nebo přepsání ZIP archivu
    with zipfile.ZipFile(
        zip_path,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
    ) as zip_file:

        # Přidání CSV souboru s DOI
        if doi_csv.is_file():
            zip_file.write(
                doi_csv,
                arcname="doi_only.csv",
            )

        # Přidání všech stažených PDF souborů
        if pdf_directory.is_dir():
            for file_path in pdf_directory.rglob("*"):
                if file_path.is_file():
                    relative_path = file_path.relative_to(
                        run_directory
                    )

                    zip_file.write(
                        file_path,
                        arcname=str(relative_path),
                    )

        # Přidání reportů o stahování
        if reports_directory.is_dir():
            for file_path in reports_directory.rglob("*"):
                if file_path.is_file():
                    relative_path = file_path.relative_to(
                        run_directory
                    )

                    zip_file.write(
                        file_path,
                        arcname=str(relative_path),
                    )

    # Odeslání ZIP archivu do prohlížeče
    return send_file(
        zip_path,
        as_attachment=True,
        download_name=f"{run_id}_results.zip",
        mimetype="application/zip",
    )
    

@app.route("/disconnect", methods=["POST"])
def disconnect():
    """
    Ukončí připojení k Web of Science.
    """

    # Odpojení WoS neovlivní připojení OpenAI.
    session.pop("wos_api_key", None)

    return redirect(url_for("connect"))


# Spuštění aplikace při přímém spuštění souboru
if __name__ == "__main__":
    app.run(debug=True)