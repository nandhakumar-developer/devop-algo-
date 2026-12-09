import { isAxiosError } from 'axios'
import { useEffect, useId, useRef, useState } from 'react'
import { webClient } from '@/api/client'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { ChartContext } from '@/lib/trading/chartContract'
import { readIndex } from '@/lib/trading/localMarketAnalysis'
import { kindOf, listScripts, readScript } from '@/lib/trading/openscriptFiles'

type Candle = { close: number; high: number; low: number }
type Message = { id: number; prompt: string; answer: string }

export interface LocalChartAssistantProps {
  getChartContext: () => ChartContext | null
  getCompletedCandles?: () => readonly Candle[]
  onBacktest?: (file: string) => boolean
  apiKey?: string
}

function number(value: number) {
  return value.toLocaleString('en-IN', { maximumFractionDigits: 2 })
}

function chartSummary(chart: ChartContext | null, candles: readonly Candle[]) {
  if (!chart) return 'Load an instrument in the focused chart first.'
  const last = candles.at(-1)
  if (!last) {
    return `${chart.exchange} ${chart.symbol} · ${chart.interval}. Waiting for completed candles.`
  }
  const level = `${chart.exchange} ${chart.symbol} · ${chart.interval}. Last completed close ${number(last.close)}.`
  const recent = candles.slice(-20)
  const previous = recent[0].close
  const change = ((last.close - previous) / previous) * 100
  const high = Math.max(...recent.map((bar) => bar.high))
  const low = Math.min(...recent.map((bar) => bar.low))
  return `${level} Across ${recent.length} completed candles, close change ${number(change)}%, range ${number(low)}–${number(high)}.`
}

function paperPreview(command: string, chart: ChartContext | null) {
  const match = /^(?:paper )?(buy|sell) ([1-9]\d{0,5}) ([a-z0-9][a-z0-9&-]{0,29})$/.exec(command)
  if (!match) return 'For an order preview, enter one side, a share quantity and the exact NSE symbol. Example: paper buy 2 SBIN.'
  const [, side, quantity, symbol] = match
  if (symbol === 'nifty' || symbol === 'nifty50' || chart?.exchange === 'NSE_INDEX') {
    return 'NIFTY 50 and other indices are available for chart analysis. A cash paper order requires an NSE equity symbol.'
  }
  if (chart?.exchange !== 'NSE' || chart.symbol.toLowerCase() !== symbol) {
    return `Load NSE:${symbol.toUpperCase()} on the focused chart before preparing the paper order.`
  }
  const price = chart.last_price
  const estimate = price != null && price > 0 ? ` At the chart price of ₹${number(price)}, estimated value is ₹${number(price * Number(quantity))} before charges.` : ''
  return `Paper order preview · ${side.toUpperCase()} ${quantity} ${chart.symbol} · NSE intraday.${estimate} Review and submit through the normal OpenAlgo ticket only after confirming Analyzer mode.`
}

