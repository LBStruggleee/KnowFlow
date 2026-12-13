from typing import Any

from app.models.document_chunk import DocumentChunk
from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

MIN_EXPAND_TRIGGER_CHARS = 450
MAX_EXPANDED_CHARS = 1200
MAX_OVERLAP_DEDUP_CHARS = 200
MIN_OVERLAP_DEDUP_CHARS = 12


def _dedup_join(left: str, right: str) -> str:
    """Join two adjacent slices while removing overlap from chunk splitting."""
    if not left:
        return right
    if not right:
        return left
    max_overlap = min(len(left), len(right), MAX_OVERLAP_DEDUP_CHARS)
    for overlap in range(max_overlap, MIN_OVERLAP_DEDUP_CHARS - 1, -1):
        if left[-overlap:] == right[:overlap]:
            return left + right[overlap:]
    return f"{left}\n{right}"


def merge_ordered_content(
    prev: str,
    base: str,
    next_text: str,
    max_chars: int = MAX_EXPANDED_CHARS,
) -> str:
    """Merge prev, base, and next_text in document order without ever truncating base."""
    budget = max(max_chars - len(base), 0)
    prev_keep = min(len(prev), budget // 2)
    next_keep = min(len(next_text), budget - prev_keep)
    prev_keep = min(len(prev), budget - next_keep)

    merged = base
    if prev_keep > 0:
        merged = _dedup_join(prev[-prev_keep:], merged)
    if next_keep > 0:
        merged = _dedup_join(merged, next_text[:next_keep])
    return merged


def expand_hits_with_neighbors(
    db: Session | None,
    hits: list[dict[str, Any]],
    *,
    enabled: bool = True,
    injection_mode: str = "downweight",
    min_trigger_chars: int = MIN_EXPAND_TRIGGER_CHARS,
    max_chars: int = MAX_EXPANDED_CHARS,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Expand short retrieval hits with same-section previous/next chunks.

    Neighbors already present in ``hits``, belonging to another section or
    document, or flagged by the ingestion injection screen (unless
    ``injection_mode == "off"``) are skipped.
    """
    copied = [dict(hit) for hit in hits]
    if not enabled or db is None or not isinstance(db, Session) or not copied:
        return copied, {"enabled": enabled, "expanded_count": 0, "skipped_injection": 0}

    hit_ids = [int(hit["chunk_id"]) for hit in copied]
    hit_id_set = set(hit_ids)
    base_chunks = {
        chunk.id: chunk
        for chunk in db.scalars(select(DocumentChunk).where(DocumentChunk.id.in_(hit_ids)))
    }

    needed_pairs: set[tuple[int, int]] = set()
    for hit in copied:
        if len(str(hit.get("content") or "")) >= min_trigger_chars:
            continue
        base_chunk = base_chunks.get(int(hit["chunk_id"]))
        if base_chunk is None:
            continue
        if base_chunk.chunk_index > 0:
            needed_pairs.add((base_chunk.document_id, base_chunk.chunk_index - 1))
        needed_pairs.add((base_chunk.document_id, base_chunk.chunk_index + 1))

    neighbors_by_pos: dict[tuple[int, int], DocumentChunk] = {}
    if needed_pairs:
        neighbor_rows = db.scalars(
            select(DocumentChunk).where(
                tuple_(DocumentChunk.document_id, DocumentChunk.chunk_index).in_(needed_pairs)
            )
        )
        neighbors_by_pos = {
            (chunk.document_id, chunk.chunk_index): chunk for chunk in neighbor_rows
        }

    expanded_count = 0
    skipped_injection = 0

    for hit in copied:
        base_content = str(hit.get("content") or "")
        if len(base_content) >= min_trigger_chars:
            continue
        base_chunk = base_chunks.get(int(hit["chunk_id"]))
        if base_chunk is None:
            continue

        prev_text = ""
        next_text = ""
        for offset, side in ((-1, "prev"), (1, "next")):
            target_idx = base_chunk.chunk_index + offset
            if target_idx < 0:
                continue
            neighbor = neighbors_by_pos.get((base_chunk.document_id, target_idx))
            if neighbor is None:
                continue
            if neighbor.section_id != base_chunk.section_id:
                continue
            if neighbor.id in hit_id_set:
                continue
            if injection_mode != "off" and neighbor.injection_flag:
                skipped_injection += 1
                continue
            if side == "prev":
                prev_text = neighbor.content
            else:
                next_text = neighbor.content

        if not prev_text and not next_text:
            continue
        expanded_text = merge_ordered_content(prev_text, base_content, next_text, max_chars)
        if expanded_text != base_content:
            hit["expanded_content"] = expanded_text
            expanded_count += 1

    return copied, {
        "enabled": True,
        "expanded_count": expanded_count,
        "skipped_injection": skipped_injection,
    }
