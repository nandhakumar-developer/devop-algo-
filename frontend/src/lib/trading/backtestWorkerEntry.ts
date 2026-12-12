import { foldBacktest } from './backtestFold'
import type { BacktestMessage } from './backtestWorkerProtocol'

self.onmessage = async (event: MessageEvent<BacktestMessage>) => {
  self.postMessage(await foldBacktest(event.data))
}