export function LocalChartAssistant({ getChartContext, getCompletedCandles, onBacktest, apiKey }: LocalChartAssistantProps) {
  const inputId = useId()
  const [input, setInput] = useState('')
  const [messages, setMessages] = useState<Message[]>([])
  const [pending, setPending] = useState<string | null>(null)
  const [working, setWorking] = useState(false)
  const request = useRef<AbortController | null>(null)
  const id = useRef(0)

  useEffect(() => () => request.current?.abort(), [])

  function answer(prompt: string, response: string) {
    const message = { id: ++id.current, prompt, answer: response }
    setMessages((items) => [...items.slice(-19), message])
  }

  async function send() {
    const prompt = input.trim()
    if (!prompt || request.current || working) return
    setInput('')
    setPending(null)
    const command = prompt.toLowerCase().replace(/\s+/g, ' ').replace(/[?.!]$/, '')
    const chart = getChartContext()
    const explicitOrder = /^paper (buy|sell) ([1-9]\d{0,4}) ([a-z0-9][a-z0-9&-]{0,29}) at (\d{1,5}(?:\.\d{1,2})?)$/.exec(command)
    if (explicitOrder) {
      const [, side, quantity, symbol, limit] = explicitOrder
      if (['banknifty', 'nifty', 'nifty50'].includes(symbol)) {
        answer(prompt, 'The index is available for analysis. This Analyzer command requires an NSE cash symbol.')
        return
      }
      setWorking(true)
      try {
        const { data } = await webClient.post<{ status: string; mode: string; orderid?: string }>('/agent/api/paper-order', {
          symbol: symbol.toUpperCase(),
          side: side.toUpperCase(),
          quantity: Number(quantity),
          limit,
          request_id: crypto.randomUUID().replace(/-/g, ''),
        })
        answer(prompt, data.status === 'success' && data.mode === 'analyze' && data.orderid
          ? `Analyzer accepted order ${data.orderid}. Check the Analyzer order book for fill status.`
          : 'Paper order status could not be confirmed. Check the Analyzer order book before retrying.')
      } catch (error) {
        if (isAxiosError(error) && [404, 405].includes(error.response?.status ?? 0)) {
          answer(prompt, 'The Analyzer command route is unavailable. OpenAlgo must load the server update before chat can submit paper orders.')
        } else if (isAxiosError(error) && [400, 403, 409].includes(error.response?.status ?? 0)
            && typeof error.response?.data?.message === 'string') {
          answer(prompt, error.response.data.message)
        } else {
          answer(prompt, 'Paper order status could not be confirmed. Check the Analyzer order book before retrying.')
        }
      } finally {
        setWorking(false)
      }
      return
    }
    const index = /\b(?:bank\s*n+n?ifty|nifty\s*bank)\b/.test(command) ? 'BANKNIFTY'
      : /\bnifty\s*50\b/.test(command) ? 'NIFTY' : null
    if (index && !/^(?:paper )?(?:buy|sell)\b/.test(command)) {
      if (!apiKey) {
        answer(prompt, 'Connect Shoonya through OpenAlgo to load recent index candles.')
        return
      }
      const controller = new AbortController()
      request.current = controller
      setWorking(true)
      try {
        const reading = await readIndex(index, apiKey, controller.signal)
        if (!controller.signal.aborted) {
          answer(prompt, `${reading}\nNews attribution requires a verified announcement. This reading uses OpenAlgo market data.`)
        }
      } catch {
        if (!controller.signal.aborted) answer(prompt, 'OpenAlgo did not return usable index candles. Check the Shoonya connection and try again.')
      } finally {
        request.current = null
        if (!controller.signal.aborted) setWorking(false)
      }
      return
    }
    if (/^(?:analy[sz]e(?: this)?(?: chart)?|status)$/.test(command)) {
      answer(prompt, command === 'status'
        ? `Local commands are ready. ${chart ? `Focused chart ${chart.exchange}:${chart.symbol}.` : 'Waiting for the focused chart.'}`
        : chartSummary(chart, getCompletedCandles?.() ?? []))
      return
    }
    if (/^(?:paper )?(?:buy|sell)\b/.test(command)) {
      answer(prompt, paperPreview(command.replace(/\bnifty 50$/, 'nifty50'), chart))
      return
    }
    const backtest = /^backtest (.+)$/.exec(command)
    if (!backtest || !onBacktest) {
      answer(prompt, 'Try “analyze chart”, “paper buy 2 SBIN” or “backtest YOUR_STRATEGY_FILE”.')
      return
    }

    const controller = new AbortController()
    request.current = controller
    try {
      const file = (await listScripts(controller.signal)).find((script) => script.file.toLowerCase() === backtest[1])
      if (!file || await kindOf(await readScript(file.file, controller.signal)) !== 'strategy') {
        answer(prompt, 'Enter the exact saved OpenScript strategy filename. A study needs strategy entry and exit rules before it can be backtested.')
        return
      }
      if (!controller.signal.aborted) {
        setPending(file.file)
        answer(prompt, `Run ${file.file} in OpenAlgo’s Backtest panel using the focused chart?`)
      }
    } catch {
      if (!controller.signal.aborted) answer(prompt, 'OpenAlgo could not read the saved strategy. Check the OpenScript panel and try again.')
    } finally {
      request.current = null
    }
  }

  return (
    <>
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto px-3 py-3 text-sm" role="log" aria-label="Local assistant conversation">
        <p className="text-xs text-muted-foreground">Try “why is Bank Nifty up?” or “analyze chart”. An exact command such as “paper buy 2 SBIN at 750” requests an Analyzer order.</p>
        {messages.map((message) => (
          <div key={message.id} className="space-y-1 break-words">
            <p className="font-medium">{message.prompt}</p>
            <p className="whitespace-pre-line text-muted-foreground">{message.answer}</p>
          </div>
        ))}
        {pending && (
          <Button type="button" size="sm" onClick={() => {
            if (onBacktest?.(pending)) setPending(null)
            else answer('Backtest', 'Load a chart before starting the backtest.')
          }}>Run backtest</Button>
        )}
      </div>
      <form className="shrink-0 space-y-2 border-t border-border px-3 py-2.5" onSubmit={(event) => {
        event.preventDefault()
        void send()
      }}>
        <label htmlFor={inputId} className="text-xs font-medium">Local chart command</label>
        <div className="flex gap-2">
          <Input id={inputId} value={input} onChange={(event) => setInput(event.target.value)} maxLength={240} />
          <Button type="submit" size="sm" disabled={!input.trim() || working}>Send</Button>
        </div>
      </form>
    </>
  )
}
