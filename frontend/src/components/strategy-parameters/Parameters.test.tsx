import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, it, vi } from 'vitest'
import { webClient } from '@/api/client'
import { useThemeStore } from '@/stores/themeStore'
import { DeployParameters, templateInputs } from './DeployParameters'
import { newStrategy, type Template } from './model'
import ParameterPage from './ParameterPage'

vi.mock('@/api/client', () => ({ webClient: { request: vi.fn() } }))

vi.mock('@/lib/trading/openscriptFiles', () => ({
  listScripts: async () => [{ file: 'apex.oscript' }],
  readScript: async () => 'strategy',
  kindOf: async () => 'strategy',
  compileSource: async (file: string) => ({
    ok: true,
    program: JSON.stringify(file === 'buysell_template.oscript' ? managedProgram : program),
  }),
}))
vi.mock('@/lib/trading/instrumentFacts', () => ({
  factsFor: async (symbol: string) => ({ lotSize: symbol === 'SBIN' ? 1 : 2, tickSize: 0.05 }),
}))
vi.mock('@/components/trading/InstrumentPicker', () => ({
  InstrumentPicker: ({ symbol }: { symbol: string }) => (
    <output aria-label="Symbol">{symbol}</output>
  ),
}))

const program = {
  meta: { strategy: { qty: { input: 'size' }, qtyType: 'units' } },
  inputs: [{ key: 'size', kind: 'number', default: 1, min: 1, max: 10 }],
}
const managedProgram = {
  meta: { strategy: { qty: { input: 'tradeQty' }, qtyType: 'units' } },
  inputs: [
    { key: 'tradeQty', kind: 'number', default: 3, min: 1, max: 10 },
    { key: 'externalManaged', kind: 'bool', default: false },
    { key: 'templateRisk', kind: 'bool', default: false },
  ],
}
const chart = { symbol: 'TEST', exchange: 'NSE', interval: '5m' }

function Workflow() {
  return (
    <>
      <ParameterPage kind="strategy" />
      <DeployParameters strategies={['apex.oscript']} chart={chart} deploy={vi.fn()} />
    </>
  )
}

it('saves a nested stop to the open Deploy selector and restores a named strategy', async () => {
  const rows: Template[] = []
  vi.mocked(webClient.request).mockImplementation(async ({ url, method, data }) => {
    const kind = url?.endsWith('/stop') ? 'stop' : 'strategy'
    if (method === 'POST') {
      const row: Template = {
        ...data,
        kind,
        id: String(rows.length + 1),
        updated_at: '2026-12-23T04:00:00Z',
        version: 1,
      }
      rows.push(row)
      return { data: { data: row } }
    }
    return { data: { data: rows.filter((row) => row.kind === kind) } }
  })
  const user = userEvent.setup()
  render(<Workflow />)
  await user.selectOptions(screen.getByLabelText('Stop Strategy for Target 1'), 'custom')
  const stop = screen.getByRole('dialog', { name: 'Custom Stop Strategy Parameters' })
  await user.clear(within(stop).getByLabelText('Breakeven Profit Trigger'))
  await user.type(within(stop).getByLabelText('Breakeven Profit Trigger'), '6')
  await user.click(within(stop).getByRole('button', { name: 'Save as Template' }))
  const naming = screen.getByRole('dialog', { name: 'Save Stop Strategy Template' })
  await user.type(within(naming).getByLabelText('Template Name'), 'Break Six')
  await user.click(within(naming).getByRole('button', { name: 'Save', exact: true }))
  await user.click(within(stop).getByRole('button', { name: 'OK' }))
  expect(screen.getByLabelText('Stop Strategy for Target 1')).toHaveValue('1')
  await within(screen.getByLabelText('Entry Strategy')).findByRole('option', {
    name: 'apex.oscript',
  })
  await user.selectOptions(screen.getByLabelText('Entry Strategy'), 'apex.oscript')
  await user.click(screen.getByRole('button', { name: 'Save as Template' }))
  const strategy = screen.getByRole('dialog', { name: 'Save Strategy Template' })
  await user.type(within(strategy).getByLabelText('Template Name'), 'One Target')
  await user.click(within(strategy).getByRole('button', { name: 'Save', exact: true }))
  const deploy = screen.getByLabelText('Custom Strategy Template')
  await within(deploy).findByRole('option', { name: 'One Target' })
  await user.selectOptions(deploy, '2')
  await user.click(screen.getByRole('button', { name: 'Review Parameters' }))
  const review = screen.getByRole('dialog', { name: 'Review Parameters' })
  expect(within(review).getByText('Stop Strategy Break Six')).toBeInTheDocument()
  expect(within(review).getByText(/Profit Trigger 6/)).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Deploy', hidden: true })).toBeDisabled()
  expect(rows).toHaveLength(2)
  expect(
    vi
      .mocked(webClient.request)
      .mock.calls.every(
        ([request]) =>
          request?.method === 'GET' || request?.url?.startsWith('/api/strategy-parameters/')
      )
  ).toBe(true)
})

