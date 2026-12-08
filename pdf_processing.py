"""Načtení textu PDF pomocí LangChain po jednotlivých stránkách."""
import json
from pathlib import Path


def extract_pdf_pages(pdf_path: Path, output_path: Path) -> dict:
    """Uloží text stran a metadata pro následné RAG zpracování."""
    try:
        from langchain_community.document_loaders import PyPDFLoader
    except ImportError as exc:
        raise ImportError(
            "Chybí knihovny LangChain. Nainstalujte: "
            "python -m pip install langchain-community pypdf"
        ) from exc

    page_items = []
    preview = ""
    pages = 0
    characters = 0
    empty_pages = 0

    # page mode zachovává čísla stránek; stránkování je číslováno od 1.
    loader = PyPDFLoader(str(pdf_path), mode="page")
    for index, page in enumerate(loader.lazy_load(), start=1):
        text = (page.page_content or "").strip()
        pages += 1
        characters += len(text)
        if not text:
            empty_pages += 1
        if text and not preview:
            preview = " ".join(text.split())[:220]
        # Text zůstává lokálně; na server OpenAI se zatím nic neposílá.
        page_items.append({"page": index, "text": text})

    # Zachováme i prázdné stránky kvůli správným odkazům na stránky.
    output_path.write_text(
        json.dumps(page_items, ensure_ascii=False), encoding="utf-8"
    )

    if characters == 0:
        return {
            "status": "no_text",
            "pages": pages,
            "characters": 0,
            "empty_pages": empty_pages,
            "message": "V PDF nebyl nalezen strojově čitelný text. Může jít o sken, který vyžaduje OCR.",
        }

    return {
        "status": "ok",
        "pages": pages,
        "characters": characters,
        "empty_pages": empty_pages,
        "preview": preview,
    }
