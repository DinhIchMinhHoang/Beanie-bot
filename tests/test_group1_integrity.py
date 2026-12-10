"""Group 1 extras: lifetime total, atomic spend/transfer/rollover, close(), marker_period."""
import pytest

from core.storage import SQLiteStorage, marker_period

GID = 2000


@pytest.fixture
def storage(tmp_path):
    s = SQLiteStorage(str(tmp_path))
    yield s
    s.close()


def test_lifetime_is_archives_plus_live(storage):
    storage.archive_voice_stats(GID, 2026, 4, {"1": 100.0})
    storage.archive_voice_stats(GID, 2026, 5, {"1": 50.0, "2": 9.0})
    storage.save_voice_stats(GID, {"1": 25.0})
    assert storage.get_lifetime_voice_total(GID, 1) == 175.0
    assert storage.get_lifetime_voice_total(GID, "2") == 9.0
    assert storage.get_lifetime_voice_total(GID, 3) == 0.0


def test_spend_and_add_purchase_atomic(storage):
    storage.add_coins(GID, 1, 100.0)
    assert storage.spend_and_add_purchase(GID, 1, 60.0, "2026-06", "hours", 1) is True
    assert storage.spend_and_add_purchase(GID, 1, 60.0, "2026-06", "hours", 1) is False
    assert storage.get_balance(GID, 1) == 40.0
    assert storage.get_purchase(GID, 1, "2026-06", "hours") == 1


def test_transfer_rejects_self_and_nonfinite(storage):
    storage.add_coins(GID, 1, 100.0)
    inf, nan = float("inf"), float("nan")
    assert storage.transfer_coins(GID, 1, 1, 10.0, 10.0) is False
    assert storage.transfer_coins(GID, 1, 2, 10.0, inf) is False
    assert storage.transfer_coins(GID, 1, 2, 10.0, nan) is False
    assert storage.transfer_coins(GID, 1, 2, inf, 10.0) is False
    assert storage.spend_coins(GID, 1, inf) is False
    assert storage.spend_coins(GID, 1, nan) is False
    assert storage.get_balance(GID, 1) == 100.0


def test_zero_debit_ok_without_account(storage):
    assert storage.spend_coins(GID, 99, 0) is True
    assert storage.spend_coins(GID, 99, 1) is False


def test_str_key_dict_normalizes_all_entry_points():
    from core.storage import _StrKeyDict
    d = _StrKeyDict({1: "a"}, **{"2": "b"})
    d.update({3: "c"})
    d.setdefault(4, "d")
    assert set(dict.keys(d)) == {"1", "2", "3", "4"}
    assert d[1] == "a" and 3 in d
    f = _StrKeyDict.fromkeys([5, 6], 0)
    assert isinstance(f, _StrKeyDict) and set(dict.keys(f)) == {"5", "6"}
    c = d.copy()
    assert isinstance(c, _StrKeyDict) and c[4] == "d"


def test_failed_writer_leaves_no_pending_statement(storage):
    with pytest.raises(Exception):
        storage.set_guild_state(GID, "k", {"x": object()})  # json.dumps fails
    storage.set_guild_state(GID, "k2", 1)
    assert storage.get_guild_state(GID, "k2") == 1
    # a failing add_coins (NULL violates NOT NULL) must roll back, not leak into the next commit
    with pytest.raises(Exception):
        storage.add_coins(GID, 7, None)
    storage.add_coins(GID, 8, 1.0)
    assert storage.get_balance(GID, 7) == 0.0


def test_transfer_coins_rolls_back_when_credit_fails(storage):
    storage.add_coins(GID, 1, 110.0)
    assert storage.transfer_coins(GID, 1, 2, 110.0, 100.0) is True
    assert (storage.get_balance(GID, 1), storage.get_balance(GID, 2)) == (0.0, 100.0)
    assert storage.transfer_coins(GID, 1, 2, 10.0, 10.0) is False
    assert storage.get_balance(GID, 2) == 100.0


def test_rollover_is_additive_and_zeroes_everyone(storage):
    storage.archive_voice_stats(GID, 2026, 6, {"1": 100.0})
    storage.save_voice_stats(GID, {"1": 10.0, "2": 5.0})
    storage.rollover_month(GID, 2026, 6, {"last_reset_month": 6})
    assert storage.load_voice_stats_archive(GID, 2026, 6) == {"1": 110.0, "2": 5.0}
    assert storage.load_voice_stats(GID) == {"1": 0.0, "2": 0.0}
    assert storage.get_guild_state(GID, "last_reset_month") == 6


def test_close_is_idempotent(tmp_path):
    s = SQLiteStorage(str(tmp_path))
    s.close()
    s.close()


@pytest.mark.parametrize("marker,now,expected", [
    ((5, None), (2026, 6), (2026, 5)),
    ((6, None), (2027, 6), (2027, 6)),  # legacy same-month marker = already reset this month
    ((12, None), (2027, 1), (2026, 12)),
    ((3, 2025), (2027, 6), (2025, 3)),
])
def test_marker_period(marker, now, expected):
    assert marker_period(marker[0], marker[1], *now) == expected
