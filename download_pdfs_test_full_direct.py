import csv
import json
import os
import re
import time
import shutil
import threading
from datetime import datetime
from urllib.parse import urlparse, urljoin

import requests
from lxml import html


# =========================
# CESTY A KONFIGURACE BĚHU
# =========================

# Výchozí cesta ke konfiguračnímu souboru s pravidly vydavatelů
RULES_FILE = "config/site_rules.json"

# Následující cesty se nastaví pro konkrétní vyhledávání
# při volání funkce download_pdfs_for_run().
DOI_CSV = ""
RUN_DIR = ""
PDF_DIR = ""
REPORT_DIR = ""
DEBUG_DIR = ""
REPORT_FILE = ""
ERROR_REPORT_FILE = ""
DOI_INPUT_COPY = ""

# Zámek zabraňuje tomu, aby dvě stahování současně
# přepisovala globální cesty v tomto modulu.
DOWNLOAD_LOCK = threading.Lock()


# =========================
# NASTAVENÍ HTTP
# =========================

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "application/pdf,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


# =========================
# ZÁKLADNÍ POMOCNÉ FUNKCE
# =========================

def configure_download_run(
    doi_csv: str,
    run_dir: str,
    rules_file: str = "config/site_rules.json",
):
    """
    Nastaví cesty pro jedno konkrétní vyhledávání.

    Soubor DOI, stažené PDF soubory i reporty zůstanou
    ve stejné složce results/runs/<run_id>.
    """

    global DOI_CSV
    global RULES_FILE
    global RUN_DIR
    global PDF_DIR
    global REPORT_DIR
    global DEBUG_DIR
    global REPORT_FILE
    global ERROR_REPORT_FILE
    global DOI_INPUT_COPY

    DOI_CSV = os.path.abspath(doi_csv)
    RULES_FILE = os.path.abspath(rules_file)
    RUN_DIR = os.path.abspath(run_dir)

    PDF_DIR = os.path.join(RUN_DIR, "pdf")
    REPORT_DIR = os.path.join(RUN_DIR, "reports")
    DEBUG_DIR = os.path.join(RUN_DIR, "debug")

    REPORT_FILE = os.path.join(
        REPORT_DIR,
        "download_report.csv",
    )

    ERROR_REPORT_FILE = os.path.join(
        REPORT_DIR,
        "download_errors.csv",
    )

    DOI_INPUT_COPY = os.path.join(
        RUN_DIR,
        "doi_input.csv",
    )


def ensure_dirs():
    """
    Vytvoří složky potřebné pro aktuální stahování.
    """

    os.makedirs(RUN_DIR, exist_ok=True)
    os.makedirs(PDF_DIR, exist_ok=True)
    os.makedirs(REPORT_DIR, exist_ok=True)
    os.makedirs(DEBUG_DIR, exist_ok=True)

    if not os.path.isfile(DOI_CSV):
        raise FileNotFoundError(
            f"Soubor s DOI nebyl nalezen: {DOI_CSV}"
        )

    if not os.path.isfile(RULES_FILE):
        raise FileNotFoundError(
            f"Soubor s pravidly nebyl nalezen: {RULES_FILE}"
        )

    # Uložení kopie vstupního seznamu DOI do složky běhu
    if os.path.abspath(DOI_CSV) != os.path.abspath(DOI_INPUT_COPY):
        shutil.copy2(DOI_CSV, DOI_INPUT_COPY)


def load_rules():
    """
    Načte pravidla vydavatelů ze souboru JSON.
    """

    with open(RULES_FILE, "r", encoding="utf-8") as file:
        return json.load(file)


def normalize_doi(doi: str) -> str:
    doi = doi.strip()
    doi = doi.replace("https://doi.org/", "")
    doi = doi.replace("http://doi.org/", "")
    doi = doi.replace("doi:", "")
    return doi.strip()


def read_dois_from_csv(csv_path: str):
    dois = []

    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)

        for row in reader:
            doi = row.get("doi", "").strip()

            if doi:
                dois.append(normalize_doi(doi))

    return dois


def safe_filename_from_doi(doi: str) -> str:
    """
    Vytvoří bezpečný název PDF souboru z hodnoty DOI.
    """

    safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", doi)
    return f"{safe_name}.pdf"


def save_debug_html(
    content: bytes,
    doi: str,
    label: str,
) -> str:
    """
    Uloží HTML odpověď pro pozdější kontrolu chyby.
    """

    safe_doi = re.sub(r"[^a-zA-Z0-9._-]+", "_", doi)
    safe_label = re.sub(r"[^a-zA-Z0-9._-]+", "_", label)

    filename = f"{safe_doi}_{safe_label}.html"
    file_path = os.path.join(DEBUG_DIR, filename)

    with open(file_path, "wb") as file:
        file.write(content)

    return file_path


