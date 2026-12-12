import { describe, expect, it } from 'vitest'
import { formatChannelLabel, getEvidenceNotices, getThresholdHint } from './sourceFormat'

describe('formatChannelLabel', () => {
  it('labels hybrid mode', () => {
    expect(formatChannelLabel({ channels: { mode: 'hybrid', fused_by: 'rrf_k60' } })).toBe('混合检索')
  })

  it('labels single-channel modes', () => {
    expect(formatChannelLabel({ channels: { mode: 'vector' } })).toBe('语义检索')
    expect(formatChannelLabel({ channels: { mode: 'lexical' } })).toBe('词面检索')
  })

  it('marks LIKE fallback', () => {
    expect(formatChannelLabel({ channels: { mode: 'lexical', lexical: { fallback: 'like' } } })).toBe(
      '词面检索（兼容模式）',
    )
  })

  it('appends Rerank badge when rerank was applied', () => {
    expect(
      formatChannelLabel({ channels: { mode: 'hybrid', rerank: { applied: true } } }),
    ).toBe('混合检索 · Rerank')
    expect(
      formatChannelLabel({ channels: { mode: 'hybrid', rerank: { applied: false } } }),
    ).toBe('混合检索')
  })

  it('returns empty for missing trace', () => {
    expect(formatChannelLabel(null)).toBe('')
    expect(formatChannelLabel({})).toBe('')
    expect(formatChannelLabel({ channels: { mode: 'bogus' } })).toBe('')
  })
})

describe('getThresholdHint', () => {
  it('adapts threshold recommendation to rerank and channel status', () => {
    expect(getThresholdHint({ channels: 'hybrid', rerankEnabled: true, rerankAvailable: true })).toContain('0.25–0.45')
    expect(getThresholdHint({ channels: 'hybrid', rerankEnabled: false, rerankAvailable: false })).toContain('0.30–0.50')
    expect(getThresholdHint({ channels: 'vector', rerankEnabled: false, embeddingDegraded: false })).toContain('0.45–0.65')
    expect(getThresholdHint({ channels: 'vector', rerankEnabled: false, embeddingDegraded: true })).toContain('哈希降级')
    expect(getThresholdHint({ channels: 'lexical', rerankEnabled: false })).toContain('0.25–0.40')
  })
})

describe('getEvidenceNotices', () => {
  it('builds expansion and low confidence notices from trace', () => {
    expect(getEvidenceNotices(null)).toEqual([])
    expect(
      getEvidenceNotices({
        context_expansion: { expanded_count: 2 },
        low_confidence: true,
      }),
    ).toEqual([
      { type: 'info', text: '已自动补齐 2 处同章节上下文' },
      { type: 'warning', text: '参考资料相关度偏低，建议核对原文片段' },
    ])
  })
})
