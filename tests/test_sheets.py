import asyncio
import logging
from datetime import date

import pytest

from sheets import (Ambiguous, Found, MemberDirectory, NoDate, NoPoints, NotRegistered,
                    PointsFound, SheetsClient, SourceUnavailable, column_letter,
                    normalize_username, parse_date, parse_points)
from tests.fakes import FAKE_PRIVATE_VALUES, GID, HEADER, FakeSheetsSession


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make(session=None, clock=None, **kw):
    session = session or FakeSheetsSession()
    client = SheetsClient(session, "SHEET", GID, sleep=lambda s: None)
    return session, MemberDirectory(client, clock=clock or Clock(), **kw)


def lookup(directory, name):
    return asyncio.run(directory.lookup(name))


# --- matching -------------------------------------------------------------
def test_normalize_strips_at_whitespace_and_case():
    assert normalize_username("  @Alice_Fake ") == "alice_fake"
    assert normalize_username("@ x") == "x"
    assert normalize_username(None) == "" and normalize_username("@") == ""


def test_match_is_case_insensitive_and_ignores_at():
    _, d = make()
    assert lookup(d, "@ALICE_FAKE") == Found(date(2027, 4, 30))
    assert lookup(d, "bob_fake") == Found(date(2026, 10, 31))  # sheet has mixed case


def test_unknown_and_missing_username_are_not_registered():
    _, d = make()
    assert lookup(d, "nobody_here") == NotRegistered()
    assert lookup(d, None) == NotRegistered()
    assert lookup(d, "") == NotRegistered()
    assert lookup(d, "@") == NotRegistered()


# --- duplicates -----------------------------------------------------------
def test_duplicate_username_with_different_dates_is_ambiguous(caplog):
    _, d = make()
    with caplog.at_level(logging.INFO):
        assert lookup(d, "dupe_fake") == Ambiguous()
    assert "dupe_fake" not in caplog.text and "count=2" in caplog.text


def test_duplicate_username_with_same_date_is_fine():
    _, d = make()
    assert lookup(d, "same_fake") == Found(date(2027, 4, 30))


# --- dates ----------------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    ("31-Oct-2026", date(2026, 10, 31)), ("1-Oct-2026", date(2026, 10, 1)),
    ("01-October-2026", date(2026, 10, 1)), ("2026-10-31", date(2026, 10, 31)),
    ("2026-10-31T23:59:59Z", date(2026, 10, 31)), (" 2026-10-31 ", date(2026, 10, 31)),
    ("", None), ("   ", None), (None, None), ("soon", None), ("31/10/2026", None),
    ("2026-13-45", None),
])
def test_parse_date(text, expected):
    assert parse_date(text) == expected


def test_blank_and_garbage_dates_are_no_date_not_not_registered():
    _, d = make()
    assert lookup(d, "carol_fake") == NoDate()
    assert lookup(d, "garbage_fake") == NoDate()
    assert lookup(d, "dave_fake") == Found(date(2026, 10, 1))


# --- header problems ------------------------------------------------------
@pytest.mark.parametrize("bad_header", [
    [h for h in HEADER if h != "expired_date"],
    [h for h in HEADER if h != "tele_name"],
    HEADER + ["tele_name"],       # duplicated column: ambiguous, refuse
    [],
])
def test_header_problems_are_unavailable_never_not_registered(bad_header):
    _, d = make(FakeSheetsSession(header=bad_header))
    with pytest.raises(SourceUnavailable):
        lookup(d, "alice_fake")


def test_columns_are_found_by_name_not_position():
    header = ["mem_points", "status", "expired_date", "Tele Name".replace(" ", "_").upper(), "email"]
    rows = [[7, "active", "30-Apr-2027", "moved_fake", "x@example.invalid"]]
    _, d = make(FakeSheetsSession(header=header, rows=rows))
    assert lookup(d, "moved_fake") == Found(date(2027, 4, 30))
    assert asyncio.run(d.lookup_points("moved_fake")) == PointsFound(7.0)


