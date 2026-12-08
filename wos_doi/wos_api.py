from __future__ import annotations

import csv
import os
import time
from datetime import datetime
from pathlib import Path

import clarivate.wos_starter.client
from clarivate.wos_starter.client.rest import ApiException


# Adresa rozhraní Web of Science Starter API
WOS_API_HOST = "https://api.clarivate.com/apis/wos-starter/v1"


class WosSearchError(Exception):
    """
    Vlastní výjimka pro chyby při vyhledávání
    ve Web of Science.
    """


def build_wos_query(query: str) -> str:
    """
    Předá uživatelský dotaz API bez automatických úprav
    operátorů, závorek a uvozovek.
    """
    if not isinstance(query, str) or not query.strip():
        raise WosSearchError("Zadejte vyhledávací dotaz.")

    return query


def search_dois(
    api_key: str,
    query: str,
    start_page: int,
    end_page: int,
    limit: int,
    output_root: Path,
) -> dict:
    """
    Vyhledá dokumenty ve Web of Science,
    získá jejich DOI a uloží je do CSV souboru.
    """

    # Kontrola API klíče
    if not api_key:
        raise WosSearchError(
            "API klíč Web of Science není k dispozici."
        )

    # Kontrola počáteční stránky
    if start_page < 1:
        raise WosSearchError(
            "Počáteční stránka musí být alespoň 1."
        )

    # Kontrola konečné stránky
    if end_page < start_page:
        raise WosSearchError(
            "Konečná stránka nesmí být menší "
            "než počáteční stránka."
        )

    # Web of Science Starter API umožňuje maximálně 50 záznamů
    if limit < 1 or limit > 50:
        raise WosSearchError(
            "Počet záznamů na stránku musí být od 1 do 50."
        )

    # Původní dotaz se odesílá beze změny do API
    query = build_wos_query(query)

    # Vytvoření jednoznačného názvu aktuálního vyhledávání
    run_id = datetime.now().strftime(
        "run_%Y-%m-%d_%H-%M-%S"
    )

    # Vytvoření složky pro aktuální výsledek
    run_directory = output_root / run_id
    run_directory.mkdir(
        parents=True,
        exist_ok=True,
    )

    # Cesta k výslednému CSV souboru
    csv_path = run_directory / "doi_only.csv"

    # Nastavení klienta Web of Science
    configuration = clarivate.wos_starter.client.Configuration(
        host=WOS_API_HOST
    )

    # Nastavení API klíče uživatele
    configuration.api_key["ClarivateApiKeyAuth"] = api_key

    # Množina automaticky odstraňuje duplicitní DOI
    doi_set: set[str] = set()

    # Statistiky jednotlivých stránek
    page_statistics: list[dict] = []

    # Celkový počet načtených záznamů
    total_records = 0

    # Počet záznamů bez DOI
    records_without_doi = 0

    # Načtení pauzy mezi API požadavky
    try:
        request_delay = float(
            os.getenv("WOS_REQUEST_DELAY", "1.1")
        )
    except ValueError:
        request_delay = 1.1

    try:
        # Vytvoření API klienta
        with clarivate.wos_starter.client.ApiClient(
            configuration
        ) as api_client:

            # Objekt pro vyhledávání dokumentů
            api_instance = (
                clarivate.wos_starter.client.DocumentsApi(
                    api_client
                )
            )

            # Postupné načítání zadaných stránek
            for page in range(start_page, end_page + 1):
                response = api_instance.documents_get(
                    q=query,
                    db="WOS",
                    limit=limit,
                    page=page,
                    sort_field="RS+D",
                )

                # Seznam dokumentů vrácených API
                hits = response.hits or []

                # Počet záznamů na aktuální stránce
                number_of_records = len(hits)

                total_records += number_of_records

                page_statistics.append(
                    {
                        "page": page,
                        "records": number_of_records,
                    }
                )

                # Pokud je stránka prázdná,
                # nejsou k dispozici další výsledky
                if not hits:
                    break

                # Zpracování jednotlivých dokumentů
                for document in hits:
                    identifiers = getattr(
                        document,
                        "identifiers",
                        None,
                    )

                    doi = (
                        getattr(identifiers, "doi", None)
                        if identifiers
                        else None
                    )

                    if doi:
                        cleaned_doi = doi.strip()

                        if cleaned_doi:
                            doi_set.add(cleaned_doi)
                    else:
                        records_without_doi += 1

                # Pauza mezi jednotlivými API požadavky
                if page < end_page:
                    time.sleep(request_delay)

    except ApiException as error:
        # HTTP 400 může znamenat chybu syntaxe dotazu nebo parametrů.
        # Není vhodné automaticky tvrdit, že je chybný pouze dotaz.
        if getattr(error, "status", None) == 400:
            raise WosSearchError(
                "Web of Science odmítl požadavek (HTTP 400). "
                "Zkontrolujte syntaxi vyhledávacího dotazu "
                "(uvozovky, závorky, operátory) a parametry vyhledávání. "
                "Opravte dotaz a zkuste to znovu."
            ) from error

        raise WosSearchError(
            f"Chyba Web of Science API (HTTP {getattr(error, 'status', '?')}): "
            "Vyhledávání se nezdařilo. Zkontrolujte připojení, "
            "API klíč nebo dostupný limit požadavků."
        ) from error

    except Exception as error:
        raise WosSearchError(
            f"Při vyhledávání došlo k chybě: {error}"
        ) from error

    # Seřazení DOI podle abecedy
    sorted_dois = sorted(doi_set)

    # Uložení DOI do CSV souboru
    with csv_path.open(
        mode="w",
        newline="",
        encoding="utf-8-sig",
    ) as file:
        writer = csv.writer(file)

        # Záhlaví CSV souboru
        writer.writerow(["doi"])

        # Zápis jednotlivých DOI
        for doi in sorted_dois:
            writer.writerow([doi])

    # Vrácení výsledků zpět do Flask aplikace
    return {
        "run_id": run_id,
        "query": query,
        "dois": sorted_dois,
        "unique_dois": len(sorted_dois),
        "total_records": total_records,
        "records_without_doi": records_without_doi,
        "page_statistics": page_statistics,
        "csv_path": str(csv_path),
    }