export function formatSourceSubtitle(source) {
  const section = (source?.section_path || '').trim() || '未分类'
  const location = (source?.location || '').trim()
  return location ? `${section} · ${location}` : section
}

const CHANNEL_LABELS = { hybrid: '混合检索', vector: '语义检索', lexical: '词面检索' }

export function formatChannelLabel(trace) {
  const mode = trace?.channels?.mode
  const base = CHANNEL_LABELS[mode] || ''
  if (!base) return ''
  const label = mode === 'lexical' && trace.channels.lexical?.fallback
    ? `${base}（兼容模式）`
    : base
  return trace?.channels?.rerank?.applied ? `${label} · Rerank` : label
}

export function getThresholdHint({
  channels = 'hybrid',
  rerankEnabled = true,
  rerankAvailable = false,
  embeddingDegraded = false,
} = {}) {
  if (rerankEnabled && rerankAvailable) {
    return '推荐阈值 0.25–0.45（当前已启用 Rerank 精排，按语义相关分判定）'
  }
  if (channels === 'vector') {
    return embeddingDegraded
      ? '推荐阈值 0.20–0.35（当前向量处于本地哈希降级模式，区分度较弱）'
      : '推荐阈值 0.45–0.65（语义向量相似度判定）'
  }
  if (channels === 'lexical') {
    return '推荐阈值 0.25–0.40（词面覆盖率校准，0.30 左右适合平衡召回与拒答）'
  }
  return '推荐阈值 0.30–0.50（混合检索绝对分校准；启用可用 Rerank 后推荐 0.25–0.45）'
}

export function getEvidenceNotices(trace) {
  const notices = []
  const expandedCount = Number(trace?.context_expansion?.expanded_count || 0)
  if (expandedCount > 0) {
    notices.push({
      type: 'info',
      text: `已自动补齐 ${expandedCount} 处同章节上下文`,
    })
  }
  if (trace?.low_confidence) {
    notices.push({
      type: 'warning',
      text: '参考资料相关度偏低，建议核对原文片段',
    })
  }
  return notices
}