it.each([
  { symbol: 'BANKNIFTY', exchange: 'NSE_INDEX', index: true },
  { symbol: 'SBIN', exchange: 'NSE', index: false },
])('handles managed deployment from a $exchange:$symbol chart', async (instrument) => {
  const previous = useThemeStore.getState().appMode
  useThemeStore.setState({ appMode: 'analyzer' })
  const deploy = vi.fn().mockResolvedValue(undefined)
  const target = { ...newStrategy().targets[0], loss: 5 }
  const row: Template = {
    id: 'managed',
    kind: 'strategy',
    name: 'TEST_3TARGET_3STEP',
    version: 1,
    updated_at: '2026-12-23T04:00:00Z',
    config: {
      ...newStrategy(),
      quantity: 3,
      units: 'Points',
      entryStrategy: 'buysell_template.oscript',
      targets: [10, 20, 30].map((profit) => ({ ...target, profit })),
    },
  }
  vi.mocked(webClient.request).mockImplementation(async ({ url }) => ({
    data: url?.endsWith('/template-capability')
      ? { available: true }
      : { data: url?.endsWith('/strategy') ? [row] : [] },
  }))
  try {
    const currentChart = { ...chart, symbol: instrument.symbol, exchange: instrument.exchange }
    const user = userEvent.setup()
    render(
      <DeployParameters
        strategies={['buysell_template.oscript']}
        chart={currentChart}
        deploy={deploy}
      />
    )
    const selector = screen.getByLabelText('Custom Strategy Template')
    await within(selector).findByRole('option', { name: row.name })
    await user.selectOptions(selector, 'managed')
    if (instrument.index) {
      expect(screen.getByText('Select a tradable instrument. The current chart shows an index.'))
        .toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Deploy' })).toBeDisabled()
      expect(deploy).not.toHaveBeenCalled()
      return
    }
    await vi.waitFor(() => expect(screen.getByRole('button', { name: 'Deploy' })).toBeEnabled())
    await user.click(screen.getByRole('button', { name: 'Deploy' }))
    await vi.waitFor(() =>
      expect(deploy).toHaveBeenCalledWith({
        ...currentChart,
        product: 'MIS',
        file: 'buysell_template.oscript',
        templateId: 'managed',
        templateVersion: 1,
        inputs: { tradeQty: 3, externalManaged: true, templateRisk: false },
      })
    )
  } finally {
    useThemeStore.setState({ appMode: previous })
  }
})

it('links a legacy template once, then deploys its quantity over the default script input', async () => {
  let row: Template = {
    id: 'legacy',
    name: 'Four Units',
    version: 1,
    kind: 'strategy',
    updated_at: '2026-12-23T04:00:00Z',
    config: {
      ...newStrategy(),
      quantity: 4,
      targets: [{ ...newStrategy().targets[0], quantity: 4 }],
    },
  }
  const deploy = vi.fn().mockResolvedValue(undefined)
  vi.mocked(webClient.request).mockImplementation(async ({ url, method, data }) => {
    if (method === 'PATCH') {
      expect(url).toBe('/api/strategy-parameters/strategy/legacy')
      expect(data.version).toBe(1)
      row = { ...row, config: data.config, version: 2 }
      return { data: { data: row } }
    }
    return { data: { data: url?.endsWith('/stop') ? [] : [row] } }
  })
  const user = userEvent.setup()
  render(<DeployParameters strategies={['apex.oscript']} chart={chart} deploy={deploy} />)
  const selector = screen.getByLabelText('Custom Strategy Template')
  await within(selector).findByRole('option', { name: 'Four Units' })
  await user.selectOptions(selector, 'legacy')
  await user.selectOptions(screen.getByLabelText('Entry Strategy'), 'apex.oscript')
  await user.click(screen.getByRole('button', { name: 'Save Link' }))
  await screen.findByText(/Linked Entry Strategy/)
  await user.click(await screen.findByRole('button', { name: 'Review Parameters' }))
  await user.keyboard('{Escape}')
  await vi.waitFor(() => expect(screen.getByRole('button', { name: 'Deploy' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'Deploy' }))
  await vi.waitFor(() =>
    expect(deploy).toHaveBeenCalledWith({
      file: 'apex.oscript',
      ...chart,
      product: 'MIS',
      inputs: { size: 4 },
    })
  )
})

it('blocks conflicting fixed sizes and quantity inputs which would be omitted by the runner form', () => {
  const config = {
    ...newStrategy(),
    quantity: 20,
    targets: [{ ...newStrategy().targets[0], quantity: 20 }],
  }
  expect(() =>
    templateInputs(config, { meta: { strategy: { qty: 1, qtyType: 'units' } } })
  ).toThrow('fixed quantity of 1')
  expect(() => templateInputs(config, program)).toThrow('outside the linked script')
})