def test_empty_sheet_is_unavailable():
    _, d = make(FakeSheetsSession(rows=[]))
    with pytest.raises(SourceUnavailable):
        lookup(d, "alice_fake")


def test_unknown_gid_is_unavailable():
    _, d = make(FakeSheetsSession(gid=1))
    with pytest.raises(SourceUnavailable):
        lookup(d, "alice_fake")


def test_column_letters():
    assert [column_letter(i) for i in (0, 3, 6, 25, 26, 27)] == ["A", "D", "G", "Z", "AA", "AB"]


# --- only the two columns are requested; nothing private is logged --------
def test_only_header_and_three_columns_requested_and_nothing_private_logged(caplog):
    session, d = make()
    with caplog.at_level(logging.DEBUG):
        lookup(d, "alice_fake")
        lookup(d, "nobody_here")
        asyncio.run(d.lookup_points("alice_fake"))
    assert session.batch_calls
    for ranges in session.batch_calls:  # FakeSheetsSession also asserts single columns only
        assert [r.split("!")[1] for r in ranges] in (["1:1"], ["1:1", "E:E", "I:I", "K:K"])
    text = caplog.text
    for private in FAKE_PRIVATE_VALUES + ["alice_fake", "30-Apr-2027", "nobody_here", "19.0"]:
        assert private not in text


# --- mem_points -------------------------------------------------------------
@pytest.mark.parametrize("value,expected", [
    (19.0, 19.0), (19, 19.0), (1, 1.0), (1.5, 1.5), (0, 0.0),
    ("19.0", 19.0), ("1", 1.0), (" 2.5 ", 2.5), ("1.50", 1.5), ("0", 0.0),
    ("", None), ("   ", None), (None, None), ("lots", None), ("NaN", None), ("nan", None),
    ("inf", None), ("-inf", None), ("-3", None), ("1_0", None), ("1e3", None), ("1,5", None),
    (float("nan"), None), (float("inf"), None), (float("-inf"), None), (-1, None), (-0.5, None),
    (True, None), (False, None), ([], None), ({}, None),
])
def test_parse_points(value, expected):
    assert parse_points(value) == expected


@pytest.mark.parametrize("name,expected", [
    ("alice_fake", PointsFound(19.0)),          # number cell
    ("@ALICE_FAKE", PointsFound(19.0)),         # case-insensitive, leading @
    ("  bob_fake ", PointsFound(1.0)),          # text "1.0", sheet has mixed case
    ("carol_fake", PointsFound(1.5)),
    ("one_fake", PointsFound(1.0)),
    ("iso_fake", PointsFound(19.0)),            # text "19.0"
    ("serial_frac_fake", PointsFound(2.5)),     # text with spaces
    ("zero_fake", PointsFound(0.0)),
    ("same_fake", PointsFound(3.0)),            # duplicate rows, number and text, same value
    ("12345", NoPoints()),         # text "inf"
    ("dave_fake", NoPoints()),                  # empty
    ("ws_pts_fake", NoPoints()), ("garbage_fake", NoPoints()), ("nan_fake", NoPoints()),
    ("inf_fake", NoPoints()), ("neg_fake", NoPoints()), ("nan_text_fake", NoPoints()),
    ("slash_fake", NoPoints()), ("bool_fake", NoPoints()),
    ("dupe_pts_fake", Ambiguous()),             # same date, different points, differing case
    ("dupe_fake", Ambiguous()),
    ("nobody_here", NotRegistered()), (None, NotRegistered()), ("", NotRegistered()),
])
def test_lookup_points(name, expected):
    _, d = make()
    assert asyncio.run(d.lookup_points(name)) == expected


def test_low_points_count_includes_only_unambiguous_balances_below_threshold():
    _, d = make()
    assert asyncio.run(d.count_low_points(3.0)) == 6


