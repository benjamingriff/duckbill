import gzip
import json
import stat
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from duckbill_ingest import sync
from duckbill_ingest.auth import FileTokenStore, ReauthRequired, Token
from duckbill_ingest.client import PAGE_LIMIT, InsufficientPermissions
from duckbill_ingest.raw import RawWriter, iso, missing_endpoints
from duckbill_ingest.storage import LocalStore

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)


def test_incremental_since_uses_lookback_from_last_sync():
    last = NOW - timedelta(days=3)
    since, warning = sync._incremental_since({"last_sync_at": iso(last)}, NOW, 14)
    assert since == last - timedelta(days=14)
    assert warning is None


def test_incremental_since_fails_on_a_gap_instead_of_skipping_it():
    last = NOW - timedelta(days=200)
    with pytest.raises(ReauthRequired, match="gap"):
        sync._incremental_since({"last_sync_at": iso(last)}, NOW, 14)


def test_incremental_since_clamps_only_the_lookback_to_api_history():
    last = NOW - timedelta(days=80)
    since, warning = sync._incremental_since({"last_sync_at": iso(last)}, NOW, 35)
    assert since == NOW - timedelta(days=sync.API_HISTORY_DAYS)
    assert warning is None


def test_incremental_since_without_state_reads_all_the_history_monzo_serves():
    # A ledger seen for the first time (a new pot, Flex) gets every day still
    # readable, not just the lookback, and a nudge to backfill the rest.
    since, warning = sync._incremental_since(None, NOW, 14)
    assert since == NOW - timedelta(days=sync.API_HISTORY_DAYS)
    assert "backfill" in warning


ACCOUNT = {"id": "acc_1", "created": "2017-09-20T10:00:00Z"}


def test_catchup_reads_from_last_sync_even_beyond_90_days():
    last = NOW - timedelta(days=200)
    since, full, warning = sync.transactions_since(
        "catchup", ACCOUNT, {"last_sync_at": iso(last)}, NOW, 35
    )
    assert since == last - timedelta(days=35)
    assert (full, warning) == (False, None)


def test_catchup_without_a_recorded_sync_is_a_full_backfill():
    since, full, _ = sync.transactions_since("catchup", ACCOUNT, None, NOW, 35)
    assert since == datetime(2017, 9, 20, 10, tzinfo=UTC)
    assert full


def test_backfill_ignores_the_last_sync():
    since, full, _ = sync.transactions_since(
        "backfill", ACCOUNT, {"last_sync_at": iso(NOW)}, NOW, 35
    )
    assert since == datetime(2017, 9, 20, 10, tzinfo=UTC)
    assert full


class FakeClient:
    """Serves transactions one hour apart, honouring since (time or id) and before."""

    def __init__(self, total, start):
        self.rows = [
            {"id": f"tx_{i:05d}", "created": iso(start + timedelta(hours=i))} for i in range(total)
        ]
        self.calls = []

    def transactions_page(self, account_id, since, before=None):
        self.calls.append((since, before))
        if since.startswith("tx_"):
            floor = next(r["created"] for r in self.rows if r["id"] == since)
        else:
            floor = since
        window = [r for r in self.rows if floor < r["created"] < before]
        page = window[:PAGE_LIMIT]
        params = [("account_id", account_id), ("since", since), ("before", before)]
        return params, {"transactions": page}


def test_fetch_transactions_pages_by_last_id_and_writes_every_page(tmp_path):
    start = datetime(2020, 1, 1, tzinfo=UTC)
    client = FakeClient(PAGE_LIMIT * 2 + 5, start + timedelta(minutes=1))
    with RawWriter(LocalStore(tmp_path), "run1") as writer:
        seen = sync.fetch_transactions(client, writer, "acc_1", start, start + timedelta(days=30))
    assert seen == PAGE_LIMIT * 2 + 5
    assert [since for since, _ in client.calls] == [
        iso(start),
        f"tx_{PAGE_LIMIT - 1:05d}",
        f"tx_{PAGE_LIMIT * 2 - 1:05d}",
    ]
    files = list((tmp_path / "raw" / "monzo" / "transactions").rglob("*.jsonl.gz"))
    assert len(files) == 1
    with gzip.open(files[0], "rt") as fh:
        lines = fh.read().splitlines()
    assert len(lines) == 3
    envelope = json.loads(lines[0])
    assert envelope["run_id"] == "run1"
    assert len(envelope["payload"]["transactions"]) == PAGE_LIMIT


def test_missing_endpoints_lists_endpoints_without_files(tmp_path):
    store = LocalStore(tmp_path)
    with RawWriter(store, "run1") as writer:
        writer.write("accounts", {}, {"accounts": []})
    assert missing_endpoints(store) == ["balance", "pots", "transactions"]


def test_token_store_writes_private_file(tmp_path):
    store = FileTokenStore(tmp_path / "secrets" / "token.json")
    store.save(Token("access", "refresh", 123.0, "user_1"))
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert store.load() == Token("access", "refresh", 123.0, "user_1")


def test_fetch_transactions_never_requests_more_than_a_window(tmp_path):
    start = datetime(2016, 3, 1, tzinfo=UTC)
    until = datetime(2026, 10, 27, tzinfo=UTC)
    client = FakeClient(0, start)
    with RawWriter(LocalStore(tmp_path), "run1") as writer:
        sync.fetch_transactions(client, writer, "acc_1", start, until)
    spans = [
        datetime.fromisoformat(before) - datetime.fromisoformat(since)
        for since, before in client.calls
    ]
    assert max(spans) <= timedelta(days=sync.WINDOW_DAYS)
    assert datetime.fromisoformat(client.calls[0][0]) == start
    assert datetime.fromisoformat(client.calls[-1][1]) == until
    # consecutive windows overlap rather than leave a gap
    for (_, before), (since, _) in zip(client.calls, client.calls[1:], strict=False):
        assert datetime.fromisoformat(since) < datetime.fromisoformat(before)


