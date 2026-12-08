"""Indexování textu PDF pomocí LangChain, OpenAI Embeddings a Chroma."""

import json
import re
import shutil
from pathlib import Path
from uuid import uuid4

CHUNK_SIZE = 1000
CHUNK_OVERLAP = 200
EMBEDDING_MODEL = "text-embedding-3-small"


def _get_embeddings(api_key: str):
    """Použije API klíč aktuálně připojeného uživatele."""
    if not api_key:
        raise ValueError("Nejprve připojte OpenAI API klíč.")
    from langchain_openai import OpenAIEmbeddings
    return OpenAIEmbeddings(model=EMBEDDING_MODEL, api_key=api_key)


def _documents_for_index(batch_dir: Path, manifest: list):
    """Vrátí seznam úryvků se zachováním názvu a čísla stránky."""
    from langchain_core.documents import Document
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    splitter = RecursiveCharacterTextSplitter(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP)
    chunks = []
    indexed_files = 0
    for item in manifest:
        filename = item.get("stored_name", "")
        if not re.fullmatch(r"[0-9a-f]{32}\.pdf", filename):
            raise ValueError("Neplatný identifikátor dokumentu.")
        if item.get("extraction", {}).get("status") != "ok":
            continue
        pages_path = batch_dir / f"{filename[:-4]}_pages.json"
        if not pages_path.is_file():
            raise ValueError(f"Pro soubor {item.get('name', filename)} chybí extrahovaný text.")
        pages = json.loads(pages_path.read_text(encoding="utf-8"))
        if not isinstance(pages, list):
            raise ValueError("Neplatný soubor extrahovaného textu.")
        number_before = len(chunks)
        for page in pages:
            text = page.get("text", "")
            number = page.get("page")
            if not isinstance(number, int) or number < 1 or not isinstance(text, str):
                raise ValueError("Neplatná struktura textu PDF.")
            if not text.strip():
                continue
            for position, fragment in enumerate(splitter.split_text(text), start=1):
                chunks.append(Document(
                    page_content=fragment,
                    metadata={
                        "source": item.get("name", filename),
                        "stored_name": filename,
                        "page": number,
                        "part": position,
                    },
                ))
        if len(chunks) > number_before:
            indexed_files += 1
    return chunks, indexed_files


def build_vector_index(batch_dir: Path, manifest: list, api_key: str) -> dict:
    """Vytvoří lokální Chroma index; text odesílá OpenAI pouze pro embeddings."""
    from langchain_chroma import Chroma

    target = batch_dir / "vector_index"
    if target.exists():
        raise ValueError("Index již existuje. Opakované indexování není nutné.")
    chunks, indexed_files = _documents_for_index(batch_dir, manifest)
    if not chunks:
        raise ValueError("Nejsou dostupné žádné extrahované texty pro indexování.")

    embeddings = _get_embeddings(api_key)
    temporary = batch_dir / f"vector_index_tmp_{uuid4().hex}"
    try:
        vectorstore = Chroma(
            collection_name="scientific_pdf_chunks",
            embedding_function=embeddings,
            persist_directory=str(temporary),
        )
        # Menší dávky snižují nároky na paměť a velikost požadavku.
        for start in range(0, len(chunks), 50):
            subset = chunks[start:start + 50]
            vectorstore.add_documents(subset, ids=[uuid4().hex for _ in subset])
        del vectorstore
        temporary.rename(target)
        summary = {
            "documents": indexed_files,
            "chunks": len(chunks),
            "chunk_size": CHUNK_SIZE,
            "chunk_overlap": CHUNK_OVERLAP,
            "embedding_model": EMBEDDING_MODEL,
        }
        (batch_dir / "index_info.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
        return summary
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def search_vector_index(batch_dir: Path, query: str, api_key: str, k: int = 5) -> list:
    """Vyhledá podobné úryvky a vrátí jejich zdroj a stránku."""
    from langchain_chroma import Chroma

    if not (batch_dir / "index_info.json").is_file() or not (batch_dir / "vector_index").is_dir():
        raise ValueError("Nejprve vytvořte index PDF.")
    query = query.strip()
    if not query or len(query) > 2000:
        raise ValueError("Zadejte vyhledávací dotaz o délce 1 až 2000 znaků.")
    vectorstore = Chroma(
        collection_name="scientific_pdf_chunks",
        embedding_function=_get_embeddings(api_key),
        persist_directory=str(batch_dir / "vector_index"),
    )
    results = vectorstore.similarity_search(query, k=k)
    return [
        {
            "source": result.metadata.get("source", ""),
            "page": result.metadata.get("page", ""),
            "text": result.page_content[:1200],
        }
        for result in results
    ]
