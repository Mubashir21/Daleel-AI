from tqdm import tqdm
import json
from backend.app.core.config import settings

from backend.app.db.pinecone_client import get_index
from backend.app.retrieval.sparse import load_sparse_encoder, encode_sparse, build_sparse_input

# A single Pinecone call with no timeout can hang indefinitely (observed
# firsthand during the lastmod backfill) and take the whole run down with it.
PINECONE_CALL_TIMEOUT = 30


def list_chunk_ids(index, doc_ids, namespace):
    """Ids of every chunk currently stored for the given docs."""
    return {
        id_
        for doc_id in doc_ids
        for page in index.list(
            prefix=f"{doc_id}_chunk_", namespace=namespace, _request_timeout=PINECONE_CALL_TIMEOUT
        )
        for id_ in page
    }


def run_upsert(file_path, batch_size=100, delete_stale=False):
    """
    delete_stale: set True when re-upserting a small set of already-indexed docs
    (e.g. the incremental update pipeline) so edited answers with fewer chunks
    than before don't leave orphaned old chunks behind. Skipped by default since
    it's wasted work (one Pinecone list() call per doc) on a fresh bootstrap
    upload where nothing exists yet.
    """

    index = get_index()
    encoder = load_sparse_encoder()

    # An edited answer can produce fewer chunks than before, leaving old
    # higher-index chunks orphaned. Look them up first but only delete them
    # after the new chunks are in: if anything fails partway (quota, network),
    # existing answers stay searchable instead of being deleted and never
    # re-added.
    stale_ids = []
    if delete_stale:
        doc_ids, new_ids = set(), set()
        with open(file_path, "r", encoding="utf-8") as f:
            for line in f:
                record = json.loads(line)
                doc_ids.add(str(record["doc_id"]))
                new_ids.add(record["id"])
        stale_ids = sorted(list_chunk_ids(index, doc_ids, settings.pinecone_namespace) - new_ids)

    batch = []

    with open(file_path, "r", encoding="utf-8") as f:
        for line in tqdm(f, desc="Uploading to Pinecone"):
            record = json.loads(line)

            sparse_text = build_sparse_input(record)

            sparse_vector = encode_sparse(encoder, sparse_text, mode="document")

            vector = {
                "id": record["id"],
                "values": record["embedding"],

                "sparse_values": sparse_vector,

                "metadata": {
                    "doc_id": str(record["doc_id"]),
                    "chunk_index": record.get("chunk_index", 0),
                    "text": record.get("text") or "",
                    "title": record.get("title") or "",
                    "question": record.get("question") or "",
                    "topics": record.get("topics") or [],
                    "url": record.get("url") or "",
                    "source": record.get("source") or "IslamQA",
                    "lastmod": record.get("lastmod") or "",
                    "content_hash": record.get("content_hash") or ""
                }
            }

            batch.append(vector)

            if len(batch) == batch_size:
                index.upsert(vectors=batch, namespace=settings.pinecone_namespace, _request_timeout=PINECONE_CALL_TIMEOUT)
                batch = []

    # flush remaining
    if batch:
        index.upsert(vectors=batch, namespace=settings.pinecone_namespace, _request_timeout=PINECONE_CALL_TIMEOUT)

    for i in range(0, len(stale_ids), batch_size):
        index.delete(
            ids=stale_ids[i:i + batch_size],
            namespace=settings.pinecone_namespace,
            _request_timeout=PINECONE_CALL_TIMEOUT,
        )

    print("Hybrid upload complete")


if __name__ == "__main__":
    run_upsert("data/processed/embedded_chunks.jsonl")