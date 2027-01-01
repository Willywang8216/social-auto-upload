const MIB = 1024 * 1024

export function formatBytes(value) {
  if (!Number.isFinite(value) || value <= 0) return '—'
  if (value < 1024) return `${value} B`
  if (value < MIB) return `${(value / 1024).toFixed(1)} KB`
  return `${(value / MIB).toFixed(2)} MB`
}

export function materialSizeLabel(row) {
  if (Number.isSafeInteger(row?.size_bytes) && row.size_bytes > 0) {
    return formatBytes(row.size_bytes)
  }
  if (Number.isFinite(row?.filesize) && row.filesize > 0) {
    return `${row.filesize} MB`
  }
  return '—'
}

export function materialSizeBytes(row) {
  if (Number.isSafeInteger(row?.size_bytes) && row.size_bytes > 0) {
    return row.size_bytes
  }
  if (Number.isFinite(row?.filesize) && row.filesize > 0) {
    return Math.round(row.filesize * MIB)
  }
  return 0
}