def test_low_points_count_counts_a_member_once_when_rows_repeat():
    session = FakeSheetsSession()
    bob = next(row for row in session.rows if row[4] == "Bob_Fake")
    session.rows.append(bob.copy())
    _, d = make(session)
    assert asyncio.run(d.count_low_points(3.0)) == 6


def test_duplicate_rows_with_different_points_do_not_break_expiry():
    _, d = make()
    assert lookup(d, "dupe_pts_fake") == Found(date(2027, 4, 30))   # dates agree


def test_new_header_order_and_moved_columns_still_work():
    shuffled = ["mem_points", "tele_name", "status", "expired_date", "id"]
    rows = [[19.0, "Moved_Fake", "active", "30-Apr-2027", 1]]
    session, d = make(FakeSheetsSession(header=shuffled, rows=rows))
    assert asyncio.run(d.lookup_points("moved_fake")) == PointsFound(19.0)
    assert [r.split("!")[1] for r in session.batch_calls[-1]] == ["1:1", "B:B", "D:D", "A:A"]


def test_missing_points_column_is_unavailable():
    header = [h for h in HEADER if h != "mem_points"]
    rows = [r[:-1] for r in FakeSheetsSession().rows]
    _, d = make(FakeSheetsSession(header=header, rows=rows))
    with pytest.raises(SourceUnavailable):
        asyncio.run(d.lookup_points("alice_fake"))


# --- cache, quota, resilience --------------------------------------------
def test_single_fetch_under_concurrency():
    session, d = make()

    async def run():
        return await asyncio.gather(*[d.lookup("alice_fake") for _ in range(25)])

    results = asyncio.run(run())
    assert all(r == Found(date(2027, 4, 30)) for r in results)
    # one header-only call (first use) plus exactly one data call
    assert len(session.batch_calls) == 2 and session.metadata_calls == 1


def test_snapshot_cached_for_ttl_then_refreshed():
    clock = Clock()
    session, d = make(clock=clock)
    lookup(d, "alice_fake")
    n = len(session.batch_calls)
    clock.now += 59
    lookup(d, "alice_fake")
    assert len(session.batch_calls) == n
    clock.now += 2
    lookup(d, "alice_fake")
    assert len(session.batch_calls) == n + 1


def test_429_serves_stale_for_15_minutes_then_unavailable():
    clock = Clock()
    session, d = make(clock=clock)
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))
    session.fail_with = 429
    clock.now += 120
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))  # stale
    clock.now += 700  # 820 s old
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))
    clock.now += 200  # 1020 s old > 900
    with pytest.raises(SourceUnavailable):
        lookup(d, "alice_fake")
    session.fail_with = None  # recovers
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))


def test_failure_without_any_snapshot_is_unavailable_not_not_registered():
    session, d = make()
    session.fail_with = 429
    with pytest.raises(SourceUnavailable):
        lookup(d, "alice_fake")


def test_cooldown_prevents_hammering_after_failure():
    clock = Clock()
    session, d = make(clock=clock)
    lookup(d, "alice_fake")
    session.fail_with = 503
    clock.now += 61
    lookup(d, "alice_fake")
    calls = session.metadata_calls + len(session.batch_calls)
    clock.now += 5  # inside the 15 s cooldown: no new attempt
    lookup(d, "alice_fake")
    assert session.metadata_calls + len(session.batch_calls) == calls


def test_moved_columns_are_picked_up_on_refresh():
    clock = Clock()
    session, d = make(clock=clock)
    lookup(d, "alice_fake")
    session.header = ["extra"] + session.header  # admin inserts a column at A
    session.rows = [[""] + r for r in session.rows]
    clock.now += 61
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))


