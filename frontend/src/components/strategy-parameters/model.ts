import { useEffect, useState } from 'react'
import { webClient } from '@/api/client'

export const units = ['Ticks', 'Points', 'Percentage', 'Currency (INR)']
export const advanced = {
  reverseStop: 'Reverse at Stop',
  reverseTarget: 'Reverse at Target',
  targetChase: 'Target Chase',
  chase: 'Chase',
  chaseIfTouch: 'Chase if Touch',
  stopLimit: 'Stop Limit for Stop Loss',
  mit: 'MIT for Profit',
}
export type Stop = {
  units: string
  trigger: number
  plus: number
  enabled: boolean
  volume: number
  steps: { loss: number; trigger: number; frequency: number }[]
}
export type Target = {
  quantity: number
  loss: number
  profit: number
  selection: string
  stop: Stop | null
}
export type Strategy = {
  entryStrategy?: string
  quantity: number
  tif: string
  units: string
  targets: Target[]
  more: Record<keyof typeof advanced, boolean> & { chaseLimit: number; shadow: string }
}
export type Config = Stop | Strategy
export type Kind = 'stop' | 'strategy'
export type Template = {
  id: string
  kind: Kind
  name: string
  config: Config
  updated_at: string
  version: number
}
export const newStop = (unit = 'Ticks'): Stop => ({
  units: unit,
  trigger: 0,
  plus: 0,
  enabled: false,
  volume: 0,
  steps: [],
})
export const newTarget = (): Target => ({
  quantity: 1,
  loss: 0,
  profit: 0,
  selection: 'none',
  stop: null,
})
export const newStrategy = (): Strategy => ({
  quantity: 1,
  tif: 'DAY',
  units: 'Ticks',
  targets: [newTarget()],
  more: {
    reverseStop: false,
    reverseTarget: false,
    targetChase: false,
    chase: false,
    chaseIfTouch: false,
    stopLimit: false,
    mit: false,
    chaseLimit: 0,
    shadow: 'none',
  },
})
const event = 'openalgo:strategy-parameter-templates'

export async function templatesApi<T>(path: string, method = 'GET', data?: unknown) {
  const response = await webClient.request<{ data: T }>({
    url: `/api/strategy-parameters/${path}`,
    method,
    data,
  })
  if (method !== 'GET') window.dispatchEvent(new Event(event))
  return response.data.data
}

export function useTemplates(kind: Kind) {
  const [rows, setRows] = useState<Template[]>([])
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  useEffect(() => {
    let generation = 0
    function load() {
      const request = ++generation
      void templatesApi<Template[]>(kind)
        .then((items) => {
          if (request === generation) {
            setRows(items)
            setError('')
          }
        })
        .catch((cause) => {
          if (request === generation) setError(String(cause.message ?? cause))
        })
        .finally(() => {
          if (request === generation) setLoading(false)
        })
    }
    load()
    window.addEventListener(event, load)
    window.addEventListener('focus', load)
    return () => {
      generation++
      window.removeEventListener(event, load)
      window.removeEventListener('focus', load)
    }
  }, [kind])
  return { rows, error, loading }
}

export function validate(config: Config): string {
  const nonnegative = (value: number) =>
    Number.isFinite(value) && value >= 0 && value <= 100_000_000
  const positiveInteger = (value: number) =>
    nonnegative(value) && Number.isInteger(value) && value > 0
  if ('targets' in config) {
    if (
      !positiveInteger(config.quantity) ||
      config.targets.some((row) => !positiveInteger(row.quantity))
    )
      return 'Enter positive whole quantities.'
    if (config.targets.reduce((sum, row) => sum + row.quantity, 0) !== config.quantity)
      return 'Target quantities must add up to order quantity.'
    if (
      !nonnegative(config.more.chaseLimit) ||
      config.targets.some((row) => !nonnegative(row.loss) || !nonnegative(row.profit))
    )
      return 'Enter valid non-negative distances.'
    for (const row of config.targets) {
      if (row.stop) {
        const error = validate(row.stop)
        if (error) return error
      }
    }
  } else {
    if (
      ![config.trigger, config.plus].every(nonnegative) ||
      (config.plus && config.plus >= config.trigger)
    )
      return 'Breakeven Plus must be smaller than the profit trigger.'
    if (
      !nonnegative(config.volume) ||
      !Number.isInteger(config.volume) ||
      (config.enabled && !config.volume)
    )
      return 'Enter a positive whole volume trigger to enable the simulated stop.'
    if (
      config.steps.some(
        (row, index) =>
          ![row.loss, row.trigger, row.frequency].every(nonnegative) ||
          !row.loss ||
          !row.frequency ||
          row.trigger <= (config.steps[index - 1]?.trigger ?? 0)
      )
    )
      return 'Trailing steps need positive loss and frequency, with increasing triggers.'
  }
  return ''
}
