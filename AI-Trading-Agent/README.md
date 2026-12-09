# NSE Paper Desk

This Windows application runs a Python supervisor and a Streamlit dashboard alongside an existing OpenAlgo installation. It uses OpenAlgo to read Shoonya data and keeps paper accounts, executions, models and audit records in a separate local SQLite database. The initial account starts with ₹10,000 in virtual capital. It never opens a broker order route.

## Start on Windows

From this directory in PowerShell, use the existing agent virtual environment or create it on a fresh installation.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
```

If `.env` already exists, retain it. Enter the OpenAlgo application API key in this project's `.env` with a local editor. Save only the OpenAlgo key. Keep Shoonya login credentials in OpenAlgo. Avoid copying the key into chat, screenshots or terminal commands. The API and stream default to `http://127.0.0.1:5000` and `ws://127.0.0.1:8765`. If the existing OpenAlgo instance uses the local HTTPS proxy, configure both URLs and its local CA path in `.env`. The app verifies TLS and restricts URLs to local OpenAlgo names.

```powershell
.\.venv\Scripts\python.exe agent.py --inspect
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start.ps1
```

Open [NSE Paper Desk](http://127.0.0.1:8501). Keep OpenAlgo running during the session. The dashboard and worker continue after PowerShell or Codex closes. The launcher prints their process IDs. The worker reads `.env` at process start.

For Windows Task Scheduler, create an at-logon task under your Windows user with program `powershell.exe` and arguments `-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "C:\full\path\to\AI-Trading-Agent\start.ps1" -Watch`. Set the task to avoid starting a second instance. The launcher then restarts a worker or dashboard that exits. After a worker restart, existing positions remain protected when fresh quotes become available and new automatic entries require the operator to start or resume them. This installation did not register an at-logon task.

To shut down the desk, use **Stop and flatten** and wait for **STOPPED** with zero open positions. If the session is unavailable, the worker holds the close request until the next eligible quote. Once flat, stop the agent processes if desired. Closing the dashboard alone leaves the worker running. Sleep, Windows shutdown and a disconnected feed interrupt protection until connectivity returns.

## First paper session

1. Run the inspection command. Check Shoonya WebSocket authentication and the NSE calendar, a fresh market-data tick during trading hours, the watchlist and at least one historical response. [OpenAlgo WebSocket protocol](https://docs.openalgo.in/api-documentation/v1/websockets), [OpenAlgo market timings](https://docs.openalgo.in/api-documentation/v1/utilities-api/timings)
2. In **Market data history**, queue a six-, nine- or twelve-month backfill for the watchlist, or import compatible CSVs you trust. The import schema uses epoch seconds in `timestamp` plus `open,high,low,close,volume`. Inspect actual coverage and missing bars before comparing results. OpenAlgo may return shorter broker coverage. [OpenAlgo History API](https://docs.openalgo.in/api-documentation/v1/data-api/history), [Historify](https://docs.openalgo.in/new-features/historify)
3. Queue training in **Models and learning**. Training and strategy backtests run outside market hours under a memory gate. Validation uses expanding chronological folds, separate calibration data and a prediction-horizon embargo. A model must meet observed after-cost thresholds before activation.
4. In **Strategies and backtests**, backtest the strategy versions you intend to use, then enable eligible versions. The backtest waits until the next candle open, applies gap-aware stops, spread, slippage and fees, and applies shared cash, risk and exposure limits to completed trade opportunities. Its candle-based liquidity model and realized drawdown are approximations.
5. In **Automatic paper trading**, select the account and start. Use **Pause new entries** to leave protective monitoring active. **Emergency stop** cancels entries and requests a flat book.

The default calendar uses the official 2026 NSE cash-market trading holidays and requires agreement from the OpenAlgo per-date session endpoint. It rejects sessions with nonstandard hours and dates outside verified 2026 coverage. [NSE 2026 cash-market holidays](https://nsearchives.nseindia.com/content/circulars/CMTR71775.pdf), [NSE market timings](https://betanseapi.nseindia.com/static/market-data/market-timings)

## Paper Desk Chat

Open [Paper Desk Chat](http://127.0.0.1:8501/?view=chat). Commands are interpreted locally. The OpenAlgo Agent page uses its own model provider settings.

| Command | Result |
| --- | --- |
| `status` | Read the worker heartbeat and feed status. |
| `show market` or `analyze NIFTY 50` | Read stored market quotes and available completed-candle analysis. |
| `analyze SBIN` | Show available VWAP, RSI, support, resistance, regime and patterns. |
| `buy 2 SBIN stop 750 target 820` | Prepare a paper buy for confirmation, subject to risk and fresh data. |
| `sell 2 SBIN` or `sell 2 SBIN at 810` | Prepare a paper exit for confirmation from an existing position. |
| `backtest EMA crossover` or `backtest #1` | Prepare a backtest of a saved strategy. Confirming queues the work and displays the result when the worker finishes. |
| `show positions` or `performance` | Read positions or realized after-cost results for the selected paper account. |
| `start agent`, `pause agent`, `resume agent`, or `stop agent` | Preview an automation control for confirmation. |

NIFTY 50 is available for analysis when data exists. Paper order tickets require an eligible NSE cash instrument. Backtests measure historical behavior using the configured simulated costs. Reviewing results requires historical candles, and automatic paper entries require a validated model and strategy.

## How execution and records work

- The simulator models market, limit, stop-limit and stop-market orders. Limit orders require displayed liquidity and trade strictly through their limit, with fill sizes limited to a fraction of displayed depth. Market and protective orders may estimate spread from the last traded price when top-of-book is unavailable. Every entry is long-only and risk checked at admission and fill. All fees are configurable simulation assumptions.
- SQLite stores cash and prices in integer paise. The order, trade, position, signal and prediction views provide server-side filter, sort and paging controls, record inspection and CSV exports of the displayed page.
- The immutable histories retain original fills, trades, forecasts and outcomes. A validated historical candle correction adds an overlay, pauses automation if running and invalidates existing approvals. Directly downloaded 5m or 15m history may need its own correction when the underlying minute series is revised. Trade correction statements and note revisions are attached to the original record.
- The worker writes paper data, model artifacts and a rotating log under `data\`. You can set the `PAPER_DATA_DIR` environment variable **before launching both processes** to use a separate nonsynced local folder. If this project is in a synchronized OneDrive folder, configure a nonsynced directory for records and keep the API key out of any shared or synced copy.
- OpenAlgo Analyzer status is read-only. The local simulator works independently of Analyzer mode. [OpenAlgo Analyzer status](https://docs.openalgo.in/api-documentation/v1/accounts-api/analyzer-status)

## Verification

```powershell
$agentTestPath = 'data/pytest-' + [guid]::NewGuid().ToString('N')
.\.venv\Scripts\python.exe -m pytest -q --basetemp $agentTestPath
.\.venv\Scripts\python.exe agent.py --integrity
```

The suite uses separate databases, test candles and mocked transport. The integrity command checks SQLite, foreign keys, cash flows, order fills, position quantities and trade P&L. See [PROJECT_STATUS.md](PROJECT_STATUS.md) for the most recent workstation inspection and verification results.