# --- serial dates, odd cell types ----------------------------------------
@pytest.mark.parametrize("value,expected", [
    (46507, date(2027, 4, 30)), (46507.0, date(2027, 4, 30)),
    (46507.99, date(2027, 4, 30)),                   # integer part only
    (36526, date(2000, 1, 1)), (73415, date(2100, 12, 31)),
    (-5, None), (0, None), (36525, None),            # negative, 1899, 1999
    (73416, None), (1e9, None), (float("nan"), None), (float("inf"), None),
    (True, None), (False, None),                     # bool is not a number here
    ("46507", None),                                 # numeric text is not guessed as a serial
    ("10/11/2026", None), ("11/10/2026", None), ("10-11-2026", None),
    ("30-Apr-2027", date(2027, 4, 30)), ("2027-04-30", date(2027, 4, 30)),
    ([], None), ({}, None),
])
def test_parse_date_cell_types(value, expected):
    assert parse_date(value) == expected


def test_serial_text_iso_cells_through_the_directory():
    _, d = make()
    assert lookup(d, "serial_fake") == Found(date(2027, 4, 30))
    assert lookup(d, "serial_frac_fake") == Found(date(2027, 4, 30))
    assert lookup(d, "iso_fake") == Found(date(2027, 4, 30))
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))   # text DD-Mon-YYYY


def test_ambiguous_slash_date_is_never_guessed():
    _, d = make()
    assert lookup(d, "slash_fake") == NoDate()


def test_numeric_tele_name_cell_matches():
    _, d = make()
    assert lookup(d, "12345") == Found(date(2027, 4, 30))
    assert lookup(d, "@12345") == Found(date(2027, 4, 30))


def test_numeric_and_odd_header_cells_do_not_crash():
    _, d = make(FakeSheetsSession(header=HEADER + [2026, None, True]))
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))


def test_normalize_handles_numbers_bool_none():
    assert normalize_username(12345) == "12345"
    assert normalize_username(12345.0) == "12345"
    assert normalize_username(True) == "" and normalize_username(None) == ""


def test_request_asks_for_unformatted_values_and_serial_dates():
    session, d = make()
    lookup(d, "alice_fake")
    assert session.batch_params
    for params in session.batch_params:
        assert params["valueRenderOption"] == "UNFORMATTED_VALUE"
        assert params["dateTimeRenderOption"] == "SERIAL_NUMBER"


# --- renamed tab / moved column recover on the next refresh ---------------
def test_renamed_tab_recovers_on_next_refresh():
    clock = Clock()
    session, d = make(clock=clock)
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))
    session.title = "members_renamed"          # ranges with the cached title now get HTTP 400
    clock.now += 61
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))   # stale during failure
    assert d._client._title is None and d._client._cols is None  # caches were dropped
    clock.now += 16                                              # past the retry cooldown
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))
    assert d._client._title == "members_renamed"


def test_renamed_tab_with_no_stale_snapshot_still_recovers():
    session, d = make()
    lookup(d, "alice_fake")
    fresh = MemberDirectory(d._client)         # new process, same client with cached title
    session.title = "other"
    with pytest.raises(SourceUnavailable):
        lookup(fresh, "alice_fake")
    assert lookup(fresh, "alice_fake") == Found(date(2027, 4, 30))


def test_header_problem_then_moved_column_recovers():
    clock = Clock()
    session, d = make(clock=clock)
    lookup(d, "alice_fake")
    good_header, good_rows = list(session.header), [list(r) for r in session.rows]
    session.header = [h for h in good_header if h != "expired_date"]   # admin mid-edit
    clock.now += 61
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))          # stale
    assert d._client._cols is None
    session.header = ["notes"] + good_header                            # fixed, column moved
    session.rows = [[""] + r for r in good_rows]
    clock.now += 16
    assert lookup(d, "alice_fake") == Found(date(2027, 4, 30))
    assert d._client._cols == (5, 9, 11)


def test_unknown_gid_clears_title_cache():
    session, d = make()
    lookup(d, "alice_fake")
    session.gid = 1                             # tab with our gid disappeared
    d._client._title = None                     # force a metadata lookup
    with pytest.raises(SourceUnavailable):
        d._client.fetch()
    assert d._client._title is None and d._client._cols is None
