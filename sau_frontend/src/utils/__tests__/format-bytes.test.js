import { describe, expect, it } from 'vitest'

import { formatBytes, materialSizeBytes, materialSizeLabel } from '../format-bytes'

describe('format-bytes', () => {
  it('renders bytes and MiB without treating bytes as MB', () => {
    expect(formatBytes(90521)).toBe('88.4 KB')
    expect(formatBytes(2 * 1024 * 1024)).toBe('2.00 MB')
    expect(materialSizeLabel({ size_bytes: 90521, filesize: 90521 })).toBe('88.4 KB')
  })

  it('falls back to the legacy MiB column only when bytes are absent', () => {
    expect(materialSizeLabel({ filesize: 0.06 })).toBe('0.06 MB')
    expect(materialSizeBytes({ size_bytes: 90521, filesize: 90521 })).toBe(90521)
    expect(materialSizeBytes({ filesize: 2 })).toBe(2 * 1024 * 1024)
    expect(materialSizeLabel({})).toBe('—')
  })
})
