import json
from datetime import date

import pytest

import core.angel_instruments as instruments_module
from core.angel_instruments import Instrument, InstrumentMaster


def raw(**overrides):
    row = {"token": "1", "symbol": "NIFTY15DEC2625950CE", "name": "NIFTY", "expiry": "15DEC2026",
           "strike": "2595000.000000", "lotsize": "65", "instrumenttype": "OPTIDX", "exch_seg": "NFO"}
    row.update(overrides)
    return row


def test_unusual_master_values_are_tolerated():
    no_strike = Instrument.from_master_row(raw(strike="oops", lotsize="many"))
    assert no_strike.strike is None and no_strike.lot_size == 1
    index = Instrument.from_master_row(raw(strike="-1.000000", instrumenttype="AMXIDX", expiry="", exch_seg="NSE"))
    assert index.strike is None and index.expiry is None and index.option_type is None


def test_cache_round_trip_preserves_instruments():
    original = Instrument.from_master_row(raw())
    assert Instrument.from_cache(original.to_cache()) == original

    index = Instrument.from_master_row(raw(expiry="", strike="-1", instrumenttype="AMXIDX", exch_seg="NSE"))
    assert Instrument.from_cache(index.to_cache()) == index


def test_rows_without_tokens_or_symbols_are_skipped():
    blank = Instrument("", "X", "N", "NFO", "OPTIDX", date(2026, 12, 15), 100.0, 1)
    master = InstrumentMaster([blank])

    assert master.resolve("X", "NFO") is None


def test_download_helper_returns_rows_or_fails(monkeypatch):
    class Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    monkeypatch.setattr(instruments_module.requests, "get", lambda url, timeout: Response([raw()]))
    assert instruments_module._download_master() == [raw()]

    monkeypatch.setattr(instruments_module.requests, "get", lambda url, timeout: Response([]))
    with pytest.raises(RuntimeError, match="no data"):
        instruments_module._download_master()


def test_empty_or_unusable_downloads_are_rejected(tmp_path):
    with pytest.raises(RuntimeError, match="no usable rows"):
        InstrumentMaster.load(tmp_path, lambda: [{"exch_seg": "MCX", "instrumenttype": "FUTCOM"}], today=date(2026, 12, 10))
    assert not list(tmp_path.glob("angel_instruments_*.json"))


def test_a_corrupt_cache_is_replaced_by_a_fresh_download(tmp_path):
    (tmp_path / "angel_instruments_20261210.json").write_text("{corrupt")

    master = InstrumentMaster.load(tmp_path, lambda: [raw()], today=date(2026, 12, 10))

    assert master.resolve("NIFTY15DEC2625950CE", "NFO").token == "1"
    assert json.loads((tmp_path / "angel_instruments_20261210.json").read_text())[0]["symbol"] == "NIFTY15DEC2625950CE"


def test_cache_directory_can_be_configured(monkeypatch, tmp_path):
    monkeypatch.setenv("ANGEL_INSTRUMENT_CACHE_DIR", str(tmp_path / "custom"))

    InstrumentMaster.load(download=lambda: [raw()], today=date(2026, 12, 10))

    assert (tmp_path / "custom" / "angel_instruments_20261210.json").exists()


def test_indices_resolve_by_symbol_or_script_name():
    nifty = Instrument("99926000", "Nifty 50", "NIFTY", "NSE", "AMXIDX", None, None, 1)
    master = InstrumentMaster([nifty])

    assert master.index("NIFTY") is nifty
    assert master.resolve("Nifty 50", "NSE") is nifty
    assert master.resolve("RELIANCE", "NSE") is None
    assert master.index("FINNIFTY") is None
