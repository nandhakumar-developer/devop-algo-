import { beforeEach, describe, expect, it, vi } from 'vitest'

const post = vi.fn()
vi.mock('@/api/client', () => ({ apiClient: { post: (...args: unknown[]) => post(...args) } }))

const compileSource = vi.fn()
vi.mock('./openscriptFiles', () => ({
  compileSource: (...args: unknown[]) => compileSource(...args),
}))

const backtest = vi.fn()
const settingsFor = vi.fn((contract: unknown) => ({ contract, inputs: {} }))
vi.mock('openalgo-script', () => ({
  backtest: (...args: unknown[]) => backtest(...args),
  settingsFor: (contract: unknown) => settingsFor(contract),
}))

const runOnWorker = vi.fn()
const workersAvailable = vi.fn(() => true)
vi.mock('./backtestWorker', () => ({
  runOnWorker: (...args: unknown[]) => runOnWorker(...args),
  workersAvailable: () => workersAvailable(),
}))

const factsFor = vi.fn()
vi.mock('./instrumentFacts', () => ({
  factsFor: (...args: unknown[]) => factsFor(...args),
}))

const { clearBacktestCache, runBacktest } = await import('./backtestRun')

/** What the facts route answers, frozen as the helper caches it. */
const FACTS = Object.freeze({
  exchange: 'XX',
  timezone: 'Asia/Kolkata',
  tickSize: 0.05,
  lotSize: 1,
  instrumentType: 'equity',
  hasVolume: true,
  hasOpenInterest: false,
  session: Object.freeze({ start: '09:00', end: '17:00', days: Object.freeze([1, 2, 3, 4, 5]) }),
})

function row(at: number) {
  return {
    timestamp: 1_700_000_000 + at * 60,
    open: 100,
    high: 101,
    low: 99,
    close: 100,
    volume: 5,
  }
}

function aRequest(overrides: Record<string, unknown> = {}) {
  return {
    file: 'x.oscript',
    source: 'strategy("x")',
    symbol: 'AAA',
    exchange: 'XX',
    interval: '1m',
    startDate: '2026-01-01',
    endDate: '2026-02-01',
    apiKey: 'key',
    ...overrides,
  } as Parameters<typeof runBacktest>[0]
}

/** A report the engine or the worker could have answered. */
function aReport(netProfit = 10) {
  return { summary: { netProfit }, trades: [], equity: [], markers: [] }
}

beforeEach(() => {
  clearBacktestCache()
  vi.clearAllMocks()
  workersAvailable.mockReturnValue(true)
  factsFor.mockResolvedValue(undefined)
  compileSource.mockResolvedValue({
    ok: true,
    kind: 'strategy',
    program: '{"openscript":{}}',
    diagnostics: [],
  })
  post.mockImplementation(async (url: string) => {
    if (url === '/history') return { data: { status: 'success', data: [row(0), row(1)] } }
    if (url === '/symbol') {
      return { data: { status: 'success', data: { lotsize: 1, tick_size: 0.05 } } }
    }
    return { data: { status: 'error' } }
  })
})

describe('choosing the thread', () => {
  it('runs on the worker when there is one, and not on the page as well', async () => {
    // Catches the worker being started and its answer thrown away, which shows
    // up as a backtest that is right and twice as slow as before.
    runOnWorker.mockResolvedValue({ ok: true, ranMs: 12, report: aReport(123) })

    const out = await runBacktest(aRequest())

    expect(out.ok).toBe(true)
    expect(out.summary?.netProfit).toBe(123)
    expect(runOnWorker).toHaveBeenCalledTimes(1)
    expect(backtest).not.toHaveBeenCalled()
  })

  it('reports unavailable workers without running the engine on the page', async () => {
    workersAvailable.mockReturnValue(false)
    const out = await runBacktest(aRequest())
    expect(out.problem).toMatch(/requires Web Worker/)
    expect(runOnWorker).not.toHaveBeenCalled()
    expect(backtest).not.toHaveBeenCalled()
  })

  it('reports worker failure without freezing the page with an inline retry', async () => {
    runOnWorker.mockRejectedValue(new Error('the run did not finish in time'))
    const out = await runBacktest(aRequest())
    expect(out.problem).toContain('the run did not finish in time')
    expect(backtest).not.toHaveBeenCalled()
  })
})