def resolve_doi(session: requests.Session, doi: str) -> str:
    """
    Získá cílovou adresu článku z přesměrování DOI,
    ale neotevírá samotnou stránku vydavatele.

    Díky tomu lze určit cílový web i v případě,
    že vydavatel vrací stav 403 nebo stránku CAPTCHA.
    """

    current_url = f"https://doi.org/{doi}"

    resolver_domains = {
        "doi.org",
        "dx.doi.org",
    }

    for _ in range(10):
        response = session.get(
            current_url,
            headers=HEADERS,
            allow_redirects=False,
            timeout=30
        )

        print("DOI resolver URL:", current_url)
        print("DOI resolver status:", response.status_code)

        if response.status_code in {301, 302, 303, 307, 308}:
            location = response.headers.get("Location")

            if not location:
                raise requests.exceptions.RequestException(
                    "DOI resolver returned redirect "
                    "without Location header"
                )

            next_url = urljoin(current_url, location)

            print("DOI redirect location:", next_url)

            current_domain = get_domain(current_url)
            next_domain = get_domain(next_url)

            # DOI přesměrovalo požadavek na web vydavatele.
            # Samotný web vydavatele v tomto kroku neotevíráme.
            if (
                current_domain in resolver_domains
                and next_domain not in resolver_domains
            ):
                return next_url

            current_url = next_url
            continue

        response.raise_for_status()
        return response.url

    raise requests.exceptions.TooManyRedirects(
        f"Too many redirects while resolving DOI: {doi}"
    )

def get_domain(url: str) -> str:
    """
    Získá doménu z adresy URL pro následné porovnání
    se známými doménami v souboru site_rules.json.
    """
    return urlparse(url).netloc.lower().replace("www.", "")


def extract_pii_from_url(url: str) -> str:
    """
    Získá identifikátor PII z odkazu vydavatelství Elsevier.

    Příklad:
    https://linkinghub.elsevier.com/retrieve/pii/S1876201826000961

    Výsledek:
    S1876201826000961
    """
    match = re.search(r"/pii/([^/?#]+)", url)

    if match:
        return match.group(1)

    return ""


def find_rule_for_doi_and_domain(doi: str, domain: str, rules: dict):
    """
    Vyhledá pravidlo pro stažení PDF podle domény.
    """
    for rule_id, rule in rules.items():
        domains = rule.get("domains", [])

        if domain in domains:
            return rule_id, rule

    return None, None


# =========================
# VYTVÁŘENÍ REPORTŮ
# =========================

def append_row_to_csv(file_path: str, row: dict, fieldnames: list):
    file_exists = os.path.exists(file_path)

    with open(file_path, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)

        if not file_exists:
            writer.writeheader()

        writer.writerow(row)


def save_report_row(row: dict):
    fieldnames = [
        "timestamp",
        "doi",
        "status",
        "error_code",
        "error_message",
        "rule_id",
        "final_url",
        "domain",
        "page_url",
        "pdf_url",
        "file_path",
    ]

    append_row_to_csv(REPORT_FILE, row, fieldnames)

    if row.get("status") != "DOWNLOADED":
        append_row_to_csv(ERROR_REPORT_FILE, row, fieldnames)


def make_report_row(
    doi,
    status,
    error_code="",
    error_message="",
    rule_id="",
    final_url="",
    domain="",
    page_url="",
    pdf_url="",
    file_path=""
):
    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "doi": doi,
        "status": status,
        "error_code": error_code,
        "error_message": error_message,
        "rule_id": rule_id,
        "final_url": final_url,
        "domain": domain,
        "page_url": page_url,
        "pdf_url": pdf_url,
        "file_path": file_path,
    }


# =========================
# KONTROLA A STAŽENÍ PDF
# =========================

def is_pdf_response(response: requests.Response) -> bool:
    """
    Zkontroluje, zda web skutečně vrátil soubor PDF.
    """
    content_type = response.headers.get("Content-Type", "").lower()

    if "application/pdf" in content_type:
        return True

    if response.content.startswith(b"%PDF"):
        return True

    return False


def download_pdf_from_url(
    session: requests.Session,
    pdf_url: str,
    doi: str,
    referer_url: str = "",
    use_default_headers: bool = False
):
    """
    Stáhne PDF z nalezeného odkazu a ověří,
    že server skutečně vrátil PDF, nikoli stránku HTML.
    """
    if use_default_headers:
        response = requests.get(
            pdf_url,
            allow_redirects=True,
            timeout=60
        )
    else:
        headers = HEADERS.copy()
        headers["Accept"] = "application/pdf,*/*"

        if referer_url:
            headers["Referer"] = referer_url

        response = session.get(
            pdf_url,
            headers=headers,
            allow_redirects=True,
            timeout=60
        )

    print("PDF request URL:", pdf_url)
    print("PDF final URL:", response.url)
    print("PDF status:", response.status_code)
    print("PDF Content-Type:", response.headers.get("Content-Type"))

    if response.status_code != 200:
        return {
            "success": False,
            "error_code": f"HTTP_{response.status_code}",
            "error_message": f"PDF request returned HTTP {response.status_code}",
            "file_path": "",
        }

    if not is_pdf_response(response):
        debug_path = save_debug_html(response.content, doi, "not_pdf_response")

        return {
            "success": False,
            "error_code": "CONTENT_NOT_PDF",
            "error_message": f"Response is not PDF. Debug saved to {debug_path}",
            "file_path": "",
        }

    filename = safe_filename_from_doi(doi)
    file_path = os.path.join(PDF_DIR, filename)

    with open(file_path, "wb") as f:
        f.write(response.content)

    return {
        "success": True,
        "error_code": "",
        "error_message": "",
        "file_path": file_path,
    }


# =========================
# STRATEGIE XPATH
# =========================

