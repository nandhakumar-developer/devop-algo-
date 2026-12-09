import { describe, expect, it } from 'vitest'
import { describeIndex } from './localMarketAnalysis'

const start = Date.parse('2026-12-09T09:15:00+05:30') / 1000
const rows = Array.from({ length: 24 }, (_, i) => ({
  timestamp: start + i * 300,
  open: 50000 + i * 10,
  close: 50005 + i * 10,
  high: 50006 + i * 10,
  low: 49999 + i * 10,
}))

describe('index analysis', () => {
  it('uses completed bars and explains why the momentum reads bullish', () => {
    const result = describeIndex('BANKNIFTY', rows, (start + 23 * 300 + 120) * 1000)
    expect(result).toContain('Bullish five-minute setup')
    expect(result).toContain('EMA 21')
    expect(result).toContain('RSI 14')
    expect(result).toContain('50,225')
    expect(result).not.toContain('50,235')
  })

  it('labels a prior session as stale and tests for lack of data', () => {
    expect(describeIndex('BANKNIFTY', rows, (start + 86400) * 1000)).toContain('Wait for fresh data')
    expect(describeIndex('BANKNIFTY', [], start * 1000)).toContain('No completed five-minute bars')
  })
})
