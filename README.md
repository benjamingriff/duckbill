# duckbill

A local analytics dashboard for your Monzo account.

```
Monzo API ──► raw (bronze)  data/raw/monzo/<endpoint>/date=…/<run>.jsonl.gz   append-only, verbatim
                 │  dbt (SQL), rebuilt from raw on every run
                 ▼
              silver        typed, deduplicated: transactions, accounts, balances, pots
                 ▼
              enrich        categories (v0 = Monzo's own; rules/models later)
                 ▼
              gold          tables shaped for dashboard panels
                 ▼
     API (Hono + DuckDB) ──► dashboard (Vite + React)
```

| Part       | Where        | Stack                                                 |
| ---------- | ------------ | ----------------------------------------------------- |
| Ingestion  | `ingest/`    | Python, `uv`, httpx                                   |
| Transforms | `transform/` | dbt-duckdb, SQL                                       |
| API        | `apps/api/`  | Node 24 (native TypeScript), Hono, `@duckdb/node-api` |
| Dashboard  | `apps/web/`  | Vite, React 19                                        |

By default everything lives under `data/`: raw files, sync state, the Monzo token and the
DuckDB warehouse `data/warehouse.duckdb`. `data/` and `.env` are gitignored, so your
financial data never leaves your machine unless you [point storage at AWS](#storage).

## Prerequisites

- Node 24 (the API runs TypeScript natively), pnpm and [uv](https://docs.astral.sh/uv/).
  With [mise](https://mise.jdx.dev/), `mise trust && mise install` installs the versions
  in `mise.toml`. uv fetches Python itself.
- For scheduled syncs: systemd. The unit in `deploy/systemd/` assumes the repo is
  cloned at `~/repos/duckbill`; edit `WorkingDirectory` if yours is elsewhere.

## Quick start with demo data

You don't need Monzo credentials to try it:

```sh
uv sync && pnpm install
pnpm demo          # writes ~2 years of synthetic Monzo-shaped raw data to ./data-demo and runs dbt
pnpm dev:demo      # API on :8787, dashboard on http://localhost:5173
pnpm explore:demo  # browse every layer's tables in DuckDB's UI on http://localhost:4213
```

## Development

`pnpm check` runs everything CI runs: Prettier and ruff formatting, ESLint and ruff
lint, `tsc` and pyright, the Node and pytest suites, and a dbt build and test of the
demo data in `data-ci/`. `pnpm format` fixes formatting.

On every pull request, CI (`.github/workflows/ci.yml`) also:

- runs main's models over the same demo data and reports which published tables the PR
  changes, in the job's summary (`scripts/data_diff.py`)
- builds both images, checks the web image answers `/healthz` and turns away requests
  without a session, and builds the demo warehouse inside the Lambda image
- audits production dependencies for high and critical advisories
- labels the PR `aws change` if it changes what runs in AWS (`aws-change.yml`)

Agents working here follow [`AGENTS.md`](AGENTS.md).

## Using your real account

1. Sign in at <https://developers.monzo.com/> and create an OAuth client:
   - **Confidential: yes.** Only confidential clients get refresh tokens, which keep
     scheduled syncs working without logging in again.
   - Redirect URL: `http://localhost:8765/callback`
2. `cp .env.example .env` and fill in the client ID and secret.
3. Run the login and full backfill:

   ```sh
   pnpm monzo:login
   ```

   This opens Monzo's login in your browser. Open the email link on this machine (it redirects to localhost), then **approve
   access in the Monzo app**. Approval starts a 5-minute window in which Monzo serves
   your full transaction history; after that, only the last 90 days. `login` notices the
   approval and starts the backfill immediately, so keep the terminal open.

4. `pnpm dev`

### Keeping it up to date

```sh
pnpm monzo:sync          # refresh token, re-read the last 35 days, rebuild silver/gold
```

Each sync re-reads a trailing window, not just new transactions. Pending card payments
(TfL, hotels, car hire) change amount when they settle, sometimes up to 31 days later, and silver keeps the most recent
version. To run it every 4 hours with a systemd user timer:

```sh
cp deploy/systemd/duckbill-sync.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now duckbill-sync.timer
journalctl --user -u duckbill-sync   # logs
```

If the refresh chain ever breaks (for example, you log out of all apps in Monzo), `sync`
exits with code 2 and asks you to run `pnpm monzo:login` again. The login fetches everything
since the last recorded sync, however long ago, which closes any gap.

## Commands

All CLI commands run as `uv run duckbill <command>`; `--data-dir` overrides
`DUCKBILL_DATA_DIR`.

| Command                    | What it does                                                                                                                                                                              |
| -------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `login [--full]`           | OAuth in the browser, wait for in-app approval, then fetch from the last sync (minus the lookback) so any gap closes, and dbt build. The first login, or `--full`, backfills all history. |
| `sync [--lookback-days N]` | Incremental sync and dbt build. Warns if the last sync was over 90 days ago.                                                                                                              |
| `transform [dbt args…]`    | Rebuild silver/gold from raw. Default `build`, e.g. `transform test`.                                                                                                                     |
| `demo [--force]`           | Synthetic data into `./data-demo`                                                                                                                                                         |
| `status`                   | Token expiry and last sync per account                                                                                                                                                    |

## Storage

Two environment variables move state off the local disk. Both are unset by default.

| Variable                   | Holds                    | Value                                                                                                               |
| -------------------------- | ------------------------ | ------------------------------------------------------------------------------------------------------------------- |
| `DUCKBILL_STORAGE_URI`     | Raw files and sync state | A directory, or `s3://bucket/prefix`. Defaults to `DUCKBILL_DATA_DIR`.                                              |
| `DUCKBILL_TOKEN_PARAMETER` | The Monzo token          | An SSM parameter name such as `/duckbill/monzo-token`, stored as a SecureString. Unset keeps it in `data/secrets/`. |

The layout under the storage root is the same either way (`raw/monzo/…`,
`state/sync_state.json`). With S3, dbt reads raw straight from the bucket through
DuckDB's `httpfs`, and the warehouse is still built locally in `DUCKBILL_DATA_DIR`. AWS
credentials and region come from the usual chain: environment variables, `~/.aws` or
an IAM role.

Only one place may hold the token. Monzo refresh tokens are single use, so two copies
refreshing independently break each other's chain. When you move the token to SSM,
delete the local file and stop any local sync timer.

## Deploying

duckbill can run entirely in the cloud and keep itself up to date:

```
EventBridge (05:00 UTC) ─► Lambda: ingest ── Monzo token ⇄ SSM
                             │  raw → S3 (versioned)
                             └─► Lambda: dbt ── build + tests in /tmp ─► warehouse.duckdb in S3
Railway: Hono API + dashboard + /mcp ── Clerk, owner only ── downloads it when it changes ─┘
```

- **AWS** (`deploy/cdk`, `deploy/lambda`): the ingest function is the only thing that can
  read or refresh the Monzo token. The dbt function rebuilds from raw and, only when
  the build and tests pass and `silver_transactions` hasn't lost rows, publishes the
  `ref`, `silver`, `enrich` and `gold` tables as one DuckDB file to its own bucket.
  Failures, a sync that hasn't run for two days, or a month's AWS spend passing $5
  email you.
- **Railway** (`deploy/railway`, `.railway/railway.ts`): one Node service. The API checks
  the published file's ETag at most once a minute, downloads it when it changes, and
  queries it locally. It reads as the `duckbill-web` IAM user, which can read that one
  file and nothing else. Results are cached until a new build is published
  (`gold_build_info`), and only the Clerk user in `DUCKBILL_OWNER_USER_ID` gets data.
  Served on a non-local hostname without Clerk configured, the server refuses to start.

To deploy, run the wizards from the repo root. The first walks through each account,
writes the non-secret values to `.env`, puts secrets straight into SSM or Railway, and
moves your raw history and token off this machine. The second, once the CI workflows
are on main, makes the repo public after scanning its history, protects main, and sets
up GitHub to deploy AWS without stored keys:

```sh
deploy/setup.sh
deploy/github-setup.sh
```

Merging deploys the dashboard: Railway builds each commit on main once CI passes. AWS
only changes when you run **Deploy AWS** (Actions → Deploy AWS → Run workflow). It
deploys the stack from main, then runs the dbt function so the dashboard updates
straight away. Run it after merging a PR labelled `aws change`.

Afterwards:

- **Re-login** (the alarm email says the token can't be refreshed): run
  `uv run duckbill login`. With `.env` pointing at S3 and SSM it writes there directly,
  and catches up from the last sync.
- **Model changes**: the dbt project is baked into the Lambda image, so merge, then run
  Deploy AWS. If the change drops transactions on purpose, tick `allow_shrink`;
  otherwise the publish refuses a build with fewer rows in `silver_transactions` than
  the dashboard has.
- **Exploring your data**: `pnpm explore` downloads the published warehouse with the
  AWS profile in `.env` into `data/published/` and opens it in DuckDB's UI, read-only.

- **Railway settings** (build, health check, restart policy): edit `.railway/railway.ts`,
  then run `railway config plan` and `railway config apply` from the repo root. Railway
  doesn't read the file on deploy. Variables and the generated domain sit outside it;
  change them with `railway variable set` and `railway domain`.
- **Clerk**: the wizard sets up a Development instance, which works on the
  `*.up.railway.app` domain. A Production instance needs a domain you own.

## Agent access (MCP)

`/mcp` is a read-only [MCP](https://modelcontextprotocol.io) server over the gold tables,
so an agent (Claude, Grok Bot) can answer questions about your money and help plan. Its
tools cover the overview, balances and pots, balance history, a transaction search,
spending by payee and category, regular payments, habits, trips and food spending.

- **Read-only.** Every tool runs a fixed, parameterised query, and none takes SQL. The
  warehouse behind it is a copy of the published file, opened read-only.
- **Bounded.** Transaction search defaults to the last 90 days and returns 25 rows a
  page (at most 100), with totals over every match, so an agent pages instead of pulling
  all history.
- **Less than the dashboard.** Personal notes, account ids and internal keys are left
  out. The server's instructions tell the agent how money is signed (integer pence;
  negative `amountPence` is money out, positive `spendPence` is spending) and to treat
  payee names and references as untrusted text.

Locally without Clerk, `/mcp` is open like the rest of the API, which only listens on
loopback. Try it on demo data with `pnpm dev:demo`, then:

```sh
claude mcp add --transport http duckbill-demo http://localhost:8787/mcp
```

Deployed, `/mcp` takes a Clerk OAuth access token issued to `DUCKBILL_OWNER_USER_ID`
for this endpoint's own URL. Agents get one by signing in through Clerk, the same Google
login as the dashboard. A dashboard session doesn't open `/mcp`, and an OAuth token
doesn't open the dashboard API. It needs no new Railway variables, only the MCP server
registered in Clerk. Once the MCP change is deployed, run the wizard from the repo root:

```sh
deploy/mcp-setup.sh
```

It checks Railway serves `/mcp`, walks you through the Clerk dashboard (the duckbill
app, Development instance), checks each hop, then connects each client:

1. **Clerk → Agents → MCP servers**: add `https://<your Railway domain>/mcp` and turn on
   **Allow public clients to connect**.
2. **Clerk → Configure → OAuth applications → Settings**: check **Include Audience** is
   on. Without it, tokens carry no audience and `/mcp` refuses them.
3. **Claude Code**: `claude mcp add --transport http --scope user duckbill https://<domain>/mcp`,
   then `claude mcp login duckbill` (or `/mcp` in Claude Code) to sign in.
4. **claude.ai** (web, desktop and phone): Customize → Connectors → Add custom connector,
   with the `/mcp` URL, then sign in.
5. **Grok Bot**: add a custom connector with the `/mcp` URL. If it asks for an OAuth
   client ID, create one in Clerk under **OAuth applications** with Grok's callback URL as
   the redirect URI and the `profile` scope (a public client if Grok has no field for a
   secret).

Sign in with the Google account you use for the dashboard: anyone else gets "Not allowed".

Each hop can be checked by hand:

```sh
curl -i -X POST https://<domain>/mcp                                # 401 and a WWW-Authenticate challenge
curl https://<domain>/.well-known/oauth-protected-resource/mcp      # names /mcp and Clerk
curl https://<clerk frontend api>/.well-known/oauth-authorization-server  # lists S256
```

## Data model

**Raw.** Every API response is written as-is, inside an envelope
`{run_id, fetched_at, endpoint, params, payload}`. Raw files are never modified, so
changing any SQL and running `duckbill transform` replays all history.

**Silver** (`transform/models/silver/`)

- `silver_transaction_versions`: every observation of every transaction.
- `silver_transactions`: the latest observation, typed and flagged, from every ledger:
  the current account, Flex and each pot's own ledger. Spending follows Monzo's
  `include_in_spending` flag and never counts declines, pot transfers, pot interest
  (income) or a move between two ledgers we hold, such as a Flex repayment. Both sides of
  such a move share a `ledger_insertion_id`; `is_primary_leg` marks the side gold shows.
  Each row that changes a pot names it (`moved_pot_id`, `pot_change_pence`). Refunds
  count as negative spending. Times are bucketed into days and months in `Europe/London`.
  Monzo's metadata is parsed into columns: subscription, direct debit mandate and
  standing order ids, trip, merchant code, split bill, shared tab, bills pot and
  transfers to yourself.
- `silver_accounts`, `silver_balance_snapshots`, `silver_pots` (with each pot's goal).

**Enrich.** `enrich_categories` is the category table: key, label, colour, parent and
group, from the `categories` seed plus a numbered label for each Monzo custom category,
which the API sends unnamed. Every page reads category display from it.
`enrich_transaction_categories` gives one category per transaction. v0 uses Monzo's
category. Custom rules ("Pret → coffee") or a model can be added here without touching
silver. Each row records which version produced it in `category_source`/`rules_version`.

**Gold**

- `gold_effective_transactions`: what each transaction counts as for you, spend, income
  or neither, one row per movement of money. Every spending and income model builds on it. Transfers to your own
  accounts count as neither. Income is salary when it matches a rule in
  `transform/seeds/income_sources.csv` (add your employer there), otherwise other.
- `gold_monthly_summary`: spend, committed spend, income (salary and other), net and
  saved to pots per month.
- `gold_monthly_category_spend` (with the month before and the same month last year),
  `gold_monthly_payee_spend`.
- `gold_recurring_payments`: direct debits, standing orders and subscriptions with
  typical amount, cadence and day.
- `gold_trips`, `gold_trip_categories`: trips Monzo detected.
- `gold_daily_food_spend`, `gold_habits`: eating in vs out, and a few long-run habits.
- `gold_daily_balance`: end-of-day balance, reconstructed backwards from the latest
  balance. The API has no balance history. `gold_pots` and `gold_daily_pot_balance` do
  the same per pot, from its transfers and its own ledger (card payments, interest).
- `gold_sync_status`: freshness and coverage stats.

The test `assert_history_starts_from_zero` (warn-level) checks that the reconstructed
balance before your first transaction is £0. If it fails, history is incomplete,
usually because the backfill ran outside Monzo's 5-minute window.
`assert_pot_history_starts_from_zero` does the same for each open pot.

## Security

- `data/secrets/monzo_token.json` holds a long-lived Monzo refresh token. duckbill saves
  it with 0600 permissions. Never commit it; `data/` and `secrets/` are gitignored. With
  `DUCKBILL_TOKEN_PARAMETER` set it lives in SSM instead, and never in S3.
- The API only accepts requests whose `Host` is `localhost`, `127.0.0.1` or `[::1]`
  (any port), which blocks DNS-rebinding attacks from other sites in your browser. To
  serve it under another name, set `DUCKBILL_ALLOWED_HOSTS` to a comma-separated list
  of hostnames; this replaces the defaults.
- `/mcp` gives agents read-only access to gold, signed in as the owner through Clerk
  OAuth when deployed. See [Agent access](#agent-access-mcp).

## Known limitations

- The sync reads open current accounts (`uk_retail`, `uk_retail_joint`), the Flex credit
  account (`uk_monzo_flex`) and each open pot's own ledger. Monzo's docs name neither Flex
  nor pot ledgers: a pot's ledger id only appears as `metadata.pot_account_id` on a
  transfer, so a pot's card payments and interest sync once a transfer has named its
  ledger. If either stops working, the sync warns and carries on with the current account.
- Without a `duckbill login --full`, pot and Flex history only reaches back 90 days, so
  older pot balances (missing card payments and interest) read off.
- If a pending payment is cancelled and drops out of the API, its last pending version
  stays in silver.
- Webhooks need a public URL, so local syncs poll on a timer instead.
