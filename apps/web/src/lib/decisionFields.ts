type Translate = (zh: string, en: string) => string
const labels = {
  cve_id: ['漏洞编号', 'CVE'], package: ['软件包', 'Package'], product: ['产品', 'Product'],
  product_name: ['产品', 'Product'], vendor: ['厂商', 'Vendor'], ecosystem: ['生态', 'Ecosystem'],
  affected_versions: ['受影响版本', 'Affected versions'], fixed_version: ['修复版本', 'Fixed version'],
  first_fixed_version: ['首个修复版本', 'First fixed version'], severity: ['严重程度', 'Severity'],
  cvss: ['CVSS 评分', 'CVSS score'], cvss_score: ['CVSS 评分', 'CVSS score'],
  cvss_vector: ['CVSS 向量', 'CVSS vector'], cvss_severity: ['CVSS 严重程度', 'CVSS severity'],
  epss: ['EPSS 概率', 'EPSS probability'], epss_probability: ['EPSS 概率', 'EPSS probability'], epss_percentile: ['EPSS 百分位', 'EPSS percentile'],
  known_exploited: ['已知利用记录', 'Known exploitation'], remediation: ['修复建议', 'Remediation'],
  affected_products: ['受影响产品', 'Affected products'], related_cves: ['相关漏洞', 'Related CVEs'],
} as const
const severityLabels: Record<string, [string, string]> = {
  critical: ['严重', 'Critical'], high: ['高', 'High'], medium: ['中', 'Medium'], moderate: ['中', 'Moderate'], low: ['低', 'Low'], none: ['无', 'None'],
}

function scalar(value: unknown, text: Translate): string | null {
  if (typeof value === 'boolean') return value ? text('是', 'Yes') : text('否', 'No')
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : null
  if (typeof value !== 'string') return null
  const item = value.trim()
  return item && !item.startsWith('{') && !item.startsWith('[') ? item : null
}
function format(key: keyof typeof labels, value: unknown, text: Translate): string[] {
  if (Array.isArray(value)) return value.flatMap(item => format(key, item, text))
  const simple = scalar(value, text)
  if (simple !== null) {
    const severity = key === 'severity' || key === 'cvss_severity' ? severityLabels[simple.toLowerCase()] : undefined
    return [severity ? text(...severity) : simple]
  }
  if (!value || typeof value !== 'object') return []
  const row = value as Record<string, unknown>
  if (key === 'cvss' || key === 'cvss_score') return [
    scalar(row.base_score ?? row.baseScore ?? row.score, text),
    scalar(row.vector ?? row.vectorString ?? row.vector_string, text),
  ].filter((item): item is string => item !== null)
  if (key === 'affected_versions') {
    const start = scalar(row.introduced ?? row.versionStartIncluding, text)
    const end = scalar(row.fixed ?? row.versionEndExcluding, text)
    const last = scalar(row.last_affected ?? row.versionEndIncluding, text)
    return [start && `≥ ${start}`, end && `< ${end}`, !end && last && `≤ ${last}`].filter((item): item is string => Boolean(item))
  }
  return []
}

/** Public facts use explicit domain fields; runtime metadata belongs in the task audit. */
export function readerAnswerFields(answer: Record<string, unknown>, text: Translate) {
  return (Object.keys(labels) as Array<keyof typeof labels>).flatMap(key => {
    const values = [...new Set(format(key, answer[key], text))]
    const [zh, en] = labels[key]
    return values.length ? [{ key, label: text(zh, en), values }] : []
  })
}
