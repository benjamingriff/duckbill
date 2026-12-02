"""Backfill and incremental sync from the Monzo API into the raw layer.

Monzo only serves full transaction history for 5 minutes after the user
approves access in the app; after that, only the last 90 days. So:

* `incremental` (the scheduled sync) re-reads a trailing window (default 35
  days) so pending transactions that later settle, or change amount, are
  captured again. Card payments can stay pending for up to 31 days. Silver
  keeps the most recent version of each transaction.
* `catchup` (run by `login`, inside the 5 minute window) reads from the last
  recorded sync minus the lookback, however long ago that was, so it closes
  any gap without refetching history already in raw. With no recorded sync it
  is a full backfill.
* `backfill` (`login --full`) pages from the account's creation date.

Each run reads three kinds of ledger, each with its own checkpoint:

* current accounts (`uk_retail`, `uk_retail_joint`), plus a balance and pots
  snapshot of each;
* the Flex credit account (`uk_monzo_flex`), where Flex card payments live;
* each open pot's own ledger, where card payments made from the pot, interest
  and the pot's side of every transfer live. The API doesn't document pot
  ledgers: their account id only appears as `metadata.pot_account_id` on the
  current account's side of a transfer, so the sync remembers each pot's ledger
  id once a transfer has named it.

Flex and pot ledgers are extras: one that fails becomes a warning, and the
current account still syncs.

Monzo rejects (HTTP 400) list requests spanning more than ~1 year, so history
is walked in bounded `since`/`before` windows, paging by transaction id within
each window.
"""

from __future__ import annotations

import gzip
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from .auth import ReauthRequired
from .client import PAGE_LIMIT, InsufficientPermissions, MonzoClient
from .raw import RawWriter, iso, new_run_id
from .storage import Store

API_HISTORY_DAYS = 89  # Monzo allows 90; keep a day of slack
DEFAULT_LOOKBACK_DAYS = 35
WINDOW_DAYS = 180  # well inside Monzo's ~1 year per-request limit
EARLIEST = datetime(2015, 1, 1, tzinfo=UTC)
STATE_KEY = "state/sync_state.json"
MODES = ("incremental", "catchup", "backfill")
CURRENT_ACCOUNT_TYPES = ("uk_retail", "uk_retail_joint")
FLEX_ACCOUNT_TYPE = "uk_monzo_flex"
# Sync state key for {pot_id: pot ledger account id}. Account ids start acc_.
POT_LEDGERS = "pot_ledgers"


@dataclass
class SyncResult:
    run_id: str
    accounts: int  # current and Flex accounts synced
    pots: int  # pot ledgers synced
    transactions: int
    warnings: list[str]


def wait_for_approval(client: MonzoClient, timeout_s: int = 300) -> dict[str, Any]:
    """Poll until the user approves access in the Monzo app."""
    deadline = time.monotonic() + timeout_s
    print("Approve access in the Monzo app (push notification) to continue...")
    while True:
        try:
            return client.accounts()
        except InsufficientPermissions:
            if time.monotonic() > deadline:
                raise SystemExit("Timed out waiting for approval in the Monzo app.") from None
            time.sleep(3)


def open_accounts(accounts_payload: dict[str, Any]) -> list[dict[str, Any]]:
    return [a for a in accounts_payload.get("accounts", []) if not a.get("closed")]


def fetch_transactions(
    client: MonzoClient,
    writer: RawWriter,
    account_id: str,
    since: datetime,
    until: datetime,
    pot_ledgers: dict[str, str] | None = None,
) -> int:
    """Walk [since, until) in bounded windows, writing each page verbatim.

    Windows overlap by a second so a transaction stamped exactly on a boundary
    can't fall between them; silver deduplicates the overlap. Returns rows seen.
    Pot transfers that name their pot's ledger are added to `pot_ledgers`.
    """
    seen = 0
    window_start = since
    while window_start < until:
        window_end = min(window_start + timedelta(days=WINDOW_DAYS), until)
        cursor = iso(window_start)
        while True:
            params, body = client.transactions_page(
                account_id, since=cursor, before=iso(window_end)
            )
            writer.write("transactions", _params(params, account_id), body)
            page = body.get("transactions", [])
            seen += len(page)
            if pot_ledgers is not None:
                pot_ledgers.update(_pot_ledgers_in(page))
            if len(page) < PAGE_LIMIT:
                break
            cursor = page[-1]["id"]
        if window_end >= until:
            break
        window_start = window_end - timedelta(seconds=1)
    return seen


def _pot_ledgers_in(page: list[dict[str, Any]]) -> dict[str, str]:
    """{pot_id: pot ledger account id} from the transfers in a page that name one."""
    found = {}
    for tx in page:
        metadata = tx.get("metadata") or {}
        if metadata.get("pot_id") and metadata.get("pot_account_id"):
            found[metadata["pot_id"]] = metadata["pot_account_id"]
    return found


def _pot_ledgers_in_raw(store: Store) -> dict[str, str]:
    """Every pot ledger named by a transfer already in raw. Read once, when the
    sync state predates pot ledgers, so a pot without a recent transfer is found."""
    found: dict[str, str] = {}
    for key in store.keys("raw/monzo/transactions/"):
        data = store.get(key) if key.endswith(".jsonl.gz") else None
        for line in gzip.decompress(data).splitlines() if data else []:
            found.update(_pot_ledgers_in(json.loads(line)["payload"].get("transactions", [])))
    return found


