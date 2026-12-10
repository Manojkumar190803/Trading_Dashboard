import json
from datetime import date

from core.angel_instruments import INDEX_FALLBACK_TOKENS, Instrument, InstrumentMaster

RAW_ROWS = [
    {"token": "99926000", "symbol": "Nifty 50", "name": "NIFTY", "expiry": "", "strike": "-1.000000",
     "lotsize": "1", "instrumenttype": "AMXIDX", "exch_seg": "NSE"},
    {"token": "55001", "symbol": "NIFTY15DEC2625950CE", "name": "NIFTY", "expiry": "15DEC2026",
     "strike": "2595000.000000", "lotsize": "65", "instrumenttype": "OPTIDX", "exch_seg": "NFO"},
    {"token": "55002", "symbol": "NIFTY15DEC2625950PE", "name": "NIFTY", "expiry": "15DEC2026",
     "strike": "2595000.000000", "lotsize": "65", "instrumenttype": "OPTIDX", "exch_seg": "NFO"},
    {"token": "1", "symbol": "RELIANCE-EQ", "name": "RELIANCE", "expiry": "", "strike": "-1.000000",
     "lotsize": "1", "instrumenttype": "", "exch_seg": "NSE"},
    {"token": "2", "symbol": "BADEXPIRY", "name": "X", "expiry": "soon", "strike": "100.0",
     "lotsize": "1", "instrumenttype": "OPTIDX", "exch_seg": "NFO"},
]


def parse(rows):
    return [item for item in map(Instrument.from_master_row, rows) if item is not None]


def test_master_rows_are_parsed_and_unrelated_rows_dropped():
    instruments = parse(RAW_ROWS)

    assert [item.symbol for item in instruments] == ["Nifty 50", "NIFTY15DEC2625950CE", "NIFTY15DEC2625950PE"]
    call = instruments[1]
    assert (call.strike, call.expiry, call.lot_size, call.option_type) == (25950.0, date(2026, 12, 15), 65, "CE")
    assert instruments[2].option_type == "PE"


def test_lookups_resolve_indices_and_options():
    master = InstrumentMaster(parse(RAW_ROWS))

    assert master.resolve("NIFTY", "NSE_INDEX").token == "99926000"
    assert master.resolve("NIFTY15DEC2625950PE", "NFO").token == "55002"
    assert master.resolve("NIFTY15DEC2625950PE", "BFO") is None
    assert master.option_expiries("NIFTY", "NFO") == [date(2026, 12, 15)]
    assert len(master.options("nifty", "nfo")) == 2
    assert master.index("UNKNOWN") is None
    # Main indices still resolve if a download omits them.
    assert InstrumentMaster([]).index("BANKNIFTY").token == INDEX_FALLBACK_TOKENS["BANKNIFTY"]


def test_master_is_downloaded_once_per_day_and_cached(tmp_path):
    downloads = []

    def download():
        downloads.append(1)
        return RAW_ROWS

    first = InstrumentMaster.load(tmp_path, download, today=date(2026, 12, 10))
    second = InstrumentMaster.load(tmp_path, download, today=date(2026, 12, 10))

    assert len(downloads) == 1
    assert second.resolve("NIFTY15DEC2625950CE", "NFO").token == first.resolve("NIFTY15DEC2625950CE", "NFO").token
    cached = json.loads((tmp_path / "angel_instruments_20261210.json").read_text())
    assert len(cached) == 3

    InstrumentMaster.load(tmp_path, download, today=date(2026, 12, 11))
    assert len(downloads) == 2
    assert not (tmp_path / "angel_instruments_20261210.json").exists()
