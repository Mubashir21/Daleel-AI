from backend.app.core.config import settings
from backend.app.db.pinecone_client import get_index

BATCH_SIZE = 100
PINECONE_CALL_TIMEOUT = 30
EMBEDDING_DIM = 3072


def fetch_pinecone_state(doc_ids):
    """
    Returns {doc_id: {"lastmod", "content_hash"}} for whatever is currently
    stored in Pinecone. Reads only each doc's first chunk (`{doc_id}_chunk_0`),
    the one chunk always guaranteed to carry a lastmod tag. A missing doc_id in
    the result means it isn't indexed yet.

    Uses query() with a metadata filter rather than fetch(): fetch() always
    returns the full 3072-dim vectors, and doing that for ~15.8k docs every week
    used up the Starter plan's 1 GB/month egress allowance, which blocks *all*
    reads on the index, including the live app's. The query vector is arbitrary;
    the filter alone decides what comes back.
    """
    index = get_index()
    doc_ids = list(doc_ids)
    probe = [1.0] + [0.0] * (EMBEDDING_DIM - 1)
    state = {}

    def record(doc_id, metadata):
        metadata = metadata or {}
        state[doc_id] = {
            "lastmod": metadata.get("lastmod"),
            "content_hash": metadata.get("content_hash"),
        }

    for i in range(0, len(doc_ids), BATCH_SIZE):
        batch = doc_ids[i:i + BATCH_SIZE]
        response = index.query(
            vector=probe,
            top_k=len(batch),
            filter={"doc_id": {"$in": batch}, "chunk_index": {"$eq": 0}},
            include_values=False,
            include_metadata=True,
            namespace=settings.pinecone_namespace,
            _request_timeout=PINECONE_CALL_TIMEOUT,
        )
        for match in response.matches:
            record(match.id.removesuffix("_chunk_0"), match.metadata)

    # Vector search is approximate, so confirm the few that didn't come back
    # with an exact lookup before treating them as new.
    missing = [doc_id for doc_id in doc_ids if doc_id not in state]
    for i in range(0, len(missing), BATCH_SIZE):
        batch = missing[i:i + BATCH_SIZE]
        response = index.fetch(
            ids=[f"{doc_id}_chunk_0" for doc_id in batch],
            namespace=settings.pinecone_namespace,
            _request_timeout=PINECONE_CALL_TIMEOUT,
        )
        for doc_id in batch:
            vector = response.vectors.get(f"{doc_id}_chunk_0")
            if vector is not None:
                record(doc_id, vector.metadata)

    return state


def classify_changes(sitemap_entries, stored_state):
    """
    sitemap_entries: list of {"url", "lastmod", "id"} from the live sitemap.
    stored_state: fetch_pinecone_state() output.
    Returns (new_entries, updated_entries) — unchanged docs are dropped.
    Updated entries also get the stored "content_hash" attached.
    """
    new_entries = []
    updated_entries = []

    for entry in sitemap_entries:
        stored = stored_state.get(entry["id"])

        if stored is None or stored["lastmod"] is None:
            new_entries.append(entry)
        elif stored["lastmod"] != entry["lastmod"]:
            updated_entries.append({**entry, "content_hash": stored["content_hash"]})

    return new_entries, updated_entries
