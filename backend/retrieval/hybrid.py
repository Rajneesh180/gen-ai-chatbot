"""Hybrid retrieval: FAISS semantic search + BM25 keyword search + RRF fusion."""
from __future__ import annotations
import pickle
import threading
from typing import Any, Dict, List, Optional, Tuple
import faiss
import numpy as np
from rank_bm25 import BM25Okapi

from backend.config import (
    BM25_PATH, BM25_SEARCH_K, EMBEDDING_DIMS, EMBEDDING_MODEL,
    FAISS_PATH, FAISS_SEARCH_K, METADATA_PATH, RETRIEVAL_K, RRF_K,
)

_faiss_index: Optional[faiss.IndexFlatIP] = None
_bm25_index: Optional[BM25Okapi] = None
_metadata: Optional[List[Dict[str, Any]]] = None
_local_embed_model = None
_load_lock = threading.Lock()
_embed_lock = threading.Lock()

def _ensure_loaded() -> None:
    global _faiss_index, _bm25_index, _metadata, _local_embed_model
    with _load_lock:
        if _faiss_index is not None:
            return

        # Publish the bundle only after every artifact has been validated.
        # Pickle artifacts must come from a trusted build, never from uploads.
        index = faiss.read_index(str(FAISS_PATH))
        with open(BM25_PATH, "rb") as f:
            bm25 = pickle.load(f)
        with open(METADATA_PATH, "rb") as f:
            metadata = pickle.load(f)
        if (index.d != EMBEDDING_DIMS or not index.ntotal
                or index.ntotal != len(metadata)
                or index.ntotal != bm25.corpus_size):
            raise ValueError("Inconsistent retrieval artifacts; rebuild the index bundle")
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(EMBEDDING_MODEL)
        _bm25_index, _metadata, _local_embed_model = bm25, metadata, model
        _faiss_index = index

def _embed_query(query: str) -> np.ndarray:
    with _embed_lock:
        embeddings = _local_embed_model.encode([query], show_progress_bar=False)
    vec = np.array(embeddings[0], dtype=np.float32).reshape(1, -1)
    norm = np.linalg.norm(vec)
    if vec.shape[1] != EMBEDDING_DIMS or not np.isfinite(vec).all() or norm <= 0:
        raise ValueError('Invalid query embedding')
    return np.ascontiguousarray(vec / norm, dtype=np.float32)

def _faiss_search(query_vec: np.ndarray, k: int) -> List[Tuple[int, float]]:
    scores, indices = _faiss_index.search(query_vec, k)
    results = []
    for idx, score in zip(indices[0], scores[0]):
        if idx >= 0:
            results.append((int(idx), float(score)))
    return results

def _bm25_search(query: str, k: int) -> List[Tuple[int, float]]:
    tokens = query.lower().split()
    scores = _bm25_index.get_scores(tokens)
    top_indices = np.argsort(scores)[::-1][:k]
    return [(int(idx), float(scores[idx])) for idx in top_indices if scores[idx] > 0]

def _rrf_fuse(faiss_results: List[Tuple[int, float]], bm25_results: List[Tuple[int, float]], k: int = RRF_K) -> List[Tuple[int, float]]:
    scores: Dict[int, float] = {}
    if k < 0:
        raise ValueError('RRF constant cannot be negative')
    for results in (faiss_results, bm25_results):
        seen = set()
        for rank, (idx, _) in enumerate(results):
            if idx not in seen:
                scores[idx] = scores.get(idx, 0.0) + 1.0 / (k + rank + 1)
                seen.add(idx)
    ranked = sorted(scores.items(), key=lambda x: (-x[1], x[0]))
    return ranked

def retrieve(query: str, k: int = RETRIEVAL_K, faiss_k: int = FAISS_SEARCH_K, bm25_k: int = BM25_SEARCH_K) -> List[Dict[str, Any]]:
    if not query.strip() or min(k, faiss_k, bm25_k) <= 0:
        raise ValueError('Query and search limits must be nonempty and positive')
    _ensure_loaded()
    query_vec = _embed_query(query)
    faiss_results = _faiss_search(query_vec, faiss_k)
    bm25_results = _bm25_search(query, bm25_k)
    fused = _rrf_fuse(faiss_results, bm25_results)
    results: List[Dict[str, Any]] = []
    for idx, rrf_score in fused[:k]:
        entry = dict(_metadata[idx])
        entry["rrf_score"] = rrf_score
        results.append(entry)
    return results
