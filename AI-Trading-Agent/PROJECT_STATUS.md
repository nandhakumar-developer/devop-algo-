# Project status

## Workstation and installation inspection

| Item | Observed result |
| --- | --- |
| Existing project | The OpenAlgo checkout contains its own agent and strategy hosting code. The inspected project directories contained no separate NSE paper desk. This implementation is isolated in `AI-Trading-Agent`. The existing modification to `scripts/start-local.ps1` was present before the work. |
| OpenAlgo version | Source checkout **2.0.3.6** in `utils/version.py`. A serving process could not be identified on the expected port. |
| Python and dependencies | Python **3.12.10**. The isolated environment installs OpenAlgo SDK **2.4.1**, Pandas **2.3.3**, Streamlit **1.68.0**, XGBoost **3.4.1**, scikit-learn **1.9.1**, NumPy, Plotly, Pytest, psutil and Pydantic. `pip check` passed. The original OpenAlgo virtual environment was inspected read-only. |
| Hardware | Intel Core i3-1215U, eight logical CPUs, **8,301,043,712 bytes** physical RAM and **218,871,586,816 bytes** free disk space at inspection. |
| Read-only connectivity | The HTTP check to `127.0.0.1:5000` failed both from the sandbox and from an approved loopback check. The previously configured local HTTPS address also failed in the initial probe. No key was configured in the agent's `.env` at inspection. |
| Shoonya broker | The checkout contains the Shoonya integration. The authenticated broker identity, quotes, stock symbols and historical depth of coverage remain unverified against the user's running service. |
| Intervals | The installed Shoonya adapter maps **1m, 3m, 5m, 10m, 15m, 30m, 1h, 2h, 4h and D**. The app's read-only diagnostic reports the broker's actual intervals when connected. |
| Rate limits | The checkout's local configuration showed an OpenAlgo API limit of **100 requests per second**. The client spaces requests by at least **0.8 seconds**, handles HTTP 429, and chunks broker minute-history requests into at most five calendar days. Shoonya's actual session budget was not measured. |
| WebSocket | Local configuration lists internal port **8765** and reverse-proxied `wss://openalgo.local/ws`. Wire-format checks passed against fixtures. Live stream subscription, exchange timestamps and depth availability require an authenticated session. |
| Analyzer | Status is implemented as a read-only probe. The inspected OpenAlgo route chooses its execution path from a global Analyzer flag at submission time. Separate status and submission calls cannot establish paper-only isolation. Analyzer execution is disabled. |
| Historify and Python hosting | Both blueprints are registered in the checkout under `/historify` and `/python`. Existing Historify records and authenticated feature access were not verified. The desk reads Historify via the documented history source selector when requested and runs its worker separately. |
| Reuse | The new app uses the official SDK, existing REST and WebSocket contracts, the Shoonya adapter's normalized fields and the local OpenAlgo market calendar endpoint. No original OpenAlgo service files, databases, credentials or settings were modified. |

The initial read-only probe and offline tests submitted zero broker orders. [OpenAlgo Python SDK](https://docs.openalgo.in/trading-platform/python), [OpenAlgo rate limiting](https://docs.openalgo.in/api-documentation/v1/rate-limiting), [OpenAlgo Intervals](https://docs.openalgo.in/api-documentation/v1/data-api/intervals), [OpenAlgo Analyzer](https://docs.openalgo.in/api-documentation/v1/accounts-api/analyzer-status), [OpenAlgo Historify](https://docs.openalgo.in/new-features/historify)

## Validation on this PC

- The dashboard and worker started independently at `http://127.0.0.1:8501`. Edge displayed the ₹10,000 account, the degraded feed state and the manual paper ticket. The ticket reported that a fresh Shoonya quote was required.
- **26 automated tests passed.** Coverage includes sizing and exposure behavior, concurrent duplicate-order protection, partial fills and exits, stop orders, pause protection, stale-data gates, account resets, numerical indicator references, no-future-data checks, training, backtest capital replay, protocol fixtures, immutable corrections, chart rendering and page navigation.
- The production SQLite integrity check returned `ok`, with zero foreign-key, account cash, order fill, position quantity or trade P&L discrepancies. The paper database held zero order records when inspected.
- One idle snapshot measured **94 MiB worker RSS** and **150 MiB Streamlit RSS** after rendering, excluding browser memory. The worker reported **587 MiB system memory available** in that snapshot. Connected-session and training peak RAM were not measured.

## Evidence still required for connected operation

Add the OpenAlgo key privately and make its local endpoint reachable. Run `agent.py --inspect` during an NSE session to confirm Shoonya authentication, live ticks, quotes, candles, interval support, Analyzer status and any Historify coverage. No authentic historical data has been downloaded, and no model or strategy trained solely on fixtures is approved in the operating database. Real-data model and strategy validation must pass before automatic paper trading.

The compiled calendar supports standard 2026 NSE cash sessions and requires positive confirmation from OpenAlgo. Annual calendar coverage and any special sessions must be verified before extending that gate. [NSE 2026 cash-market holiday circular](https://nsearchives.nseindia.com/content/circulars/CMTR71775.pdf)
