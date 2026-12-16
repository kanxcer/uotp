"""Offline checks for Render startup and the public service catalogue."""
import inspect
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from uotpbot import __main__ as app, pgstore
from uotpbot.catalog import load_catalog
from uotpbot.config import from_environment
from uotpbot.money import INR
from uotpbot.provider.base import AuthError
from tests.test_provider import make


def test_partial_price_union_and_bundled_fallback():
    provider, opener = make(
        "BAD_OPERATOR",
        '[{"servicecode":"Example","price":"8.25"},null,{"price":1},'
        '{"servicecode":"Broken","price":"NaN"},{"servicecode":"bad:slug","price":5}]',
        '{"data":[{"servicecode":"example","price":"12"},'
        '{"servicecode":"Example2","price":4}]}',
        prices_operators=("2", "3", "3", "4"),
    )
    catalog = load_catalog()
    before = len(catalog)
    app._enrich_catalog(catalog, provider)
    assert len(catalog) == before + 2
    assert catalog.get("example").list_price == INR("8.25")
    assert catalog.get("example2").list_price == INR(4)
    assert len(opener.calls) == 3
    assert all("action=getPrices" in call["url"] and "country=22" in call["url"]
               for call in opener.calls)
    # A price alone cannot authorize a new purchase path.
    assert not provider.can_serve("example")


def test_broken_rows_do_not_hide_the_rest_of_the_feed():
    provider, _ = make('{"data":[{"code":"a","cost":"0"},'
                       '{"code":"b","price":"-1"},{"service":"c","price":true},'
                       '{"servicecode":"d","price":"Infinity"},'
                       '{"code":"e","price":3},{"code":"e","price":"2.5"}]}')
    assert provider.get_prices() == {"e": INR("2.50")}


def test_auth_error_stops_discovery():
    provider, opener = make("BAD_KEY", prices_operators=("2", "3"))
    with pytest.raises(AuthError):
        provider.get_catalog_prices()
    assert len(opener.calls) == 1


def test_failed_feeds_retain_snapshot():
    provider, _ = make("BAD_OPERATOR", "BAD_OPERATOR", prices_operators=("2", "3"))
    catalog = load_catalog()
    before = list(catalog.services())
    app._enrich_catalog(catalog, provider)
    assert list(catalog.services()) == before


def test_env_price_overrides(monkeypatch):
    monkeypatch.setenv("UOTP_API_KEY", "test")
    monkeypatch.delenv("UOTP_PRICES_OPERATORS", raising=False)
    monkeypatch.setenv("UOTP_PRICES_OPERATOR", "7")
    assert from_environment().uotp.prices_operators == ("7",)
    monkeypatch.setenv("UOTP_PRICES_OPERATORS", "3, 5,3,,8")
    assert from_environment().uotp.prices_operators == ("3", "5", "8")


def test_database_startup_retries_without_local_fallback(monkeypatch, caplog):
    driver = SimpleNamespace(OperationalError=ConnectionError)
    monkeypatch.setattr(pgstore, "_import_psycopg", lambda: driver)
    connected = object()
    db = Mock(side_effect=[ConnectionError("tenant/user postgres.private-id not found"),
                           connected])
    monkeypatch.setattr(app, "make_ledger", db)
    sleep = Mock()
    monkeypatch.setattr(app.time, "sleep", sleep)
    settings = SimpleNamespace(database_url="configured")
    assert app._open_ledger(settings) is connected
    assert db.call_count == 2
    sleep.assert_called_once_with(2)
    assert "private-id" not in caplog.text
    assert "session pooler" in caplog.text
    db.side_effect = ConnectionError("password authentication failed private-id")
    with pytest.raises(RuntimeError, match="credentials") as error:
        app._open_ledger(settings)
    assert "private-id" not in str(error.value)
    assert db.call_count == 3
    assert settings.database_url == "configured"


def test_serve_never_deletes_registrations_at_startup():
    src = inspect.getsource(app._serve)
    assert "delete_newest_clones" not in src
    assert "prune_dead_clones" not in src