def is_captcha_response(response: requests.Response) -> bool:
    """
    Zkontroluje, zda web místo článku nevrátil stránku CAPTCHA
    nebo jinou bezpečnostní kontrolu.
    """
    content = response.text.lower()

    captcha_markers = [
        "client challenge",
        "are you a robot",
        "confirm you are a human",
        "performing security verification",
        "verify you are not a bot",
        "cf-turnstile-response",
        "just a moment",
    ]

    return any(marker in content for marker in captcha_markers)


def find_pdf_url_by_xpath(
    session: requests.Session,
    doi: str,
    page_url: str,
    pdf_link_xpath: str,
    fallback_pdf_link_xpath: str = None,
    use_default_headers: bool = False
):
    """
    Otevře stránku článku, zkontroluje výskyt CAPTCHA,
    vyhledá odkaz na PDF pomocí hlavního nebo záložního XPath
    a vrátí úplnou adresu URL souboru PDF.
    """
    if use_default_headers:
        response = requests.get(
            page_url,
            allow_redirects=True,
            timeout=30
        )
    else:
        response = session.get(
            page_url,
            headers=HEADERS,
            allow_redirects=True,
            timeout=30
        )

    print("XPath page URL:", response.url)
    print("XPath page status:", response.status_code)
    print("XPath response size:", len(response.content))
    print("XPath response title:", html.fromstring(response.content).xpath("//title/text()")[:1])
    print("XPath response preview:", repr(response.text[:300]))
    print("XPath response domain:", get_domain(response.url))
    print(
        "XPath page Content-Type:",
        response.headers.get("Content-Type")
    )

    # Stránka CAPTCHA může být vrácena i se stavem HTTP 200.
    if is_captcha_response(response):
        return {
            "success": False,
            "pdf_url": "",
            "error_code": "CAPTCHA_REQUIRED",
            "error_message": (
                "The publisher returned a CAPTCHA "
                "or security verification page."
            ),
        }

    # Kontrola stavového kódu HTTP
    if response.status_code == 403:
        response_text = response.text.lower()

        captcha_markers = [
            "are you a robot",
            "confirm you are a human",
            "verify you are human",
            "verify you are not a bot",
            "security verification",
            "cf-turnstile",
            "challenges.cloudflare.com",
            "captcha",
        ]

        captcha_detected = any(
            marker in response_text
            for marker in captcha_markers
        )

        if captcha_detected:
            return {
                "success": False,
                "pdf_url": "",
                "error_code": "CAPTCHA_REQUIRED",
                "error_message": (
                    "The publisher returned HTTP 403 "
                    "with a CAPTCHA or security verification page."
                ),
            }

        return {
            "success": False,
            "pdf_url": "",
            "error_code": "ACCESS_FORBIDDEN_403",
            "error_message": (
                "The publisher blocked automated access "
                "before XPath could be executed."
            ),
        }

    # Někteří vydavatelé používají AWS WAF k ověřování požadavků.
    # Odpověď může mít stav HTTP 202, ale obsahovat bezpečnostní
    # stránku namísto skutečného obsahu článku.
    if (
        response.status_code == 202
        and "awswaf" in response.text.lower()
    ):
        return {
            "success": False,
            "pdf_url": "",
            "error_code": "PUBLISHER_SECURITY_CHECK",
            "error_message": (
                "Publisher returned HTTP 202 with "
                "an AWS WAF security challenge page."
            ),
        }

    if response.status_code != 200:
        return {
            "success": False,
            "pdf_url": "",
            "error_code": f"HTTP_{response.status_code}",
            "error_message": (
                f"Page request returned HTTP "
                f"{response.status_code}"
            ),
        }

    # Zadaná adresa někdy vrací přímo soubor PDF.
    if is_pdf_response(response):
        return {
            "success": True,
            "pdf_url": response.url,
            "error_code": "",
            "error_message": "",
        }

    # Zpracování dokumentu HTML
    try:
        tree = html.fromstring(response.content)

    except Exception as e:
        return {
            "success": False,
            "pdf_url": "",
            "error_code": "HTML_PARSE_ERROR",
            "error_message": (
                f"Could not parse page HTML: {e}"
            ),
        }

    # Hlavní výraz XPath
    try:
        elements = tree.xpath(pdf_link_xpath)

    except Exception as e:
        return {
            "success": False,
            "pdf_url": "",
            "error_code": "INVALID_XPATH",
            "error_message": (
                f"Main XPath is invalid: {e}"
            ),
        }

    # Záložní výraz XPath
    if not elements and fallback_pdf_link_xpath:
        print(
            "Main XPath did not find PDF link. "
            "Trying fallback XPath."
        )

        try:
            elements = tree.xpath(
                fallback_pdf_link_xpath
            )

        except Exception as e:
            return {
                "success": False,
                "pdf_url": "",
                "error_code": "INVALID_FALLBACK_XPATH",
                "error_message": (
                    f"Fallback XPath is invalid: {e}"
                ),
            }

    # Odkaz nebyl nalezen.
    if not elements:
        return {
            "success": False,
            "pdf_url": "",
            "error_code": "PDF_LINK_NOT_FOUND",
            "error_message": (
                "PDF link was not found by the main "
                "or fallback XPath."
            ),
        }

    pdf_element = elements[0]

    # XPath může vrátit prvek <a>
    # nebo přímo hodnotu atributu href.
    if isinstance(pdf_element, str):
        href = pdf_element.strip()
    else:
        href = pdf_element.get("href")

    if not href:
        return {
            "success": False,
            "pdf_url": "",
            "error_code": "PDF_HREF_EMPTY",
            "error_message": (
                "PDF element was found, but href is empty. "
                "XPath must point to the <a> element, "
                "not to a nested <span>."
            ),
        }

    pdf_url = urljoin(
        response.url,
        href
    )

    return {
        "success": True,
        "pdf_url": pdf_url,
        "error_code": "",
        "error_message": "",
    }


