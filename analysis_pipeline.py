"""Automatizovaný běh analýzy nahraných PDF bez závislosti na modulu WoS."""
import json
from pathlib import Path


def _save_json(path: Path, data):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def run_pipeline(batch_dir: Path, api_key: str, question: str, inclusion: str, exclusion: str, progress):
    """Běží mimo HTTP request; uložené dílčí výsledky umožňují opakování."""
    from pdf_processing import extract_pdf_pages
    from pdf_metadata import METADATA_VERSION, detect_metadata_and_duplicates
    from rag_indexing import build_vector_index
    from screening import run_title_abstract_batch, run_fulltext_batch

    manifest_path = batch_dir / 'manifest.json'
    docs = json.loads(manifest_path.read_text(encoding='utf-8'))
    if not isinstance(docs, list) or not docs:
        raise ValueError('Nejsou nahrané žádné dokumenty PDF.')
    progress('extract', 'Načítání textu PDF', 0, len(docs))
    for i, doc in enumerate(docs, 1):
        stored = doc.get('stored_name', '')
        if not __import__('re').fullmatch(r'[0-9a-f]{32}\.pdf', stored):
            raise ValueError('Neplatný identifikátor PDF.')
        pdf_path = batch_dir / stored
        pages_path = batch_dir / (stored[:-4] + '_pages.json')
        if doc.get('extraction', {}).get('status') not in ('ok', 'no_text') or not pages_path.is_file():
            try:
                doc['extraction'] = extract_pdf_pages(pdf_path, pages_path)
            except Exception:
                doc['extraction'] = {'status': 'error', 'message': 'Text PDF se nepodařilo načíst.'}
        progress('extract', 'Načítání textu PDF', i, len(docs))
    _save_json(manifest_path, docs)

    progress('metadata', 'Kontrola metadat a duplicit', 0, len(docs))
    needs_metadata_refresh = (
        any('duplicate' not in doc or doc.get('bibliography', {}).get('metadata_version') != METADATA_VERSION
            for doc in docs)
        or not (batch_dir / 'metadata_stats.json').exists()
    )
    if needs_metadata_refresh:
        previous_metadata = {
            d['stored_name']: (d.get('bibliography', {}), d.get('duplicate', {}))
            for d in docs
        }
        docs, stats = detect_metadata_and_duplicates(
            batch_dir, docs,
            progress_callback=lambda done, total: progress('metadata', 'Kontrola metadat a duplicit', done, total),
        )
        # Staré rozhodnutí dle názvu/abstraktu nemusí platit po opravě metadat.
        changed = set()
        for doc in docs:
            old_bib, old_dup = previous_metadata.get(doc['stored_name'], ({}, {}))
            new_bib, new_dup = doc.get('bibliography', {}), doc.get('duplicate', {})
            if (old_bib.get('title', '') != new_bib.get('title', '')
                    or old_bib.get('abstract', '') != new_bib.get('abstract', '')
                    or old_dup.get('status') != new_dup.get('status')):
                changed.add(doc['stored_name'])
        for filename in ('title_abstract_results.json', 'fulltext_results.json'):
            results_path = batch_dir / filename
            if changed and results_path.is_file():
                saved = json.loads(results_path.read_text(encoding='utf-8'))
                if isinstance(saved, list):
                    _save_json(results_path, [r for r in saved if r.get('stored_name') not in changed])
        _save_json(manifest_path, docs)
        _save_json(batch_dir / 'metadata_stats.json', stats)
    progress('metadata', 'Kontrola metadat a duplicit', len(docs), len(docs))

    valid = [doc for doc in docs if doc.get('duplicate', {}).get('status') == 'unique' and doc.get('extraction', {}).get('status') == 'ok']
    if not valid:
        raise ValueError('Žádný unikátní PDF dokument neobsahuje strojově čitelný text.')

    settings = {'question': question, 'inclusion': inclusion, 'exclusion': exclusion}
    settings_path = batch_dir / 'screening_settings.json'
    previous = json.loads(settings_path.read_text(encoding='utf-8')) if settings_path.is_file() else None
    if previous != settings:
        # Nespojovat rozhodnutí vzniklá podle odlišných kritérií či výzkumné otázky.
        for name in ('title_abstract_results.json', 'fulltext_results.json'):
            (batch_dir / name).unlink(missing_ok=True)
        _save_json(settings_path, settings)

    def ta_progress(done, total):
        progress('title_abstract', 'Screening názvu a abstraktu', done, total)
    def ft_progress(done, total):
        progress('fulltext', 'Posouzení plného textu', done, total)

    ta_progress(0, len(valid))
    ta = run_title_abstract_batch(batch_dir, docs, api_key, inclusion, exclusion,
                                   question=question, progress_callback=ta_progress)
    if any(x.get('decision') == 'error' for x in ta):
        raise RuntimeError('U některých článků selhal screening názvu a abstraktu. Výsledky byly uloženy, spusťte analýzu znovu.')
    targets = sum(x.get('decision') in ('include', 'uncertain') for x in ta)
    # RAG index vytváříme teprve po prvním screeningu; ušetříme volání
    # embeddings při sadách, kde byly všechny články předběžně vyřazeny.
    if targets:
        progress('index', 'Vytváření vektorového indexu', 0, 1)
        if not (batch_dir / 'index_info.json').is_file() or not (batch_dir / 'vector_index').is_dir():
            build_vector_index(batch_dir, docs, api_key=api_key)
        progress('index', 'Vytváření vektorového indexu', 1, 1)
    ft_progress(0, targets)
    full = run_fulltext_batch(batch_dir, docs, api_key, inclusion, exclusion,
                              question=question, progress_callback=ft_progress)
    if any(x.get('decision') == 'error' for x in full):
        raise RuntimeError('U některých článků selhal screening plného textu. Výsledky byly uloženy, spusťte analýzu znovu.')
    progress('complete', 'Analýza byla dokončena', 1, 1)
