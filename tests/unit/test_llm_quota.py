"""Platform free-token quota: pure math + a single atomic reservation.

Every user gets a fixed monthly allowance of free platform tokens to try the
product; past that, the platform refuses and points them at bringing their own
key. The money-critical rule is that two concurrent requests can never both
spend the last of the allowance, so the deduction is ONE conditional UPDATE.
"""
from datetime import datetime

import pytest

from app.backend import llm_quota


@pytest.mark.unit
class TestPeriod:
    def test_period_is_the_calendar_month(self):
        assert llm_quota.quota_period(datetime(2026, 12, 28, 9, 5)) == "2026-12"

    def test_next_period_rolls_over_year(self):
        assert llm_quota.quota_period(datetime(2026, 12, 31)) == "2026-12"
        assert llm_quota.next_period("2026-12") == "2027-01"


@pytest.mark.unit
class TestSnapshot:
    def test_fresh_user_gets_the_grant_and_nothing_used(self):
        snap = llm_quota.snapshot(granted=1_000_000, used=0)
        assert snap["granted"] == 1_000_000
        assert snap["used"] == 0
        assert snap["remaining"] == 1_000_000
        assert snap["percent_used"] == 0.0
        assert snap["exhausted"] is False

    def test_remaining_never_goes_negative(self):
        # A request that overshoots the tail of the allowance is still served;
        # the ledger just records more used than granted.
        snap = llm_quota.snapshot(granted=1_000, used=1_100)
        assert snap["remaining"] == 0
        assert snap["used"] == 1_100
        assert snap["exhausted"] is True
        assert snap["percent_used"] == 100.0

    def test_exactly_spent_is_exhausted(self):
        snap = llm_quota.snapshot(granted=500, used=500)
        assert snap["remaining"] == 0
        assert snap["exhausted"] is True
        assert llm_quota.allows(snap) is False

    def test_one_token_left_still_allows(self):
        snap = llm_quota.snapshot(granted=500, used=499)
        assert snap["remaining"] == 1
        assert snap["exhausted"] is False
        assert llm_quota.allows(snap) is True

    def test_negative_used_is_clamped_to_zero(self):
        snap = llm_quota.snapshot(granted=100, used=-5)
        assert snap["used"] == 0
        assert snap["remaining"] == 100

    def test_zero_grant_means_no_free_tier(self):
        snap = llm_quota.snapshot(granted=0, used=0)
        assert snap["remaining"] == 0
        assert llm_quota.allows(snap) is False
        assert snap["exhausted"] is True

    def test_huge_numbers_stay_exact(self):
        snap = llm_quota.snapshot(granted=10 ** 12, used=1)
        assert snap["remaining"] == 10 ** 12 - 1
        assert snap["percent_used"] == 0.0


@pytest.mark.unit
class TestDefaultGrant:
    def test_default_grant_is_ten_million_tokens(self, monkeypatch):
        """The gift is a real trial (10M ≈ a thousand chat turns), not a sampler."""
        monkeypatch.delenv("TYPOMASTER_FREE_MONTHLY_TOKENS", raising=False)
        assert llm_quota.DEFAULT_FREE_TOKENS == 10_000_000
        assert llm_quota.default_grant() == llm_quota.DEFAULT_FREE_TOKENS > 0

    def test_env_overrides_and_rejects_garbage(self, monkeypatch):
        monkeypatch.setenv("TYPOMASTER_FREE_MONTHLY_TOKENS", "42")
        assert llm_quota.default_grant() == 42
        monkeypatch.setenv("TYPOMASTER_FREE_MONTHLY_TOKENS", "not-a-number")
        assert llm_quota.default_grant() == llm_quota.DEFAULT_FREE_TOKENS
        monkeypatch.setenv("TYPOMASTER_FREE_MONTHLY_TOKENS", "0")
        assert llm_quota.default_grant() == 0


