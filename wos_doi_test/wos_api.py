import clarivate.wos_starter.client
from clarivate.wos_starter.client.rest import ApiException
from dotenv import load_dotenv
import os 
import csv
import time 

# Načtení proměnných z .env souboru
load_dotenv(".env")
API_KEY = os.getenv("WOS_API_KEY")


configuration = clarivate.wos_starter.client.Configuration(
    host="https://api.clarivate.com/apis/wos-starter/v1"
)

configuration.api_key['ClarivateApiKeyAuth'] = API_KEY

# TS=("systematic review" OR "meta-analysis" OR "meta analysis" OR "PRISMA")
terms = ["systematic review", "meta-analysis", "meta analysis", "PRISMA"]
q = f'TS=({" OR ".join(f"""\"{term}\"""" for term in terms)})'

# limit max = 50 clanku na 1 stranku 
# free trial plan  = 50 requests/denne 
# 1 request = 1 page => 50 pages * 50 clanku = 2500 clanku/denne  

start_page = 1
end_page = 5
limit = 50
doi_set = set()
#doi_list = []

os.makedirs("results", exist_ok=True)

with clarivate.wos_starter.client.ApiClient(configuration) as api_client:
    api_instance = clarivate.wos_starter.client.DocumentsApi(api_client)

    try:
        for page in range(start_page, end_page + 1):
            response = api_instance.documents_get(
                q=q,
                db="WOS",
                limit=limit,
                page=page,
                sort_field="RS+D"
            )

            hits = response.hits or []
            print(f"Stránka {page}: nalezeno {len(hits)} záznamů")

            if not hits:
                break

            for doc in hits:
                doi = doc.identifiers.doi if doc.identifiers else None
                if doi:
                    doi_set.add(doi.strip())
                    #doi_list.append(doi.strip())

            time.sleep(0.2)

    except ApiException as e:
        print("Chyba API:", e)

output_file = os.path.join("results/DOI", "doi_only.csv")

with open(output_file, "w", newline="", encoding="utf-8-sig") as f:
    writer = csv.writer(f)
    writer.writerow(["doi"])
    for doi in sorted(doi_set):
        writer.writerow([doi])

print(f"\nHotovo. Unikátních DOI: {len(doi_set)}")
print(f"Soubor uložen do: {output_file}")