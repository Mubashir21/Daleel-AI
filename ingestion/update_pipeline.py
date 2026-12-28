import asyncio
import concurrent.futures
import hashlib
import json
import os

from ingestion.pipeline import scrape_urls
from ingestion.parser import parse_page
from processing.chunker import create_chunk_objects
from processing.embedder import build_embedding_input, safe_embed_batch
from backend.app.core.config import settings
from backend.app.db.pinecone_client import get_index
from backend.app.db.upsert_vectors import run_upsert

RAW_DELTA_FILE = "data/raw/islamqa_delta.jsonl"
CHUNKS_DELTA_FILE = "data/processed/chunks_delta.jsonl"
EMBEDDED_DELTA_FILE = "data/processed/embedded_chunks_delta.jsonl"

EMBED_BATCH_SIZE = 100
PINECONE_CALL_TIMEOUT = 30
TAG_CONCURRENCY = 20

# Everything that ends up in the index. Deliberately excludes "views" and
# "lastmod", which change without the content changing.
HASHED_FIELDS = ["title", "question", "summary", "answer", "topics", "source"]


def content_hash(record):
    payload = json.dumps([record.get(f) for f in HASHED_FIELDS], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def refresh_lastmods(records):
    """Content is identical, only the sitemap date moved: update the tag only."""
    index = get_index()

    def tag(record):
        index.update(
            id=f"{record['id']}_chunk_0",
            set_metadata={"lastmod": record["lastmod"]},
            namespace=settings.pinecone_namespace,
            _request_timeout=PINECONE_CALL_TIMEOUT,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=TAG_CONCURRENCY) as executor:
        list(executor.map(tag, records))


def process_changed_docs(entries):
    """
    entries: list of {"url", "lastmod", "id"} that need to be (re)scraped and
    (re)indexed. Runs scrape -> parse -> chunk -> embed -> upsert for just
    this subset, overwriting the delta files fresh each call. This is the
    single reprocess path shared by the weekly incremental update and the
    one-time lastmod backfill. Returns the number of docs processed.
    """
    if not entries:
        return 0

    os.makedirs(os.path.dirname(RAW_DELTA_FILE), exist_ok=True)
    os.makedirs(os.path.dirname(CHUNKS_DELTA_FILE), exist_ok=True)

    lastmod_by_url = {entry["url"]: entry["lastmod"] for entry in entries}
    stored_hash_by_url = {entry["url"]: entry.get("content_hash") for entry in entries}
    pages = asyncio.run(scrape_urls(entries))

    raw_records = []
    date_only_records = []
    for url, html in pages:
        if not html:
            print(f"[UPDATE] Failed to scrape {url}, skipping")
            continue
        record = parse_page(html, url, lastmod=lastmod_by_url.get(url))
        record["content_hash"] = content_hash(record)
        if record["content_hash"] == stored_hash_by_url.get(url):
            date_only_records.append(record)
        else:
            raw_records.append(record)

    print(f"[UPDATE] {len(raw_records)} with new content, "
          f"{len(date_only_records)} where only the sitemap date changed")

    if date_only_records:
        refresh_lastmods(date_only_records)

    with open(RAW_DELTA_FILE, "w", encoding="utf-8") as f:
        for record in raw_records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    chunk_records = []
    for record in raw_records:
        chunk_records.extend(create_chunk_objects(record))

    with open(CHUNKS_DELTA_FILE, "w", encoding="utf-8") as f:
        for chunk in chunk_records:
            f.write(json.dumps(chunk, ensure_ascii=False) + "\n")

    with open(EMBEDDED_DELTA_FILE, "w", encoding="utf-8") as f:
        for i in range(0, len(chunk_records), EMBED_BATCH_SIZE):
            batch = chunk_records[i:i + EMBED_BATCH_SIZE]
            texts = [build_embedding_input(chunk) for chunk in batch]
            embeddings = safe_embed_batch(texts)

            for chunk, embedding in zip(batch, embeddings):
                chunk["embedding"] = embedding
                f.write(json.dumps(chunk, ensure_ascii=False) + "\n")

    if chunk_records:
        run_upsert(EMBEDDED_DELTA_FILE, delete_stale=True)

    return len(raw_records) + len(date_only_records)
