import os
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv

# Načtení proměnných z .env souboru
load_dotenv(".env")

# Získání přihlašovacích údajů z prostředí
LOGIN = os.getenv("WOS_LOGIN")
PASSWORD = os.getenv("WOS_PASSWORD")

# Vytvoření vyhledávacího dotazu
terms = ["systematic review", "meta-analysis", "meta analysis", "PRISMA"]
query = f"TS=({' OR '.join(f'\"{term}\"' for term in terms)})"

with sync_playwright() as p:
    # Spuštění prohlížeče (headless=False = uvidíš okno)
    browser = p.chromium.launch(headless=False)
    page = browser.new_page()

    # Otevření stránky Web of Science
    page.goto("https://access.clarivate.com/login?app=wos&locale=en-US")

    # Počkáme na načtení pole pro email
    page.locator('input[formcontrolname="email"]').wait_for()

    # Vyplnění emailu
    page.locator('input[formcontrolname="email"]').fill(LOGIN)

    # Vyplnění hesla
    page.locator('input[formcontrolname="password"]').fill(PASSWORD)

    page.locator('#signIn-btn').click()


    # Přechod na stránku Advanced Search
    page.locator("#snAdvancedLink").click()
    page.wait_for_load_state("networkidle")

    # Otevření záložky QUERY BUILDER
    page.get_by_text("QUERY BUILDER").click()

    # Hledáme pole pro vložení QUERY
    field = page.locator("#advancedSearchInputArea")
    field.wait_for(state="visible")
    field.click()

    # Umístí kurzor do pole a označí veškerý text v něm. 
    # Zadáváme text po jednom znaku
    field.select_text()
    field.press_sequentially(query, delay=30)

    # Kliknutí na šipku u tlačítka Search 
    menu_trigger = page.locator('button[data-ta="run-search"] mat-icon.search-arrow-svg-icon')
    menu_trigger.wait_for(state="visible")
    menu_trigger.click()

    # Kliknutí na položku „Search“ v nabídce
    menu_search = page.locator('button[role="menuitem"][aria-label="Search"]')
    menu_search.wait_for(state="visible")
    menu_search.click()
    
    #Pauza pro kontrolu (čeká na stisk Enter v konzoli)
    input("Stiskni Enter pro zavření prohlížeče...")

    # Počkáme pár sekund (pro debug / kontrolu)
    #page.wait_for_timeout(20000)

    # Zavření prohlížeče
    browser.close()