# =========================
# ZPRACOVÁNÍ JEDNOHO DOI
# =========================

def find_pdf_url_by_xpath_chain(
    session: requests.Session,
    doi: str,
    page_url: str,
    intermediate_link_xpath: str,
    pdf_link_xpath: str,
    fallback_pdf_link_xpath: str = None
):
    """
    Dvoufázové vyhledání souboru PDF:

    1. Otevře stránku článku.
    2. Najde odkaz na mezilehlý prohlížeč PDF.
    3. Otevře stránku prohlížeče.
    4. Najde na ní skutečný odkaz ke stažení PDF.
    """

    # =====================================================
    # KROK 1. Otevření stránky článku
    # =====================================================

    first_response = session.get(
        page_url,
        headers=HEADERS,
        allow_redirects=True,
        timeout=30
    )

    print("Chain article page URL:", first_response.url)
    print("Chain article page status:", first_response.status_code)
    print(
        "Chain article page Content-Type:",
        first_response.headers.get("Content-Type")
    )

    if is_captcha_response(first_response):
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": "",
            "error_code": "CAPTCHA_REQUIRED",
            "error_message": (
                "The publisher returned a CAPTCHA "
                "on the article page."
            ),
        }

    if first_response.status_code == 403:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": "",
            "error_code": "ACCESS_FORBIDDEN_403",
            "error_message": (
                "The publisher blocked access "
                "to the article page."
            ),
        }

    if first_response.status_code != 200:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": "",
            "error_code": f"HTTP_{first_response.status_code}",
            "error_message": (
                "Article page returned HTTP "
                f"{first_response.status_code}"
            ),
        }

    try:
        first_tree = html.fromstring(first_response.content)
    except Exception as e:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": "",
            "error_code": "HTML_PARSE_ERROR",
            "error_message": (
                f"Could not parse article page HTML: {e}"
            ),
        }

    try:
        intermediate_elements = first_tree.xpath(
            intermediate_link_xpath
        )
    except Exception as e:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": "",
            "error_code": "INVALID_INTERMEDIATE_XPATH",
            "error_message": (
                f"Intermediate XPath is invalid: {e}"
            ),
        }

    if not intermediate_elements:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": "",
            "error_code": "INTERMEDIATE_LINK_NOT_FOUND",
            "error_message": (
                "The link to the PDF viewer was not found "
                "on the article page."
            ),
        }

    intermediate_element = intermediate_elements[0]

    if isinstance(intermediate_element, str):
        intermediate_href = intermediate_element.strip()
    else:
        intermediate_href = intermediate_element.get("href")

    if not intermediate_href:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": "",
            "error_code": "INTERMEDIATE_HREF_EMPTY",
            "error_message": (
                "The intermediate element was found, "
                "but its href is empty."
            ),
        }

    intermediate_url = urljoin(
        first_response.url,
        intermediate_href
    )

    print("Intermediate viewer URL:", intermediate_url)

    # =====================================================
    # KROK 2. Otevření prohlížeče PDF
    # =====================================================

    second_response = session.get(
        intermediate_url,
        headers=HEADERS,
        allow_redirects=True,
        timeout=30
    )

    print("Chain viewer page URL:", second_response.url)
    print("Chain viewer page status:", second_response.status_code)
    print(
        "Chain viewer page Content-Type:",
        second_response.headers.get("Content-Type")
    )

    if is_captcha_response(second_response):
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": intermediate_url,
            "error_code": "CAPTCHA_REQUIRED",
            "error_message": (
                "The publisher returned a CAPTCHA "
                "on the PDF viewer page."
            ),
        }

    if second_response.status_code == 403:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": intermediate_url,
            "error_code": "ACCESS_FORBIDDEN_403",
            "error_message": (
                "The publisher blocked access "
                "to the PDF viewer page."
            ),
        }

    if second_response.status_code != 200:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": intermediate_url,
            "error_code": f"HTTP_{second_response.status_code}",
            "error_message": (
                "PDF viewer page returned HTTP "
                f"{second_response.status_code}"
            ),
        }

    # Mezilehlý odkaz někdy vrací přímo soubor PDF.
    if is_pdf_response(second_response):
        return {
            "success": True,
            "pdf_url": second_response.url,
            "intermediate_url": intermediate_url,
            "error_code": "",
            "error_message": "",
        }

    try:
        second_tree = html.fromstring(second_response.content)
    except Exception as e:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": intermediate_url,
            "error_code": "HTML_PARSE_ERROR",
            "error_message": (
                f"Could not parse PDF viewer HTML: {e}"
            ),
        }

    # =====================================================
    # KROK 3. Vyhledání skutečného odkazu ke stažení
    # =====================================================

    try:
        pdf_elements = second_tree.xpath(pdf_link_xpath)
    except Exception as e:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": intermediate_url,
            "error_code": "INVALID_XPATH",
            "error_message": (
                f"PDF XPath is invalid: {e}"
            ),
        }

    if not pdf_elements and fallback_pdf_link_xpath:
        print(
            "Main PDF XPath did not find the download link. "
            "Trying fallback XPath."
        )

        try:
            pdf_elements = second_tree.xpath(
                fallback_pdf_link_xpath
            )
        except Exception as e:
            return {
                "success": False,
                "pdf_url": "",
                "intermediate_url": intermediate_url,
                "error_code": "INVALID_FALLBACK_XPATH",
                "error_message": (
                    f"Fallback PDF XPath is invalid: {e}"
                ),
            }

    if not pdf_elements:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": intermediate_url,
            "error_code": "PDF_LINK_NOT_FOUND",
            "error_message": (
                "The final PDF download link was not found "
                "on the viewer page."
            ),
        }

    pdf_element = pdf_elements[0]

    if isinstance(pdf_element, str):
        pdf_href = pdf_element.strip()
    else:
        pdf_href = pdf_element.get("href")

    if not pdf_href:
        return {
            "success": False,
            "pdf_url": "",
            "intermediate_url": intermediate_url,
            "error_code": "PDF_HREF_EMPTY",
            "error_message": (
                "The PDF download element was found, "
                "but its href is empty. XPath must point "
                "to the <a> element."
            ),
        }

    pdf_url = urljoin(
        second_response.url,
        pdf_href
    )

    return {
        "success": True,
        "pdf_url": pdf_url,
        "intermediate_url": intermediate_url,
        "error_code": "",
        "error_message": "",
    }

