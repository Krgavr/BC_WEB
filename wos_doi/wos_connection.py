import clarivate.wos_starter.client
from clarivate.wos_starter.client.rest import ApiException


# Adresa rozhraní Web of Science Starter API
WOS_API_HOST = "https://api.clarivate.com/apis/wos-starter/v1"


def check_wos_connection(api_key: str) -> tuple[bool, str | None]:
    """
    Ověří připojení k Web of Science pomocí API klíče.

    Funkce vrací:
    - True a None, pokud je připojení úspěšné,
    - False a text chyby, pokud se připojení nezdaří.
    """

    # Odstranění mezer před a za API klíčem
    api_key = api_key.strip()

    # Kontrola, zda uživatel zadal API klíč
    if not api_key:
        return False, "API klíč nebyl zadán."

    # Vytvoření konfigurace klienta Web of Science
    configuration = clarivate.wos_starter.client.Configuration(
        host=WOS_API_HOST
    )

    # Nastavení API klíče pro autentizaci
    configuration.api_key["ClarivateApiKeyAuth"] = api_key

    try:
        # Vytvoření klienta pro komunikaci s API
        with clarivate.wos_starter.client.ApiClient(
            configuration
        ) as api_client:

            # Vytvoření objektu pro vyhledávání dokumentů
            api_instance = (
                clarivate.wos_starter.client.DocumentsApi(
                    api_client
                )
            )

            # Odeslání malého testovacího požadavku
            api_instance.documents_get(
                q='TS=("systematic review")',
                db="WOS",
                limit=1,
                page=1,
            )

        # Pokud nevznikla výjimka, připojení je úspěšné
        return True, None

    except ApiException as error:
        # Získání HTTP stavového kódu chyby
        status_code = getattr(error, "status", None)

        if status_code == 401:
            return (
                False,
                "API klíč není platný nebo nebyl přijat.",
            )

        if status_code == 403:
            return (
                False,
                "API klíč nemá oprávnění pro Web of Science Starter API.",
            )

        if status_code == 429:
            return (
                False,
                "Byl překročen limit požadavků Web of Science API.",
            )

        return (
            False,
            f"Připojení k Web of Science se nezdařilo: {error}",
        )

    except Exception as error:
        # Zachycení ostatních neočekávaných chyb
        return (
            False,
            f"Došlo k neočekávané chybě: {error}",
        )