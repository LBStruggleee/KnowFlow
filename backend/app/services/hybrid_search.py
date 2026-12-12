from typing import Any

from app.models.document_chunk import DocumentChunk
from app.services import rerank_service as rerank_module
from app.services.lexical_search import search_lexical
from app.services.vector_store_service import vector_store_service
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

RRF_K = 60
VALID_CHANNELS = ("vector", "lexical", "hybrid")
INJECTION_MODES = ("off", "downweight", "exclude")
DEFAULT_INJECTION_MODE = "downweight"
DEFAULT_INJECTION_DOWNWEIGHT = 0.5

# Score semantics of the returned hits. score_threshold must be compared
# against a normalized [0, 1] scale, and only two of the three scales carry an
# absolute meaning:
# - vector: 1 - cosine distance, absolute in [0, 1];
# - rrf_fused: the RRF sum divided by the best possible score (top rank in
#   both channels), so a chunk ranked first everywhere scores 1.0 and a
#   single-channel top rank scores 0.5;
# - lexical: FTS bm25 is min-max normalized within the hit batch (a lone hit
#   is always 1.0) and the LIKE fallback emits pure rank positions
#   (1/(rank+1)) — batch-relative, no absolute meaning.
VECTOR_SEMANTICS = "vector_cosine"
RRF_SEMANTICS = "rrf_fused"
LEXICAL_SEMANTICS = "lexical_relative"
RERANK_SEMANTICS = "rerank_score"
LEXICAL_COVERAGE_CAP = 0.85

# Discount applied to lexical-only result sets before a score_threshold
# comparison. Without it, a single lexical hit would trivially pass any
# threshold ("单命中必过阈值" drift). With LEXICAL_ONLY_DISCOUNT = 0.5, a lone
# lexical hit gates at 0.5 — it still clears low thresholds but no longer
# pretends to be a perfect vector match; genuine multi-hit batches keep their
# relative ordering and their best hit gates at 0.5 * best.
LEXICAL_ONLY_DISCOUNT = 0.5


def threshold_score(hits: list[dict[str, Any]], score_semantics: str) -> float:
    """Best hit score on the normalized [0, 1] scale used for score_threshold."""
    if not hits:
        return 0.0
    if score_semantics == RERANK_SEMANTICS:
        return max(float(hit["score"]) for hit in hits)
    if score_semantics == RRF_SEMANTICS:
        if any("calibrated_score" in hit for hit in hits):
            return max(float(hit.get("calibrated_score", hit["score"])) for hit in hits)
        return max(float(hit["score"]) for hit in hits)
    best = max((float(hit["score"]) for hit in hits), default=0.0)
    if score_semantics == LEXICAL_SEMANTICS:
        if any("calibrated_score" in hit for hit in hits):
            return max(
                float(hit.get("calibrated_score", float(hit["score"]) * LEXICAL_ONLY_DISCOUNT))
                for hit in hits
            )
        return best * LEXICAL_ONLY_DISCOUNT
    return best


class HybridResult(BaseModel):
    hits: list[dict[str, Any]]
    trace: dict[str, Any]


def normalize_channels(channels: str) -> str:
    return channels if channels in VALID_CHANNELS else "hybrid"


def fusion_pool_size(top_k: int) -> int:
    return max(top_k * 2, 10)


def fuse_rrf(ranked: list[list[int]], k: int = RRF_K) -> dict[int, float]:
    fused: dict[int, float] = {}
    for ranking in ranked:
        for rank, chunk_id in enumerate(ranking, start=1):
            fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (k + rank)
    return fused


def _empty_channel(skipped: Any = True) -> dict[str, Any]:
    return {"returned": 0, "best": 0.0, "skipped": skipped}


def normalize_injection_mode(mode: str) -> str:
    return mode if mode in INJECTION_MODES else DEFAULT_INJECTION_MODE


def _flagged_chunk_ids(db: Session | None, chunk_ids: list[int]) -> set[int]:
    # ``isinstance`` keeps callers that pass a sentinel (tests) or None from
    # reaching into a session they do not really have; production always passes
    # a real Session.
    if db is None or not isinstance(db, Session) or not chunk_ids:
        return set()
    rows = db.scalars(
        select(DocumentChunk.id).where(
            DocumentChunk.id.in_(chunk_ids),
            DocumentChunk.injection_flag.is_(True),
        )
    )
    return {int(chunk_id) for chunk_id in rows}


def apply_injection_policy(
    db: Session | None,
    hits: list[dict[str, Any]],
    mode: str,
    downweight: float,
) -> tuple[list[dict[str, Any]], int]:
    """Downweight or exclude chunks flagged by the ingestion-time screen.

    Runs after fusion and before the top-k slice so an excluded hit can be
    replaced by the next candidate instead of silently shrinking the result.
    Returns the adjusted hits (re-sorted when downweighting) and how many
    returned candidates were affected.
    """
    policy = normalize_injection_mode(mode)
    if not hits or policy == "off":
        return list(hits), 0

    flagged = _flagged_chunk_ids(db, [int(hit["chunk_id"]) for hit in hits])
    if not flagged:
        return list(hits), 0

    if policy == "exclude":
        kept = [hit for hit in hits if int(hit["chunk_id"]) not in flagged]
        return kept, len(hits) - len(kept)

    adjusted: list[dict[str, Any]] = []
    for hit in hits:
        if int(hit["chunk_id"]) in flagged:
            scaled = {**hit, "score": float(hit["score"]) * downweight}
            if "calibrated_score" in hit:
                scaled["calibrated_score"] = float(hit["calibrated_score"]) * downweight
            adjusted.append(scaled)
        else:
            adjusted.append(hit)
    adjusted.sort(key=lambda hit: float(hit["score"]), reverse=True)
    return adjusted, sum(1 for hit in hits if int(hit["chunk_id"]) in flagged)