@pytest.mark.unit
class TestLedgerReservation:
    """The allowance is spent by ONE conditional UPDATE, so concurrent requests
    cannot both spend the last tokens. These tests drive a fake cursor and
    assert the SQL condition + return value, no MySQL needed."""

    def _fake_storage(self, rows):
        from app.backend.storage import MySQLStorage

        storage = MySQLStorage(
            host="localhost", port=3306, user="t", password="t", database="t"
        )
        cursor = _FakeCursor([dict(r) for r in rows])
        conn = _FakeConn(cursor)
        storage._connect = lambda include_database=True: conn  # type: ignore[method-assign]
        return storage, cursor, conn

    def test_reserve_returns_false_when_nothing_left(self):
        storage, cursor, conn = self._fake_storage(
            [{"user_id": "u1", "period": "2026-12", "granted_tokens": 100, "used_tokens": 100}]
        )
        assert storage.reserve_llm_quota("u1", "2026-12", 10) is False
        update_sql = [sql for sql, _ in cursor.statements if "UPDATE llm_quota_ledger" in sql]
        assert len(update_sql) == 1
        # The condition is what makes it atomic: it can only match a row that
        # still has tokens left after this reservation.
        assert "used_tokens + %s <= granted_tokens" in update_sql[0].replace("\n", " ")
        assert conn.committed is True

    def test_reserve_provides_a_grant_then_spends_it(self):
        storage, cursor, conn = self._fake_storage([])
        assert storage.reserve_llm_quota("u1", "2026-12", 10, grant=500) is True
        insert_sql = [sql for sql, _ in cursor.statements if "INSERT" in sql and "llm_quota_ledger" in sql]
        assert len(insert_sql) == 1
        assert "ON DUPLICATE KEY UPDATE" in insert_sql[0]
        # A pre-existing row must not re-grant (preserve the original grant).
        assert "granted_tokens = granted_tokens" in insert_sql[0].replace("\n", " ")

    def test_reserve_reports_rows_affected(self):
        storage, cursor, conn = self._fake_storage(
            [{"user_id": "u1", "period": "2026-12", "granted_tokens": 500, "used_tokens": 10}]
        )
        assert storage.reserve_llm_quota("u1", "2026-12", 20, grant=500) is True
        assert cursor.last_write_count == 1


class _FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False

    def cursor(self):
        return _CursorCtx(self._cursor)

    def commit(self):
        self.committed = True

    def close(self):
        pass


class _CursorCtx:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self._cursor

    def __exit__(self, *exc):
        return False


class _FakeCursor:
    """Answers the ledger's SELECT / INSERT / UPDATE with canned rows."""

    def __init__(self, rows):
        self.rows = rows
        self.statements = []
        self._last = None
        self.last_write_count = 0

    def execute(self, sql, params=None):
        self.statements.append((sql, params))
        norm = " ".join(sql.split())
        self._last = None
        self.last_write_count = 0
        if "INSERT INTO llm_quota_ledger" in norm:
            if not self.rows:
                self.rows.append(
                    {
                        "user_id": params[0],
                        "period": params[1],
                        "granted_tokens": params[2],
                        "used_tokens": params[3],
                    }
                )
            self.last_write_count = 1
        elif "UPDATE llm_quota_ledger" in norm:
            # Model MySQL's conditional UPDATE: the row only changes when the
            # new total still fits, and rowcount is 0 otherwise.
            spend = int(params[0])
            row = self.rows[0] if self.rows else None
            if row and row["used_tokens"] + spend <= row["granted_tokens"]:
                row["used_tokens"] = row["used_tokens"] + spend
                self.last_write_count = 1
            else:
                self.last_write_count = 0
        elif "SELECT" in norm:
            self._last = dict(self.rows[0]) if self.rows else None

    def fetchone(self):
        return self._last

    def fetchall(self):
        return list(self.rows)

    @property
    def rowcount(self):
        return self.last_write_count


