from app.models.document import Document
from app.models.document_chunk import DocumentChunk
from app.models.document_section import DocumentSection
from app.models.knowledge_base import KnowledgeBase
from app.services.context_expander import (
    expand_hits_with_neighbors,
    merge_ordered_content,
)
from sqlalchemy.orm import Session


def test_merge_ordered_content_never_truncates_base_and_shifts_unused_budget() -> None:
    prev = "P" * 300
    base = "B" * 80
    next_text = "N" * 20

    merged = merge_ordered_content(prev, base, next_text, max_chars=200)

    assert base in merged
    assert "P" * 100 in merged
    assert "N" * 20 in merged
    assert len(merged) <= 202


def test_merge_ordered_content_deduplicates_chunk_overlap() -> None:
    overlap = "重叠句子超过十二个字符的内容"
    prev = f"前文开始。\n{overlap}"
    base = f"{overlap}中间核心内容。{overlap}"
    next_text = f"{overlap}\n后文继续。"

    merged = merge_ordered_content(prev, base, next_text, max_chars=500)

    assert merged.count(overlap) == 2
    assert "前文开始。" in merged
    assert "后文继续。" in merged


def _seed_section_chunks(db: Session) -> tuple[int, list[DocumentChunk]]:
    kb = KnowledgeBase(name="expand-kb", description="", category="")
    db.add(kb)
    db.flush()
    doc = Document(
        kb_id=kb.id,
        title="讲义",
        file_name="notes.md",
        file_path="/tmp/notes.md",
        file_type="md",
        status="finished",
    )
    db.add(doc)
    db.flush()
    sec1 = DocumentSection(
        document_id=doc.id,
        title="第一节",
        section_path="讲义 / 第一节",
        section_level=1,
        section_order=0,
    )
    sec2 = DocumentSection(
        document_id=doc.id,
        title="第二节",
        section_path="讲义 / 第二节",
        section_level=1,
        section_order=1,
    )
    db.add_all([sec1, sec2])
    db.flush()

    c0 = DocumentChunk(
        kb_id=kb.id,
        document_id=doc.id,
        chunk_index=0,
        content="上一段前置定义。",
        token_count=5,
        section_id=sec1.id,
    )
    c1 = DocumentChunk(
        kb_id=kb.id,
        document_id=doc.id,
        chunk_index=1,
        content="核心命中片段。",
        token_count=5,
        section_id=sec1.id,
    )
    c2 = DocumentChunk(
        kb_id=kb.id,
        document_id=doc.id,
        chunk_index=2,
        content="下一段补充细节。",
        token_count=5,
        section_id=sec1.id,
    )
    c3 = DocumentChunk(
        kb_id=kb.id,
        document_id=doc.id,
        chunk_index=3,
        content="第二节内容不应跨节拼入。",
        token_count=6,
        section_id=sec2.id,
    )
    db.add_all([c0, c1, c2, c3])
    db.commit()
    return kb.id, [c0, c1, c2, c3]


def _hit_from_chunk(chunk: DocumentChunk, score: float = 0.8) -> dict:
    return {
        "chunk_id": chunk.id,
        "document_id": chunk.document_id,
        "kb_id": chunk.kb_id,
        "chunk_index": chunk.chunk_index,
        "content": chunk.content,
        "score": score,
        "section_path": "讲义",
    }


def test_expand_hits_with_neighbors_respects_section_and_existing_hits(db_session: Session) -> None:
    _kb_id, chunks = _seed_section_chunks(db_session)
    _c0, c1, c2, _c3 = chunks

    expanded, trace = expand_hits_with_neighbors(db_session, [_hit_from_chunk(c1)])
    assert trace == {"enabled": True, "expanded_count": 1, "skipped_injection": 0}
    assert expanded[0]["content"] == c1.content
    assert "上一段前置定义。" in expanded[0]["expanded_content"]
    assert "下一段补充细节。" in expanded[0]["expanded_content"]

    expanded2, trace2 = expand_hits_with_neighbors(
        db_session, [_hit_from_chunk(c1), _hit_from_chunk(c2)]
    )
    assert trace2["expanded_count"] == 1
    assert "上一段前置定义。" in expanded2[0]["expanded_content"]
    assert "下一段补充细节。" not in expanded2[0]["expanded_content"]
    assert "expanded_content" not in expanded2[1]


def test_expand_hits_skips_flagged_injection_neighbors_unless_off(db_session: Session) -> None:
    _kb_id, chunks = _seed_section_chunks(db_session)
    c0, c1, _c2, _c3 = chunks
    c0.injection_flag = True
    c0.injection_rules = "override_instruction"
    db_session.commit()

    guarded, trace = expand_hits_with_neighbors(
        db_session, [_hit_from_chunk(c1)], injection_mode="downweight"
    )
    assert trace["skipped_injection"] == 1
    assert "上一段前置定义。" not in guarded[0]["expanded_content"]
    assert "下一段补充细节。" in guarded[0]["expanded_content"]

    unfiltered, trace_off = expand_hits_with_neighbors(
        db_session, [_hit_from_chunk(c1)], injection_mode="off"
    )
    assert trace_off["skipped_injection"] == 0
    assert "上一段前置定义。" in unfiltered[0]["expanded_content"]