describe('a refusal is an answer, not a failure to start', () => {
  it('reports what the worker refused rather than running it again', async () => {
    // THE ONE THAT MATTERS MOST. A run refused before its first bar is the
    // engine's answer and would be the same answer on the page. Treating it as
    // a worker that did not start costs a second full fold, of up to a hundred
    // thousand bars, to be told exactly what we already knew.
    runOnWorker.mockResolvedValue({
      ok: false,
      code: 'OS6023',
      message: 'two cost models at once',
    })

    const out = await runBacktest(aRequest())

    expect(out.ok).toBe(false)
    expect(out.problem).toContain('OS6023')
    expect(backtest).not.toHaveBeenCalled()
  })


})

describe('a run nobody is waiting for', () => {
  it('does not start a second one on the page when it was abandoned', async () => {
    // Catches an abort read as a worker that failed. The run was abandoned
    // because the trader changed instrument, and folding it again on the page
    // is work for an answer that will be discarded, with the freeze that entails.
    const controller = new AbortController()
    runOnWorker.mockImplementation(async () => {
      controller.abort()
      throw new Error('aborted')
    })

    const out = await runBacktest(aRequest({ signal: controller.signal }))

    expect(out.ok).toBe(false)
    expect(backtest).not.toHaveBeenCalled()
  })
})

describe('what is handed across', () => {
  it('sends the parsed program, the converted bars and the instrument facts', async () => {
    // The worker decides nothing, so everything it needs has to be in the
    // message. A field left out is a run that silently differs from the one the
    // page would have done.
    runOnWorker.mockResolvedValue({ ok: true, ranMs: 1, report: aReport() })

    await runBacktest(aRequest({ inputs: { len: 20 } }))

    const sent = runOnWorker.mock.calls[0][0] as {
      program: unknown
      bars: { time: number }[]
      contract: { lotSize: number; tickSize: number }
      inputs: Record<string, unknown>
    }

    expect(sent.program).toEqual({ openscript: {} })
    // Seconds from the history API, milliseconds for the engine.
    expect(sent.bars[0].time).toBe(1_700_000_000_000)
    expect(sent.contract.lotSize).toBe(1)
    expect(sent.contract.tickSize).toBe(0.05)
    expect(sent.inputs).toEqual({ len: 20 })
  })

  it('sends nothing that could not survive being copied to another thread', async () => {
    // A message is structured cloned, which carries plain data and refuses a
    // function or a class instance. Catching it here is cheaper than catching
    // it as a worker that will not accept the message and a run that silently
    // happens on the page every time.
    runOnWorker.mockResolvedValue({ ok: true, ranMs: 1, report: aReport() })

    await runBacktest(aRequest())

    const sent = runOnWorker.mock.calls[0][0]
    expect(() => structuredClone(sent)).not.toThrow()
  })

  it('carries the time the engine took, whichever thread took it', async () => {
    runOnWorker.mockResolvedValue({ ok: true, ranMs: 421, report: aReport() })

    expect((await runBacktest(aRequest())).ranMs).toBe(421)
  })

  it('sends the instrument facts, and a frozen answer still survives the copy', async () => {
    // The worker decides nothing, so the facts have to be in the message. The
    // helper freezes what it caches; a clone of a frozen record works, and this
    // holds that to staying true of what is actually sent.
    factsFor.mockResolvedValue(FACTS)
    runOnWorker.mockResolvedValue({ ok: true, ranMs: 1, report: aReport(), stopped: null })

    await runBacktest(aRequest({ interval: 'D' }))

    const sent = runOnWorker.mock.calls[0][0] as { instrument: Record<string, unknown> }
    expect(sent.instrument).toEqual(
      expect.objectContaining({
        interval: '1D',
        timezone: 'Asia/Kolkata',
        session: { start: '09:00', end: '17:00', days: [1, 2, 3, 4, 5] },
        hasVolume: true,
      })
    )
    expect(() => structuredClone(sent)).not.toThrow()
  })
})