def test_raw_files_are_only_published_on_close(tmp_path):
    store = LocalStore(tmp_path)
    writer = RawWriter(store, "run1")
    writer.write("balance", {}, {"balance": 1})
    assert not (tmp_path / "raw").exists()
    assert "balance" in missing_endpoints(store)
    writer.close()
    folder = next((tmp_path / "raw" / "monzo" / "balance").iterdir())
    assert [p.name for p in folder.iterdir()] == ["run1.jsonl.gz"]
    assert "balance" not in missing_endpoints(store)


class FakeMonzo:
    """A current account with pots, a Flex account and a closed account. One
    transfer names pot_a's ledger; pot_b's ledger is never named."""

    def __init__(self, failing=()):
        self.failing = set(failing)
        self.failing_error: Exception = RuntimeError("unused")
        self.read = []
        transfer = {
            "id": "tx_transfer",
            "created": iso(NOW - timedelta(days=2)),
            "metadata": {"pot_id": "pot_a", "pot_account_id": "acc_pot_a"},
        }
        self.transactions = {"acc_current": [transfer], "acc_flex": [], "acc_pot_a": []}

    def accounts(self):
        return {
            "accounts": [
                {"id": "acc_current", "type": "uk_retail", "created": "2017-09-20T10:00:00Z"},
                {"id": "acc_flex", "type": "uk_monzo_flex", "created": "2024-04-01T10:00:00Z"},
                {"id": "acc_prepaid", "type": "uk_prepaid", "closed": True},
            ]
        }

    def balance(self, account_id):
        return {"balance": 100}

    def pots(self, account_id):
        pot = {"created": "2020-01-01T00:00:00Z"}
        return {
            "pots": [
                dict(pot, id="pot_a"),
                dict(pot, id="pot_b"),
                dict(pot, id="pot_c", deleted=True),
            ]
        }

    def transactions_page(self, account_id, since, before=None):
        self.read.append(account_id)
        if account_id in self.failing:
            raise self.failing_error
        params = [("account_id", account_id), ("since", since), ("before", before)]
        return params, {"transactions": self.transactions[account_id]}


def test_run_syncs_the_account_flex_and_each_named_pot_ledger(tmp_path):
    store = LocalStore(tmp_path)
    client = FakeMonzo()
    result = sync.run(store, client, mode="incremental")

    assert sorted(set(client.read)) == ["acc_current", "acc_flex", "acc_pot_a"]
    assert (result.accounts, result.pots) == (2, 1)
    assert any("pot_b" in w for w in result.warnings)
    state = sync.load_state(store)
    assert state[sync.POT_LEDGERS] == {"pot_a": "acc_pot_a"}
    assert {"acc_current", "acc_flex", "acc_pot_a"} <= state.keys()

    # The next run remembers pot_a's ledger without a transfer naming it again.
    client = FakeMonzo()
    client.transactions["acc_current"] = []
    result = sync.run(store, client, mode="incremental")
    assert "acc_pot_a" in client.read
    assert result.pots == 1


@pytest.mark.parametrize(
    "error",
    [
        InsufficientPermissions("forbidden.insufficient_permissions"),
        httpx.HTTPStatusError(
            "404", request=httpx.Request("GET", "/"), response=httpx.Response(404)
        ),
        httpx.ReadTimeout("timed out"),
    ],
)
def test_a_failing_pot_or_flex_ledger_is_a_warning_not_a_failed_sync(tmp_path, error):
    # Pot ledgers aren't in Monzo's docs and could stop working; the current
    # account must still sync, and the failed ledger's checkpoint must not move.
    store = LocalStore(tmp_path)
    client = FakeMonzo(failing={"acc_pot_a", "acc_flex"})
    client.failing_error = error
    result = sync.run(store, client, mode="incremental")

    assert (result.accounts, result.pots) == (1, 0)
    assert sum("not synced" in w for w in result.warnings) == 2
    state = sync.load_state(store)
    assert "acc_current" in state
    assert "acc_pot_a" not in state and "acc_flex" not in state
    assert missing_endpoints(store) == []


def test_an_upgraded_sync_finds_pot_ledgers_named_only_in_raw(tmp_path):
    # State from before pot ledgers: the transfer naming pot_a's ledger is in
    # raw but outside the lookback, and no new transfer names it.
    store = LocalStore(tmp_path)
    with RawWriter(store, "old_run") as writer:
        writer.write("transactions", {}, {"transactions": FakeMonzo().transactions["acc_current"]})
    # sync.run reads the clock, so the checkpoint must be recent by the clock too.
    last_sync = iso(datetime.now(UTC))
    store.put(sync.STATE_KEY, json.dumps({"acc_current": {"last_sync_at": last_sync}}).encode())
    client = FakeMonzo()
    client.transactions["acc_current"] = []

    result = sync.run(store, client, mode="incremental")

    assert "acc_pot_a" in client.read
    assert result.pots == 1
    assert sync.load_state(store)[sync.POT_LEDGERS] == {"pot_a": "acc_pot_a"}
