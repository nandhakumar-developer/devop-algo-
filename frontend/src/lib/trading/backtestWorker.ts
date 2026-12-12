import type { BacktestMessage, BacktestReply } from './backtestWorkerProtocol'

/** Maximum time allowed for the simulation worker. */
const PATIENCE_MS = 60_000

export function workersAvailable(): boolean {
  return typeof Worker !== 'undefined' && typeof URL !== 'undefined'
}

/** A dedicated worker lets cancellation terminate the simulation immediately. */
export function runOnWorker(
  message: BacktestMessage,
  signal?: AbortSignal
): Promise<BacktestReply> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new Error('aborted'))
      return
    }

    let worker: Worker
    try {
      worker = new Worker(new URL('./backtestWorkerEntry.ts', import.meta.url), {
        type: 'module',
      })
    } catch (refused) {
      reject(refused instanceof Error ? refused : new Error('the worker could not be started'))
      return
    }

    let settled = false

    // One place that tears down, so no path can leave a worker running. A
    // worker the page has stopped listening to still holds a thread and the
    // few megabytes of bars that were copied into it.
    const finish = (act: () => void) => {
      if (settled) return
      settled = true
      window.clearTimeout(timer)
      signal?.removeEventListener('abort', onAbort)
      worker.terminate()
      act()
    }

    const onAbort = () => finish(() => reject(new Error('aborted')))

    const timer = window.setTimeout(
      () =>
        finish(() =>
          reject(new Error('the run did not finish in time'))
        ),
      PATIENCE_MS
    )

    worker.onmessage = (event: MessageEvent<BacktestReply>) => {
      finish(() => resolve(event.data))
    }

    // Fired when the worker script itself fails to load or throws at the top
    // level. Without this the promise never settles and the panel shows a run
    // that is running forever.
    worker.onerror = (event) => {
      finish(() => reject(new Error(event.message || 'the run could not be started')))
    }
    worker.onmessageerror = () => {
      finish(() => reject(new Error('the run could not be read back')))
    }

    signal?.addEventListener('abort', onAbort, { once: true })

    try {
      worker.postMessage(message)
    } catch (uncopyable) {
      finish(() =>
        reject(uncopyable instanceof Error ? uncopyable : new Error('the run could not be sent'))
      )
    }
  })
}
