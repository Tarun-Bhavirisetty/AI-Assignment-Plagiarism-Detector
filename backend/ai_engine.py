import os
import logging
import chromadb
from ai.embedding_engine import embedding_engine

logger = logging.getLogger(__name__)

# Resolve ChromaDB path relative to backend directory (independent of CWD)
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
CHROMA_DIR = os.path.join(BACKEND_DIR, "chroma_db")
os.makedirs(CHROMA_DIR, exist_ok=True)
chroma_client = chromadb.PersistentClient(path=CHROMA_DIR)
collection = chroma_client.get_or_create_collection(name="uploads_embeddings")

def generate_text_embedding(text_content: str):
    return embedding_engine.generate_embedding(text_content)

def add_to_chroma(upload_id: str, embedding: list, metadata: dict):
    if embedding is None or not upload_id:
        return
    try:
        collection.upsert(
            embeddings=[embedding],
            metadatas=[metadata],
            ids=[str(upload_id)]
        )
    except Exception:
        try:
            collection.add(
                embeddings=[embedding],
                metadatas=[metadata],
                ids=[str(upload_id)]
            )
        except Exception as e:
            logger.warning(f"[ChromaDB] add_to_chroma warning: {e}")

def search_similar(embedding: list, threshold=0.80, n_results: int = 10):
    if embedding is None:
        return {"is_similar": False, "all_candidates": [], "all_metadatas": [], "all_distances": []}

    try:
        count = collection.count()
        if count <= 0:
            return {"is_similar": False, "all_candidates": [], "all_metadatas": [], "all_distances": []}
        k = min(max(1, n_results), count)
        results = collection.query(
            query_embeddings=[embedding],
            n_results=k
        )
    except Exception as e:
        logger.warning(f"[ChromaDB] search_similar warning: {e}")
        return {"is_similar": False, "all_candidates": [], "all_metadatas": [], "all_distances": [], "error": str(e)}

    distances = results.get('distances', [[]])[0] if results.get('distances') else []
    candidates = results.get('ids', [[]])[0] if results.get('ids') else []
    metadatas = results.get('metadatas', [[]])[0] if results.get('metadatas') else []

    if distances:
        distance = distances[0]
        # In ChromaDB (using default squared L2 on normalized vectors), distance = 0 means exact match.
        similarity = max(0.0, min(100.0, 100.0 - (distance * 50.0)))

        return {
            "is_similar": similarity >= (threshold * 100.0),
            "similarity_score": round(similarity, 2),
            "matched_id": candidates[0] if candidates else None,
            "all_candidates": candidates,
            "all_metadatas": metadatas,
            "all_distances": distances
        }
    return {"is_similar": False, "all_candidates": [], "all_metadatas": [], "all_distances": []}

def delete_from_chroma(upload_ids: list):
    """Safely delete vector embeddings from ChromaDB by upload IDs, file basenames, and metadata."""
    if not upload_ids:
        return
    ids_to_del = [str(uid) for uid in upload_ids if uid is not None and str(uid).strip()]
    if not ids_to_del:
        return

    try:
        collection.delete(ids=ids_to_del)
    except Exception as e:
        logger.debug(f"[ChromaDB] delete by ids skipped: {e}")

    # Also clean by metadata where upload_id is stored
    for uid in ids_to_del:
        try:
            if uid.isdigit():
                collection.delete(where={"upload_id": int(uid)})
        except Exception:
            pass