def process_one_doi(doi: str, rules: dict):
    """
    Zpracuje jeden identifikátor DOI.

    Podporované strategie:

    1. xpath_href
       Stránka článku -> XPath -> URL souboru PDF -> stažení.

    2. xpath_chain
       Stránka článku -> mezilehlý odkaz ->
       stránka prohlížeče -> URL souboru PDF -> stažení.
    """

    doi = normalize_doi(doi)

    session = requests.Session()
    session.headers.update(HEADERS)

    final_url = ""
    domain = ""
    rule_id = ""
    page_url = ""
    pdf_url = ""

    print("\n" + "=" * 80)
    print(f"Processing DOI: {doi}")

    try:
        # =====================================================
        # 1. URČENÍ CÍLOVÉHO WEBU PODLE DOI
        # =====================================================

        final_url = resolve_doi(
            session=session,
            doi=doi
        )

        domain = get_domain(final_url)

        print("Final URL:", final_url)
        print("Domain:", domain)

        # =====================================================
        # 2. VYHLEDÁNÍ PRAVIDLA PRO DANÝ WEB
        # =====================================================

        found_rule_id, rule = find_rule_for_doi_and_domain(
            doi=doi,
            domain=domain,
            rules=rules
        )

        if not rule:
            save_report_row(
                make_report_row(
                    doi=doi,
                    status="FAILED",
                    error_code="UNKNOWN_SITE",
                    error_message=(
                        "This site is not configured "
                        "in site_rules.json"
                    ),
                    final_url=final_url,
                    domain=domain,
                )
            )

            print("FAILED: UNKNOWN_SITE")
            return

        rule_id = found_rule_id
        strategy = rule.get("strategy")

        print("Rule:", rule_id)
        print("Strategy:", strategy)

        # =====================================================
        # 3. PŘÍPRAVA ADRESY URL STRÁNKY
        # =====================================================

        page_url_template = rule.get("page_url_template")

        if not page_url_template:
            save_report_row(
                make_report_row(
                    doi=doi,
                    status="FAILED",
                    error_code="RULE_CONFIG_ERROR",
                    error_message=(
                        "Missing page_url_template "
                        "in site rule"
                    ),
                    rule_id=rule_id,
                    final_url=final_url,
                    domain=domain,
                )
            )

            print("FAILED: RULE_CONFIG_ERROR")
            return

        # Identifikátor PII je potřebný pouze pro Elsevier / ScienceDirect.
        # Pro ostatní weby zůstane prázdný.
        pii = extract_pii_from_url(final_url)

        if "{pii}" in page_url_template and not pii:
            save_report_row(
                make_report_row(
                    doi=doi,
                    status="FAILED",
                    error_code="PII_NOT_FOUND",
                    error_message=(
                        "Could not extract Elsevier PII "
                        "from the resolved DOI URL"
                    ),
                    rule_id=rule_id,
                    final_url=final_url,
                    domain=domain,
                )
            )

            print("FAILED: PII_NOT_FOUND")
            return

        try:
            page_url = page_url_template.format(
                doi=doi,
                pii=pii,
                final_url=final_url,
            )

        except KeyError as e:
            save_report_row(
                make_report_row(
                    doi=doi,
                    status="FAILED",
                    error_code="RULE_CONFIG_ERROR",
                    error_message=(
                        "Unknown placeholder in "
                        f"page_url_template: {e}"
                    ),
                    rule_id=rule_id,
                    final_url=final_url,
                    domain=domain,
                )
            )

            print("FAILED: RULE_CONFIG_ERROR")
            return

        # =====================================================
        # STRATEGIE DIRECT_PDF
        # =====================================================
        # Vytvori PDF adresu bez stahovani HTML stranky.
        # Podporuje sablonu {doi}, {final_url}, {domain}
        # a volitelne postupne nahrazeni casti adresy.
        if strategy == "direct_pdf":
            pdf_url_template = rule.get("pdf_url_template")
            replacements = rule.get("url_replacements", [])

            if not pdf_url_template or not isinstance(replacements, list):
                save_report_row(make_report_row(
                    doi=doi,
                    status="FAILED",
                    error_code="RULE_CONFIG_ERROR",
                    error_message="direct_pdf requires pdf_url_template and a list of url_replacements",
                    rule_id=rule_id,
                    final_url=final_url,
                    domain=domain,
                    page_url=page_url,
                ))
                print("FAILED: RULE_CONFIG_ERROR")
                return

            try:
                paper_id = None

                if rule.get("paper_id_from_redirect"):
                    import re

                    article_response = session.get(
                        final_url,
                        headers=HEADERS,
                        allow_redirects=True,
                        timeout=30
                    )

                    article_response.raise_for_status()

                    article_url = article_response.url

                    if get_domain(article_url) != domain:
                        raise ValueError(
                            "Article redirect leads to another domain"
                        )

                    match = re.search(r"/papers/(\d+)(?:/|$)", article_url)

                    if not match:
                        raise ValueError(
                            "Paper ID not found in article URL"
                        )

                    paper_id = match.group(1)

                    print("Article URL:", article_url)
                    print("Paper ID:", paper_id)

                # pomlčky místo teček, např. ns.1938390.195 -> ns-1938390-195.
                doi_suffix = doi.split("/", 1)[1]
                doi_suffix_hyphenated = doi_suffix.replace(".", "-")

                pdf_url = pdf_url_template.format(
                    doi=doi,
                    final_url=final_url,
                    domain=domain,
                    pii=pii,
                    paper_id=paper_id,
                    doi_suffix_hyphenated=doi_suffix_hyphenated,

                )

                for replacement in replacements:
                    if (not isinstance(replacement, list)
                            or len(replacement) != 2
                            or not all(isinstance(part, str) for part in replacement)
                            or not replacement[0]
                            or replacement[0] not in pdf_url):
                        raise ValueError(f"Invalid or unmatched url_replacements entry: {replacement!r}")
                    pdf_url = pdf_url.replace(replacement[0], replacement[1], 1)

                parsed_pdf_url = urlparse(pdf_url)
                if parsed_pdf_url.scheme != "https" or not parsed_pdf_url.hostname:
                    raise ValueError("Generated PDF URL must be an absolute HTTPS URL")
                # A rule must not redirect the request to an unrelated host.
                if get_domain(pdf_url) != domain:
                    raise ValueError("Generated PDF URL host differs from the DOI publisher host")

            except (KeyError, ValueError, requests.RequestException) as e:
                save_report_row(make_report_row(
                    doi=doi,
                    status="FAILED",
                    error_code="RULE_CONFIG_ERROR",
                    error_message=f"Invalid direct_pdf rule: {e}",
                    rule_id=rule_id,
                    final_url=final_url,
                    domain=domain,
                    page_url=page_url,
                ))
                print("FAILED: RULE_CONFIG_ERROR", e)
                return

            print("Direct PDF URL:", pdf_url)
            download_result = download_pdf_from_url(
                session=session,
                pdf_url=pdf_url,
                doi=doi,
                referer_url=final_url,
                use_default_headers=rule.get("use_default_headers", False),

            )

            if download_result["success"]:
                save_report_row(make_report_row(
                    doi=doi,
                    status="DOWNLOADED",
                    rule_id=rule_id,
                    final_url=final_url,
                    domain=domain,
                    page_url=page_url,
                    pdf_url=pdf_url,
                    file_path=download_result["file_path"],
                ))
                print("DOWNLOADED:", download_result["file_path"])
                return

            save_report_row(make_report_row(
                doi=doi,
                status="FAILED",
                error_code=download_result["error_code"],
                error_message=download_result["error_message"],
                rule_id=rule_id,
                final_url=final_url,
                domain=domain,
                page_url=page_url,
                pdf_url=pdf_url,
            ))
            print(f"FAILED: {download_result['error_code']}")
            return

        # =====================================================
        # 4. STRATEGIE XPATH_HREF
        # =====================================================

        if strategy == "xpath_href":
            pdf_link_xpath = rule.get("pdf_link_xpath")

            fallback_pdf_link_xpath = rule.get(
                "fallback_pdf_link_xpath"
            )

            if not pdf_link_xpath:
                save_report_row(
                    make_report_row(
                        doi=doi,
                        status="FAILED",
                        error_code="RULE_CONFIG_ERROR",
                        error_message=(
                            "Missing pdf_link_xpath "
                            "in site rule"
                        ),
                        rule_id=rule_id,
                        final_url=final_url,
                        domain=domain,
                        page_url=page_url,
                    )
                )

                print("FAILED: RULE_CONFIG_ERROR")
                return

            xpath_result = find_pdf_url_by_xpath(
                session=session,
                doi=doi,
                page_url=page_url,
                pdf_link_xpath=pdf_link_xpath,
                fallback_pdf_link_xpath=fallback_pdf_link_xpath,
                use_default_headers=rule.get("use_default_headers", False),
            )

            if not xpath_result["success"]:
                save_report_row(
                    make_report_row(
                        doi=doi,
                        status="FAILED",
                        error_code=(
                            xpath_result["error_code"]
                        ),
                        error_message=(
                            xpath_result["error_message"]
                        ),
                        rule_id=rule_id,
                        final_url=final_url,
                        domain=domain,
                        page_url=page_url,
                    )
                )

                print(
                    f"FAILED: "
                    f"{xpath_result['error_code']}"
                )
                return

            pdf_url = xpath_result["pdf_url"]

            print(
                "PDF URL found by XPath:",
                pdf_url
            )

            download_result = download_pdf_from_url(
                session=session,
                pdf_url=pdf_url,
                doi=doi,
                referer_url=page_url,
                use_default_headers=rule.get("use_default_headers", False),

            )

            if download_result["success"]:
                save_report_row(
                    make_report_row(
                        doi=doi,
                        status="DOWNLOADED",
                        rule_id=rule_id,
                        final_url=final_url,
                        domain=domain,
                        page_url=page_url,
                        pdf_url=pdf_url,
                        file_path=(
                            download_result["file_path"]
                        ),
                    )
                )

                print(
                    "DOWNLOADED:",
                    download_result["file_path"]
                )
                return

            save_report_row(
                make_report_row(
                    doi=doi,
                    status="FAILED",
                    error_code=(
                        download_result["error_code"]
                    ),
                    error_message=(
                        download_result["error_message"]
                    ),
                    rule_id=rule_id,
                    final_url=final_url,
                    domain=domain,
                    page_url=page_url,
                    pdf_url=pdf_url,
                )
            )

            print(
                f"FAILED: "
                f"{download_result['error_code']}"
            )
            return

        # =====================================================
        # 5. STRATEGIE XPATH_CHAIN
        # =====================================================

        if strategy == "xpath_chain":
            intermediate_link_xpath = rule.get(
                "intermediate_link_xpath"
            )

            pdf_link_xpath = rule.get(
                "pdf_link_xpath"
            )

            fallback_pdf_link_xpath = rule.get(
                "fallback_pdf_link_xpath"
            )

            if (
                not intermediate_link_xpath
                or not pdf_link_xpath
            ):
                save_report_row(
                    make_report_row(
                        doi=doi,
                        status="FAILED",
                        error_code="RULE_CONFIG_ERROR",
                        error_message=(
                            "Missing intermediate_link_xpath "
                            "or pdf_link_xpath in site rule"
                        ),
                        rule_id=rule_id,
                        final_url=final_url,
                        domain=domain,
                        page_url=page_url,
                    )
                )

                print("FAILED: RULE_CONFIG_ERROR")
                return

            chain_result = find_pdf_url_by_xpath_chain(
                session=session,
                doi=doi,
                page_url=page_url,
                intermediate_link_xpath=(
                    intermediate_link_xpath
                ),
                pdf_link_xpath=pdf_link_xpath,
                fallback_pdf_link_xpath=(
                    fallback_pdf_link_xpath
                ),
            )

            if not chain_result["success"]:
                save_report_row(
                    make_report_row(
                        doi=doi,
                        status="FAILED",
                        error_code=(
                            chain_result["error_code"]
                        ),
                        error_message=(
                            chain_result["error_message"]
                        ),
                        rule_id=rule_id,
                        final_url=final_url,
                        domain=domain,
                        page_url=page_url,
                        pdf_url=chain_result.get(
                            "pdf_url",
                            ""
                        ),
                    )
                )

                print(
                    f"FAILED: "
                    f"{chain_result['error_code']}"
                )
                return

            pdf_url = chain_result["pdf_url"]

            intermediate_url = chain_result.get(
                "intermediate_url",
                page_url
            )

            print(
                "PDF URL found by XPath chain:",
                pdf_url
            )

            download_result = download_pdf_from_url(
                session=session,
                pdf_url=pdf_url,
                doi=doi,
                referer_url=intermediate_url,
            )

            if download_result["success"]:
                save_report_row(
                    make_report_row(
                        doi=doi,
                        status="DOWNLOADED",
                        rule_id=rule_id,
                        final_url=final_url,
                        domain=domain,
                        page_url=page_url,
                        pdf_url=pdf_url,
                        file_path=(
                            download_result["file_path"]
                        ),
                    )
                )

                print(
                    "DOWNLOADED:",
                    download_result["file_path"]
                )
                return

            save_report_row(
                make_report_row(
                    doi=doi,
                    status="FAILED",
                    error_code=(
                        download_result["error_code"]
                    ),
                    error_message=(
                        download_result["error_message"]
                    ),
                    rule_id=rule_id,
                    final_url=final_url,
                    domain=domain,
                    page_url=page_url,
                    pdf_url=pdf_url,
                )
            )

            print(
                f"FAILED: "
                f"{download_result['error_code']}"
            )
            return

        # =====================================================
        # 6. NEZNÁMÁ STRATEGIE
        # =====================================================

        save_report_row(
            make_report_row(
                doi=doi,
                status="FAILED",
                error_code="UNKNOWN_STRATEGY",
                error_message=(
                    f"Unknown strategy: {strategy}"
                ),
                rule_id=rule_id,
                final_url=final_url,
                domain=domain,
                page_url=page_url,
            )
        )

        print("FAILED: UNKNOWN_STRATEGY")

    # =========================================================
    # 7. SÍŤOVÉ CHYBY
    # =========================================================

    except requests.exceptions.RequestException as e:
        save_report_row(
            make_report_row(
                doi=doi,
                status="FAILED",
                error_code="NETWORK_OR_RESOLVE_ERROR",
                error_message=str(e),
                rule_id=rule_id,
                final_url=final_url,
                domain=domain,
                page_url=page_url,
                pdf_url=pdf_url,
            )
        )

        print("FAILED: NETWORK_OR_RESOLVE_ERROR")
        print(e)

    # =========================================================
    # 8. OSTATNÍ CHYBY
    # =========================================================

    except Exception as e:
        save_report_row(
            make_report_row(
                doi=doi,
                status="FAILED",
                error_code="OTHER_ERROR",
                error_message=str(e),
                rule_id=rule_id,
                final_url=final_url,
                domain=domain,
                page_url=page_url,
                pdf_url=pdf_url,
            )
        )

        print("FAILED: OTHER_ERROR")
        print(e)