def snapshot_account(
    client: MonzoClient, writer: RawWriter, account_id: str
) -> list[dict[str, Any]]:
    """Write a current account's balance and pots. Returns its open pots."""
    writer.write("balance", {"account_id": account_id}, client.balance(account_id))
    pots = client.pots(account_id)
    writer.write("pots", {"current_account_id": account_id}, pots)
    return [p for p in pots.get("pots", []) if not p.get("deleted")]


def run(
    store: Store,
    client: MonzoClient,
    *,
    mode: str,
    accounts_payload: dict[str, Any] | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> SyncResult:
    if mode not in MODES:
        raise ValueError(mode)
    now = datetime.now(UTC)
    state = load_state(store)
    if POT_LEDGERS not in state:
        state[POT_LEDGERS] = _pot_ledgers_in_raw(store)
        # Saved now, so a run that fails later doesn't scan raw again.
        store.put(STATE_KEY, json.dumps(state, indent=2).encode())
    pot_ledgers: dict[str, str] = state[POT_LEDGERS]
    warnings: list[str] = []
    run_id = new_run_id(now)
    total = 0

    def sync_ledger(ledger: dict[str, Any]) -> int:
        """Read one ledger's transactions since its checkpoint, then move the checkpoint."""
        ledger_id = ledger["id"]
        since, full, warning = transactions_since(
            mode, ledger, state.get(ledger_id), now, lookback_days
        )
        if warning:
            warnings.append(f"{ledger_id}: {warning}")
        print(f"  {ledger_id}: transactions since {iso(since)}")
        # A day past now so nothing created during the run is cut off.
        until = now + timedelta(days=1)
        seen = fetch_transactions(client, writer, ledger_id, since, until, pot_ledgers)
        entry = state.setdefault(ledger_id, {})
        entry["last_sync_at"] = iso(now)
        if full:
            entry["last_backfill_at"] = iso(now)
        return seen

    def sync_extra(ledger: dict[str, Any], what: str) -> bool:
        """Sync a Flex or pot ledger; a failure becomes a warning, not a failed run."""
        nonlocal total
        try:
            total += sync_ledger(ledger)
        except (ReauthRequired, InsufficientPermissions, httpx.HTTPError) as exc:
            warnings.append(f"{what} {ledger['id']} not synced: {exc}")
            return False
        return True

    with RawWriter(store, run_id) as writer:
        accounts_payload = accounts_payload or client.accounts()
        writer.write("accounts", {}, accounts_payload)
        accounts = open_accounts(accounts_payload)
        current = [a for a in accounts if a.get("type") in CURRENT_ACCOUNT_TYPES]
        flex = [a for a in accounts if a.get("type") == FLEX_ACCOUNT_TYPE]
        if not current:
            warnings.append("no open current account found")

        pots: list[dict[str, Any]] = []
        for account in current:
            total += sync_ledger(account)
            pots += snapshot_account(client, writer, account["id"])
        synced_flex = sum(sync_extra(account, "Flex account") for account in flex)

        synced_pots = 0
        for pot in pots:
            ledger_id = pot_ledgers.get(pot["id"])
            if not ledger_id:
                warnings.append(
                    f"pot {pot['id']}: its ledger isn't known until a transfer names it, "
                    "so its card payments and interest aren't synced yet"
                )
                continue
            # A pot ledger is read like an account opened when the pot was.
            synced_pots += sync_extra({"id": ledger_id, "created": pot.get("created")}, "pot")

    store.put(STATE_KEY, json.dumps(state, indent=2).encode())
    return SyncResult(run_id, len(current) + synced_flex, synced_pots, total, warnings)


def transactions_since(
    mode: str,
    account: dict[str, Any],
    entry: dict[str, Any] | None,
    now: datetime,
    lookback_days: int,
) -> tuple[datetime, bool, str | None]:
    """Where an account's transaction read starts: (since, is_full_backfill, warning)."""
    last = entry.get("last_sync_at") if entry else None
    if mode == "backfill" or (mode == "catchup" and not last):
        created = account.get("created")
        return (datetime.fromisoformat(created) if created else EARLIEST), True, None
    if mode == "catchup" and last:  # always set here: a catchup without one returned above
        return datetime.fromisoformat(last) - timedelta(days=lookback_days), False, None
    since, warning = _incremental_since(entry, now, lookback_days)
    return since, False, warning


def _incremental_since(
    entry: dict[str, Any] | None, now: datetime, lookback_days: int
) -> tuple[datetime, str | None]:
    floor = now - timedelta(days=API_HISTORY_DAYS)
    since = now - timedelta(days=lookback_days)
    warning = None
    if entry and entry.get("last_sync_at"):
        last = datetime.fromisoformat(entry["last_sync_at"])
        # Everything since the last sync must be readable, or there's a gap that
        # only a login can fill. Fail before the checkpoint moves past it.
        if last < floor:
            raise ReauthRequired(
                "last sync was more than 90 days ago; run `duckbill login` to fill the gap"
            )
        since = min(since, last - timedelta(days=lookback_days))
    else:
        # A ledger seen for the first time: read all the history Monzo still serves.
        since = floor
        warning = "no previous sync recorded; run `duckbill login --full` to backfill full history"
    return max(since, floor), warning


def _params(params: list[tuple[str, str]], account_id: str) -> dict[str, Any]:
    out: dict[str, Any] = {"account_id": account_id}
    for key, value in params:
        if key != "account_id":
            out[key] = value
    return out


def load_state(store: Store) -> dict[str, Any]:
    """Per-ledger `last_sync_at` / `last_backfill_at`, keyed by account id, plus
    the pot ledger ids under `pot_ledgers`."""
    data = store.get(STATE_KEY)
    return json.loads(data) if data else {}
