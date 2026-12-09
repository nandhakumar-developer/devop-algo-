import { apiClient } from '@/api/client'

interface MarketBar {
  timestamp: number
  open: number
  high: number
  low: number
  close: number
}

const IST = 'Asia/Kolkata'
const dateInIndia = new Intl.DateTimeFormat('en-CA', { timeZone: IST })
const timeInIndia = new Intl.DateTimeFormat('en-IN', {
  timeZone: IST, day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})
const INDICES: Record<string, string> = { BANKNIFTY: 'Bank Nifty', NIFTY: 'Nifty 50' }

function ema(closes: number[], period: number) {
  const alpha = 2 / (period + 1)
  return closes.reduce((previous, close) => previous + alpha * (close - previous))
}

function rsi(closes: number[]) {
  const deltas = closes.slice(1).map((price, i) => price - closes[i])
  const gains = deltas.slice(0, 14).reduce((total, value) => total + Math.max(0, value), 0) / 14
  const losses = deltas.slice(0, 14).reduce((total, value) => total + Math.max(0, -value), 0) / 14
  let gain = gains
  let loss = losses
  for (const delta of deltas.slice(14)) {
    gain = (gain * 13 + Math.max(0, delta)) / 14
    loss = (loss * 13 + Math.max(0, -delta)) / 14
  }
  return gain + loss > 0 ? 100 * gain / (gain + loss) : 50
}

function validBar(bar: MarketBar, now: number) {
  return Number.isInteger(bar.timestamp) && bar.timestamp > 946684800 && bar.timestamp * 1000 + 300_000 <= now
    && [bar.open, bar.high, bar.low, bar.close].every((value) => Number.isFinite(value) && value > 0)
    && bar.low <= Math.min(bar.close, bar.open) && bar.high >= Math.max(bar.open, bar.close)
}

export function describeIndex(symbol: string, rows: MarketBar[], now: number) {
  const unique = new Map(rows.filter((bar) => validBar(bar, now)).map((bar) => [bar.timestamp, bar]))
  const bars = [...unique.values()].sort((a, b) => a.timestamp - b.timestamp)
  const label = INDICES[symbol] ?? symbol
  const last = bars.at(-1)
  if (!last) return `No completed five-minute bars came back for ${label} from OpenAlgo.`
  const display = (value: number) => value.toLocaleString('en-IN', { maximumFractionDigits: 2 })
  const asOf = (last.timestamp + 300) * 1000
  const session = dateInIndia.format(asOf)
  const intraday = bars.filter((bar) => dateInIndia.format(bar.timestamp * 1000) === session)
  const prior = bars.slice(0, bars.length - intraday.length).at(-1)
  const change = prior ? (last.close / prior.close - 1) * 100 : (last.close / intraday[0].open - 1) * 100
  const age = now - asOf
  const lines = [
    `${label} · ${display(last.close)} at ${timeInIndia.format(asOf)} IST · ${change > 0 ? '+' : ''}${change.toFixed(2)}% versus ${prior ? 'prior session close' : 'session open'}.`,
  ]
  if (intraday.length < 3 || bars.length < 21) {
    lines.push('Too few completed candles to assess intraday direction.')
  } else {
    const closes = bars.map((bar) => bar.close)
    const fast = ema(closes, 9)
    const slow = ema(closes, 21)
    const momentum = rsi(closes)
    const tone = last.close > fast && fast > slow && momentum >= 55 ? 'Bullish'
      : last.close < fast && fast < slow && momentum <= 45 ? 'Bearish' : 'Mixed'
    const range = intraday.slice(-21, -1)
    lines.push(`${tone} five-minute setup. Close ${last.close >= fast ? 'at or above' : 'below'} EMA 9 (${display(fast)}), EMA 21 ${display(slow)}, RSI 14 ${momentum.toFixed(1)}.`)
    lines.push(`Recent intraday range ${display(Math.min(...range.map((bar) => bar.low)))} to ${display(Math.max(...range.map((bar) => bar.high)))}.`)
  }
  lines.push(age > 600_000
    ? 'The most recent candle is over 10 minutes old. Wait for fresh data before using this as a current reading.'
    : 'This describes recorded price action. A profitable entry requires a defined trade and costs.')
  return lines.join('\n')
}

export async function readIndex(symbol: 'BANKNIFTY' | 'NIFTY', apiKey: string, signal: AbortSignal) {
  const now = Date.now()
  const { data } = await apiClient.post<{ status: string; data?: MarketBar[] }>(
    '/history',
    {
      apikey: apiKey,
      symbol,
      exchange: 'NSE_INDEX',
      source: 'api',
      interval: '5m',
      start_date: dateInIndia.format(now - 5 * 86_400_000),
      end_date: dateInIndia.format(now),
    },
    { signal },
  )
  if (data.status !== 'success' || !Array.isArray(data.data)) throw new Error('Historical data unavailable')
  return describeIndex(symbol, data.data, now)
}