# =========================
# SPUŠTĚNÍ STAHOVÁNÍ
# =========================

def create_download_summary() -> dict:
    """
    Vytvoří souhrn výsledků podle souboru download_report.csv.
    """

    total = 0
    downloaded = 0
    failed = 0
    error_counts = {}

    if os.path.isfile(REPORT_FILE):
        with open(
            REPORT_FILE,
            "r",
            encoding="utf-8-sig",
        ) as file:
            reader = csv.DictReader(file)

            for row in reader:
                total += 1

                if row.get("status") == "DOWNLOADED":
                    downloaded += 1
                else:
                    failed += 1

                    error_code = (
                        row.get("error_code")
                        or "UNKNOWN_ERROR"
                    )

                    error_counts[error_code] = (
                        error_counts.get(error_code, 0) + 1
                    )

    return {
        "total": total,
        "downloaded": downloaded,
        "failed": failed,
        "error_counts": error_counts,
        "pdf_dir": PDF_DIR,
        "report_file": REPORT_FILE,
        "error_report_file": ERROR_REPORT_FILE,
    }


def download_pdfs_for_run(
    doi_csv: str,
    run_dir: str,
    rules_file: str = "config/site_rules.json",
    delay_seconds: float = 1.0,
    progress_callback=None,
    stop_event=None,
) -> dict:
    """
    Stáhne PDF soubory pro jeden konkrétní výsledek vyhledávání.

    Funkce je určena pro volání z aplikace Flask.
    """

    with DOWNLOAD_LOCK:
        configure_download_run(
            doi_csv=doi_csv,
            run_dir=run_dir,
            rules_file=rules_file,
        )

        ensure_dirs()

        # Při opakovaném spuštění vytvoříme nové reporty,
        # aby se v nich neduplikovaly předchozí výsledky.
        for report_path in (
            REPORT_FILE,
            ERROR_REPORT_FILE,
        ):
            if os.path.exists(report_path):
                os.remove(report_path)

        rules = load_rules()
        dois = read_dois_from_csv(DOI_CSV)

        print(f"Loaded DOI count: {len(dois)}")

        # Odeslání počátečního stavu
        if progress_callback:
            progress_callback(
            create_download_summary(),
            len(dois),
        )

        for doi in dois:

            # Kontrola požadavku na zastavení
            if stop_event is not None and stop_event.is_set():
                break

            # Zpracování jednoho DOI
            process_one_doi(doi, rules)

            # Aktualizace statistik po každém DOI
            if progress_callback:
                progress_callback(
                    create_download_summary(),
                    len(dois),
                )

            # Pauza, kterou lze přerušit
            if delay_seconds > 0:
                if stop_event is not None:
                    if stop_event.wait(delay_seconds):
                        break
                else:
                    time.sleep(delay_seconds)

        summary = create_download_summary()

        summary["cancelled"] = bool(
            stop_event is not None and stop_event.is_set()
        )

        summary["total_dois"] = len(dois)

        print("\nDone.")
        print("PDF folder:", PDF_DIR)
        print("Report file:", REPORT_FILE)

        return summary


# =========================
# TEST JEDNOHO DOI
# =========================
# Změň pouze tento DOI; zbytek stahovací logiky je shodný s hlavním souborem.
TEST_DOI = "10.1109/ACCESS.2022.3195044"


def main():
    """Spustí úplně stejný downloader jako Flask, ale jen pro jeden DOI."""

    doi = normalize_doi(TEST_DOI)
    if not doi:
        raise ValueError("TEST_DOI nesmí být prázdné")

    run_id = datetime.now().strftime("run_%Y-%m-%d_%H-%M-%S")
    run_dir = os.path.join("results", "runs", run_id)
    os.makedirs(run_dir, exist_ok=True)

    # Samostatný CSV jen s testovaným DOI; existující seznam DOI neměníme.
    test_csv = os.path.join(run_dir, "test_doi.csv")
    with open(test_csv, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=["doi"])
        writer.writeheader()
        writer.writerow({"doi": doi})

    result = download_pdfs_for_run(
        doi_csv=test_csv,
        run_dir=run_dir,
        rules_file="config/site_rules.json",
        delay_seconds=0,
    )
    print(result)


if __name__ == "__main__":
    main()