def _calibrate_lexical_hits(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    calibrated: list[dict[str, Any]] = []
    for hit in hits:
        if "lexical_coverage" not in hit:
            calibrated.append(hit)
            continue
        score = float(hit["score"]) * LEXICAL_ONLY_DISCOUNT
        coverage_cap = float(hit["lexical_coverage"]) * LEXICAL_COVERAGE_CAP
        calibrated.append({**hit, "calibrated_score": min(score, coverage_cap)})
    return calibrated


def search_hybrid(
    db: Session | None,
    kb_id: int,
    query: str,
    top_k: int = 5,
    channels: str = "hybrid",
    injection_mode: str = DEFAULT_INJECTION_MODE,
    injection_downweight: float = DEFAULT_INJECTION_DOWNWEIGHT,
    rerank: bool = False,
) -> HybridResult:
    mode = normalize_channels(channels)
    policy = normalize_injection_mode(injection_mode)
    pool = fusion_pool_size(top_k)
    vector_hits: list[dict[str, Any]] = []
    lexical_hits: list[dict[str, Any]] = []
    lexical_info: dict[str, Any] = {"returned": 0, "best": 0.0}
    trace: dict[str, Any] = {"mode": mode, "fused_by": "rrf_k60"}
    trace["injection"] = {"mode": policy, "downweight": injection_downweight, "flagged": 0}

    want_lexical = mode in ("lexical", "hybrid")
    if mode in ("vector", "hybrid"):
        vector_hits = vector_store_service.search(kb_id=kb_id, query=query, top_k=pool)
    if want_lexical and db is not None:
        lexical_hits, lexical_info = search_lexical(db, kb_id, query, pool)
    if want_lexical and db is None:
        trace["lexical_skipped"] = "no_db"

    vector_best = max((hit["score"] for hit in vector_hits), default=0.0)
    trace["vector"] = (
        {"returned": len(vector_hits), "best": vector_best}
        if mode in ("vector", "hybrid")
        else _empty_channel()
    )
    trace["lexical"] = (
        {
            "returned": lexical_info["returned"],
            "best": lexical_info["best"],
            **({"fallback": lexical_info["fallback"]} if lexical_info.get("fallback") else {}),
        }
        if want_lexical and db is not None
        else _empty_channel("no_db" if (want_lexical and db is None) else True)
    )

    both_channels = mode == "hybrid" and bool(vector_hits) and bool(lexical_hits)
    if mode == "vector" or (mode == "hybrid" and not lexical_hits):
        score_semantics = VECTOR_SEMANTICS
        candidates = list(vector_hits)
    elif mode == "lexical" or (mode == "hybrid" and not vector_hits):
        score_semantics = LEXICAL_SEMANTICS
        candidates = _calibrate_lexical_hits(lexical_hits)
    else:
        by_id: dict[int, dict[str, Any]] = {}
        vector_scores: dict[int, float] = {}
        lexical_coverages: dict[int, float] = {}
        for hit in vector_hits:
            cid = int(hit["chunk_id"])
            by_id[cid] = hit
            vector_scores[cid] = float(hit["score"])
        for hit in lexical_hits:
            cid = int(hit["chunk_id"])
            by_id[cid] = hit
            if "lexical_coverage" in hit:
                lexical_coverages[cid] = float(hit["lexical_coverage"])
        rankings = [
            [int(hit["chunk_id"]) for hit in vector_hits],
            [int(hit["chunk_id"]) for hit in lexical_hits],
        ]
        fused = fuse_rrf(rankings)
        ordered = sorted(fused, key=lambda chunk_id: fused[chunk_id], reverse=True)
        divisor = 2.0 * (1.0 / (RRF_K + 1))
        score_semantics = RRF_SEMANTICS
        candidates = []
        for chunk_id in ordered:
            rrf_score = fused[chunk_id] / divisor
            vec_s = vector_scores.get(chunk_id, 0.0)
            if lexical_coverages:
                lex_s = lexical_coverages.get(chunk_id, 0.0) * LEXICAL_COVERAGE_CAP
                evidence = max(vec_s, lex_s)
            else:
                evidence = vec_s if chunk_id in vector_scores else rrf_score * LEXICAL_ONLY_DISCOUNT
            calibrated = min(rrf_score, evidence)
            candidates.append(
                {**by_id[chunk_id], "score": rrf_score, "calibrated_score": calibrated}
            )
        trace["calibrated_best"] = max(
            (float(hit["calibrated_score"]) for hit in candidates),
            default=0.0,
        )

    rerank_res = rerank_module.rerank_service.rerank(query, candidates, enabled=rerank)
    trace["rerank"] = {
        "enabled": rerank,
        "applied": rerank_res.applied,
        "outcome": rerank_res.outcome,
        "provider": rerank_res.provider,
        "model": rerank_res.model,
        "candidates": rerank_res.candidates,
        **({"error": rerank_res.error} if rerank_res.error else {}),
    }
    if rerank_res.applied:
        candidates = rerank_res.hits
        score_semantics = RERANK_SEMANTICS
        trace["fused_by"] = f"{trace['fused_by']}+rerank" if both_channels else "rerank"

    trace["score_semantics"] = score_semantics
    hits, flagged = apply_injection_policy(db, candidates, policy, injection_downweight)
    trace["injection"]["flagged"] = flagged
    return HybridResult(hits=hits[:top_k], trace=trace)