@pytest.mark.unit
class TestStorageQuotaAdapter:
    """The gate spends 1 token to answer 'may this request start?', then the
    real total is settled once the usage event arrives."""

    class _Ledger:
        def __init__(self, granted, used=0):
            self.granted, self.used = granted, used
            self.reserve_calls = []
            self.row_exists = True

        def get_llm_quota(self, user_id, period, grant=0):
            return {"granted": self.granted, "used": self.used}

        def reserve_llm_quota(self, user_id, period, tokens, grant=0):
            self.reserve_calls.append((period, tokens))
            if not self.row_exists:  # INSERT first time, carrying the grant
                self.granted, self.row_exists = grant, True
            if self.used + tokens <= self.granted:
                self.used += tokens
                return True
            return False

        def add_llm_quota_usage(self, user_id, period, tokens):
            self.used += tokens
            return 1

    def test_reserve_spends_exactly_one_token(self):
        ledger = self._Ledger(granted=10)
        quota = llm_quota.StorageQuota(ledger, "u1")
        assert quota.reserve() is True
        assert ledger.reserve_calls[0][1] == 1
        assert ledger.used == 1

    def test_reserve_refuses_when_exhausted(self):
        ledger = self._Ledger(granted=10, used=10)
        quota = llm_quota.StorageQuota(ledger, "u1")
        assert quota.reserve() is False
        assert ledger.used == 10

    def test_settle_promotes_claim_to_the_real_total(self):
        ledger = self._Ledger(granted=1_000)
        quota = llm_quota.StorageQuota(ledger, "u1")
        quota.reserve()
        snap = quota.settle(120)
        assert ledger.used == 120
        assert snap["used"] == 120
        assert snap["remaining"] == 880

    def test_settle_of_a_bare_claim_adds_nothing(self):
        ledger = self._Ledger(granted=1_000)
        quota = llm_quota.StorageQuota(ledger, "u1")
        quota.reserve()
        snap = quota.settle(1)
        assert ledger.used == 1
        assert snap["used"] == 1

    def test_settle_zero_reports_the_claim_honestly(self):
        ledger = self._Ledger(granted=1_000)
        quota = llm_quota.StorageQuota(ledger, "u1")
        quota.reserve()
        snap = quota.settle(0)
        assert snap["used"] == 1

    def test_grant_is_created_on_first_reservation(self):
        ledger = self._Ledger(granted=0)
        ledger.row_exists = False
        quota = llm_quota.StorageQuota(ledger, "u1", grant=500)
        assert quota.reserve() is True
        assert ledger.granted == 500


@pytest.mark.unit
class TestWhichRequestsAreGated:
    """Only platform-funded requests touch the ledger. A bring-your-own-key
    request pays the user's own provider, so the platform must not touch their
    allowance for it at all."""

    class _UntouchableLedger:
        def get_llm_quota(self, *a, **k):
            raise AssertionError("BYOK must not read the platform ledger")

        reserve_llm_quota = add_llm_quota_usage = get_llm_quota

    def _credential(self, source):
        from src.agent_framework.llm_credentials import LLMCredential

        return LLMCredential(source=source, base_url="https://x/v1", api_key="k", model="m")

    def test_byok_request_gets_no_gate_and_no_ledger_access(self):
        gate = llm_quota.build_gate(
            self._credential("byok"), self._UntouchableLedger(), "u1"
        )
        assert gate is None

    def test_platform_request_gets_a_gate(self):
        ledger = TestStorageQuotaAdapter._Ledger(granted=1_000)
        gate = llm_quota.build_gate(self._credential("platform"), ledger, "u1")
        assert gate is not None
        assert gate.reserve() is True
        assert ledger.used == 1

    def test_anonymous_platform_request_gets_no_gate(self):
        # No user id: nothing to bill, and resolve() already refused it earlier.
        gate = llm_quota.build_gate(
            self._credential("platform"), self._UntouchableLedger(), None
        )
        assert gate is None

    def test_platform_gate_refuses_once_exhausted(self):
        ledger = TestStorageQuotaAdapter._Ledger(granted=5, used=5)
        gate = llm_quota.build_gate(self._credential("platform"), ledger, "u1")
        assert gate.reserve() is False


@pytest.mark.unit
class TestGetMoreTokensGuidance:
    """Past the allowance the user must be told *how* to get more tokens, not
    just that they ran out: the refusal and /llm/usage both carry the path."""

    def test_refusal_names_the_page_and_the_three_fields(self):
        text = llm_quota.refusal_message({"granted": 10_000_000, "used": 10_000_000})
        assert "免费平台额度已用完" in text
        assert "设置 → 模型" in text
        for field in ("API 地址", "模型名称", "API Key"):
            assert field in text, field
        assert "下个月 1 号" in text
        assert f"{10_000_000:,}" in text  # the grant is stated, not implied

    def test_refusal_without_a_snapshot_still_gives_both_ways_out(self):
        text = llm_quota.refusal_message(None)
        assert "API Key" in text and "下个月 1 号" in text

    def test_settings_path_matches_the_product_route(self):
        # The chat button navigates to this; /settings is the real route.
        assert llm_quota.SETTINGS_PATH == "/settings"

    def test_is_quota_refusal_recognises_code_or_prose(self):
        assert llm_quota.is_quota_refusal("llm_quota", "")
        assert llm_quota.is_quota_refusal(None, "本月的免费平台额度已用完")
        assert not llm_quota.is_quota_refusal(None, "model timed out")
