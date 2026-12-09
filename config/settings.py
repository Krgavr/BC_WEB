"""Centrální konfigurace analytického modulu aplikace."""

# Limity nahrávání a importu PDF (v MB, 1 MB = 1024 * 1024 bajtů).
MAX_ANALYSIS_FILES = 300
MAX_ANALYSIS_FILE_MB = 30
MAX_ANALYSIS_UPLOAD_MB = 500

# Převod limitů na bajty pro kontrolu velikosti souborů.
MAX_ANALYSIS_FILE_BYTES = MAX_ANALYSIS_FILE_MB * 1024 * 1024
MAX_ANALYSIS_UPLOAD_BYTES = MAX_ANALYSIS_UPLOAD_MB * 1024 * 1024

# Jazykový model pro oba kroky screeningu (podpora JSON a temperature=0).
MODEL_NAME = "gpt-4.1-mini"

# Parametry RAG (velikosti úryvků v počtu znaků).
EMBEDDING_MODEL = "text-embedding-3-small"
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 200
MAX_EVIDENCE_CHUNKS = 10

# Po změně konfigurace restartujte aplikaci a nahrajte novou sadu PDF.
# Existující vektorové indexy a výsledky screeningu se automaticky nepřepočítávají.
