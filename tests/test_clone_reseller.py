"""Clone bots: extra on our selling price, 5% of that extra, platform UPI."""

from __future__ import annotations

from decimal import Decimal

from uotpbot.bot.commands import CommandRouter
from uotpbot.bot.ui import MenuUI
from uotpbot.catalog import Catalog, ServiceCost, WalletPack
from uotpbot.createbot import CB_MARGIN_SUGGESTED, CB_OWN_API, CreateBotFlow
from uotpbot.engine import BotEngine, EngineConfig
from uotpbot.ledger import Ledger
from uotpbot.money import INR, Money
from uotpbot.pricing import Pricer, ResellerPricer, Strategy
from uotpbot.provider.mock import MockOutcome, MockProvider
from uotpbot.reseller import (
    clone_price,
    credit_earnings,
    earnings_balance,
    parse_percent,
    pending_withdrawals,
    request_withdraw,
    reseller_split,
    settle_withdraw,
)
from uotpbot.wallets import ScopedWallets, SqliteWallets
from uotpbot.whitelabel import (
    DEFAULT_PLATFORM_FEE,
    SubBot,
    SubBotMode,
    SubBotRegistry,
)

GOOD_TOKEN = "123456789:AAF1234567890abcdefghijklmnopqrstuvw"


def test_blinkit_example_14_50_at_38_percent():
    ours = INR("14.50")
    theirs = clone_price(ours, Decimal("0.38"))
    assert theirs == INR("20.01")
    split = reseller_split(theirs, Decimal("0.38"), Decimal("0.05"))
    assert split.wholesale == INR("14.50")
    assert split.extra == INR("5.51")
    assert split.platform_cut == INR("0.28")
    assert split.owner_share == INR("5.23")
    assert split.extra == split.platform_cut + split.owner_share


def test_parse_percent_accepts_38_and_fraction():
    assert parse_percent("38") == Decimal("0.38")
    assert parse_percent("38%") == Decimal("0.38")
    assert parse_percent("0.38") == Decimal("0.38")
    assert parse_percent("0") is None
    assert parse_percent("nope") is None


def test_earnings_credit_and_withdraw_round_trip():
    store = SqliteWallets(":memory:")
    credit_earnings(store, "owner1", INR("5.23"))
    assert earnings_balance(store, "owner1") == INR("5.23")
    wd = request_withdraw(store, "owner1", INR("5.23"), "me@okaxis")
    assert earnings_balance(store, "owner1").is_zero
    pending = pending_withdrawals(store)
    assert len(pending) == 1 and pending[0]["id"] == wd
    settle_withdraw(store, wd, paid=False)
    assert earnings_balance(store, "owner1") == INR("5.23")


def test_createbot_never_offers_own_api():
    flow = CreateBotFlow(SubBotRegistry(), token_verifier=lambda t, **k: (True, "x"))
    flow.start("u1")
    asked = flow.on_text("u1", GOOD_TOKEN)
    labels = " ".join(
        [l for l, _ in (asked.buttons or [])]
        + [l for row in (asked.rows or []) for l, _ in row]
    ).lower()
    assert "api" not in labels
    stale = flow.on_button("u1", CB_OWN_API)
    assert "not available" in stale.reply.lower()
    flow.start("u1")
    flow.on_text("u1", GOOD_TOKEN)
    shown = flow.on_button("u1", CB_MARGIN_SUGGESTED)
    assert "38%" in shown.reply
    assert "own YC OTP API" in shown.reply


def _clone_rig():
    catalog = Catalog({
        "blinkit": ServiceCost(
            "blinkit", "Blinkit", "food", INR(10),
            Decimal("0.94"), Decimal("0.04"), Decimal("0.95"),
        ),
    }, (WalletPack("Pro", INR(1000), INR(1150)),))
    ledger = Ledger()
    inner = Pricer(catalog, strategy=Strategy.EXACT_MARKUP, markup=Decimal("0.45"))
    pricer = ResellerPricer(inner, Decimal("0.38"))
    provider = MockProvider({"blinkit": INR(10)}, balance=INR(5000), seed=3)
    engine = BotEngine(
        catalog, provider, ledger, pricer,
        config=EngineConfig(retry_cap=1, otp_timeout_seconds=0.4, poll_interval=0.01),
    )
    store = SqliteWallets(":memory:")
    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="clone-owner",
        wallets=ScopedWallets(store, "clone1"),
        is_clone=True, reseller_rate=Decimal("0.38"),
        clone_bot_id="clone1", platform_wallets=store,
        platform_owner_id="platform-owner", margin_fee_rate=Decimal("0.05"),
        clone_bot_token="123:AAFclonexxxxxxxxxxxxxxxxxxxxxxxxxxx",
        platform_bot_token="123:AAFplatformxxxxxxxxxxxxxxxxxxxxxxx",
    )
    ui = MenuUI(router, famgateway_api_key="fg-key-xxxxxx")
    return router, ui, store, provider, ledger, pricer


def test_reseller_pricer_multiplies_our_shelf_price():
    _, _, _, _, ledger, pricer = _clone_rig()
    try:
        cost = pricer.catalog.get("blinkit")
        # inner exact markup: 10 * 1.45 = 14.50; 38% extra → 20.01
        assert pricer.price(cost).gross_price == INR("20.01")
    finally:
        ledger.close()


def test_otp_success_credits_95_percent_of_extra():
    router, _, store, provider, ledger, _ = _clone_rig()
    try:
        router.credit("cust", INR(50))
        provider.force_next(MockOutcome("success", otp="111111"))
        reply = router.purchase("cust", "blinkit")
        assert reply.ok
        assert earnings_balance(store, "clone-owner") == INR("5.23")
    finally:
        ledger.close()


def test_failed_order_does_not_credit_earnings():
    router, _, store, provider, ledger, _ = _clone_rig()
    try:
        router.credit("cust", INR(50))
        provider.force_next(MockOutcome("unavailable"))
        reply = router.purchase("cust", "blinkit")
        assert not reply.ok
        assert earnings_balance(store, "clone-owner").is_zero
    finally:
        ledger.close()


def test_clone_admin_hides_platform_tools():
    router, ui, _, _, ledger, _ = _clone_rig()
    try:
        panel = ui.admin_panel("clone-owner")
        blob = panel.text + " ".join(
            lbl for row in (panel.rows or ()) for lbl, _ in row
        )
        assert "Withdraw" in blob
        assert "Add balance" not in blob
        assert "Deduct" not in blob
        assert "Clone-bot" not in blob
        assert "Top-ups" not in blob
        assert "Payment QR" not in blob
        assert "FamGateway" not in blob
        assert "Users may use bot" not in blob
        datas = {d for row in (panel.rows or ()) for _l, d in row}
        assert "a:on" not in datas
        assert "a:cb" not in datas
        blocked = ui.button("clone-owner", "ax:credit")
        assert not blocked.ok
        blocked2 = ui.button("clone-owner", "a:cb")
        assert not blocked2.ok
        blocked3 = ui.button("clone-owner", "ax:fg")
        assert not blocked3.ok
        blocked4 = ui.button("clone-owner", "a:on")
        assert not blocked4.ok
        blocked5 = ui.button("clone-owner", "a:uc")
        assert not blocked5.ok
        blocked6 = ui.button("clone-owner", "ax:smmkey")
        assert not blocked6.ok
        blocked7 = ui.button("clone-owner", "a:smm")
        assert not blocked7.ok
        assert "ax:smmkey" not in datas
        assert "a:smm" not in datas
    finally:
        ledger.close()


def test_clone_topup_without_platform_key_refuses_screenshot():
    catalog = Catalog({
        "x": ServiceCost("x", "X", "other", INR(10), Decimal("1"), Decimal("0"), Decimal("1")),
    }, (WalletPack("P", INR(100), INR(100)),))
    ledger = Ledger()
    pricer = Pricer(catalog)
    engine = BotEngine(catalog, MockProvider({}, balance=INR(0)), ledger, pricer)
    store = SqliteWallets(":memory:")
    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="clone-owner",
        wallets=ScopedWallets(store, "c1"),
        is_clone=True, reseller_rate=Decimal("0.38"),
        clone_bot_id="c1", platform_wallets=store,
    )
    ui = MenuUI(router)  # no FamGateway key
    try:
        card = ui.topup_card("cust")
        assert not card.ok
        assert "platform" in card.text.lower()
    finally:
        ledger.close()


def test_fg_order_is_written_unscoped_with_clone_scope():
    """Clone payments must be visible to the platform webhook."""
    router, ui, store, _, ledger, _ = _clone_rig()
    try:
        class _Order:
            order_id = "ord-clone-1"
            payable_amount = Decimal("20")
            qr_url = "https://example/qr.png"

        class _Client:
            def create_order(self, amount, webhook_url=""):
                return _Order()

        ui._fg_client = _Client()
        reply = ui._begin_fg_topup("cust99", INR(20))
        final = reply.deferred("cust99")
        assert "ord-clone-1" in final.text
        assert store.kv_get("fg_order:ord-clone-1") == "cust99"
        assert store.kv_get("fg_scope:ord-clone-1") == "clone1"
        assert store.kv_get("fg_token:ord-clone-1")
        # Scoped view must NOT have been the only write.
        scoped = ScopedWallets(store, "clone1")
        assert scoped.kv_get("fg_order:ord-clone-1") in (None, "")
    finally:
        ledger.close()

def _labels(reply):
    out = []
    for row in (reply.rows or ()):
        out.extend(row)
    if reply.buttons:
        out.extend(reply.buttons)
    return out


def test_clone_run_your_own_bot_follows_platform_switch():
    """Main Clone-bot ON also shows the button on clones; clones cannot toggle it."""
    catalog = Catalog({
        "blinkit": ServiceCost(
            "blinkit", "Blinkit", "food", INR(10),
            Decimal("0.94"), Decimal("0.04"), Decimal("0.95"),
        ),
    }, (WalletPack("Pro", INR(1000), INR(1150)),))
    ledger = Ledger()
    pricer = Pricer(catalog)
    provider = MockProvider({"blinkit": INR(10)}, balance=INR(5000), seed=3)
    engine = BotEngine(catalog, provider, ledger, pricer)
    store = SqliteWallets(":memory:")
    registry = SubBotRegistry()
    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="clone-owner",
        wallets=ScopedWallets(store, "clone1"),
        is_clone=True, reseller_rate=Decimal("0.38"),
        clone_bot_id="clone1", platform_wallets=store,
        platform_owner_id="platform-owner", margin_fee_rate=Decimal("0.05"),
        subbots=registry, platform_fee=DEFAULT_PLATFORM_FEE,
    )
    ui = MenuUI(router)
    try:
        assert ui.createbot_enabled() is False
        assert ("🤖 Create my own clone", "cb") not in _labels(ui.main_menu("cust"))
        store.kv_set("feature_createbot", "1")
        assert ui.createbot_enabled() is True
        assert ("🤖 Create my own clone", "cb") in _labels(ui.main_menu("cust"))
        landing = ui.button("cust", "cb")
        labs = " ".join(l for l, _ in _labels(landing))
        assert "My bots" in labs
        assert "Create" in labs or "add bot" in labs.lower()
        blocked = ui.button("clone-owner", "a:cb")
        assert not blocked.ok
        assert ui.createbot_enabled() is True
        assert store.kv_get("feature_createbot") == "1"
        assert ui._toggle_createbot() is True
        assert store.kv_get("feature_createbot") == "1"
        panel = ui.admin_panel("clone-owner")
        blob = panel.text + " ".join(l for l, _ in _labels(panel))
        datas = {d for _l, d in _labels(panel)}
        assert "Users may use bot" not in blob
        assert "Clone-bot" not in blob
        assert "a:on" not in datas
        assert "a:cb" not in datas
        store.kv_set("feature_createbot", "0")
        assert ui.createbot_enabled() is False
        assert ("🤖 Create my own clone", "cb") not in _labels(ui.main_menu("cust"))
        off = ui.text("cust", "/createbot")
        assert not off.ok
        assert "turned OFF" in off.text
    finally:
        ledger.close()

def test_main_admin_lists_every_clone_with_owner_and_stats():
    """Platform owner panel has a Clone bots list: owner, extra %, status."""
    catalog = Catalog({
        "blinkit": ServiceCost(
            "blinkit", "Blinkit", "food", INR(10),
            Decimal("0.94"), Decimal("0.04"), Decimal("0.95"),
        ),
    }, (WalletPack("Pro", INR(1000), INR(1150)),))
    ledger = Ledger()
    pricer = Pricer(catalog)
    provider = MockProvider({"blinkit": INR(10)}, balance=INR(5000), seed=3)
    engine = BotEngine(catalog, provider, ledger, pricer)
    store = SqliteWallets(":memory:")
    registry = SubBotRegistry()
    a = SubBot(
        owner_id="ownerA", bot_token=GOOD_TOKEN,
        mode=SubBotMode.PLATFORM_API, fee=DEFAULT_PLATFORM_FEE,
        reseller_rate=Decimal("0.38"),
        bot_username="CloneAlpha",
    )
    b = SubBot(
        owner_id="ownerB",
        bot_token="987654321:AAG9876543210zyxwvutsrqponmlkjihgfedc",
        mode=SubBotMode.PLATFORM_API, fee=DEFAULT_PLATFORM_FEE,
        reseller_rate=Decimal("0.20"),
        bot_username="CloneBeta",
    )
    registry.add(a)
    registry.add(b)
    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="platform-owner",
        wallets=store, subbots=registry, platform_fee=DEFAULT_PLATFORM_FEE,
    )
    ui = MenuUI(router)
    try:
        panel = ui.admin_panel("platform-owner")
        blob = panel.text + " ".join(l for row in (panel.rows or ()) for l, _ in row)
        assert "Clone bots" in blob
        assert "a:cl" in {d for row in (panel.rows or ()) for _l, d in row}
        assert "ownerA" not in panel.text  # list is on the dedicated screen
        listing = ui.button("platform-owner", "a:cl")
        assert listing.ok
        assert "ownerA" in listing.text
        assert "ownerB" in listing.text
        assert "@CloneAlpha" in listing.text
        assert "@CloneBeta" in listing.text
        ldata = [d for row in (listing.rows or ()) for _l, d in row]
        assert not any(str(d).startswith("url:tg://") for d in ldata)
        assert "url:https://t.me/CloneAlpha" in ldata
        assert "url:https://t.me/CloneBeta" in ldata
        assert any(str(d).startswith("a:cld:") for d in ldata)
        assert "38%" in listing.text
        assert "20%" in listing.text
        assert a.bot_token not in listing.text
        detail = ui.button("platform-owner", f"a:cld:{a.id}")
        assert detail.ok
        assert "ownerA" in detail.text
        assert "@CloneAlpha" in detail.text
        ddata = [d for row in (detail.rows or ()) for _l, d in row]
        assert not any(str(d).startswith("url:tg://") for d in ddata)
        assert "url:https://t.me/CloneAlpha" in ddata
        assert "38%" in detail.text
        assert a.bot_token not in detail.text
        assert "a:clr:" + a.id in {d for row in (detail.rows or ()) for _l, d in row}
        assert "a:clx:" + a.id in {d for row in (listing.rows or ()) for _l, d in row}
        assert "a:clx:" + a.id in {d for row in (detail.rows or ()) for _l, d in row}
        # A clone owner must not open this platform tool.
        clone_router = CommandRouter(
            engine, catalog, pricer, ledger, owner_id="ownerA",
            wallets=ScopedWallets(store, a.id),
            is_clone=True, clone_bot_id=a.id, platform_wallets=store,
            subbots=registry, platform_fee=DEFAULT_PLATFORM_FEE,
        )
        clone_ui = MenuUI(clone_router)
        blocked = clone_ui.button("ownerA", "a:cl")
        assert not blocked.ok
        clone_panel = clone_ui.admin_panel("ownerA")
        datas = {d for row in (clone_panel.rows or ()) for _l, d in row}
        assert "a:cl" not in datas
    finally:
        ledger.close()


def test_clone_list_fills_missing_username_from_lookup():
    """Existing clones with empty bot_username still get @handle + Open."""
    catalog = Catalog({
        "blinkit": ServiceCost(
            "blinkit", "Blinkit", "food", INR(10),
            Decimal("0.94"), Decimal("0.04"), Decimal("0.95"),
        ),
    }, (WalletPack("Pro", INR(1000), INR(1150)),))
    ledger = Ledger()
    pricer = Pricer(catalog)
    provider = MockProvider({"blinkit": INR(10)}, balance=INR(5000), seed=3)
    engine = BotEngine(catalog, provider, ledger, pricer)
    store = SqliteWallets(":memory:")
    registry = SubBotRegistry()
    clone = SubBot(
        owner_id="ownerA", bot_token=GOOD_TOKEN,
        mode=SubBotMode.PLATFORM_API, fee=DEFAULT_PLATFORM_FEE,
        reseller_rate=Decimal("0.38"),
    )
    registry.add(clone)
    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="platform-owner",
        wallets=store, subbots=registry, platform_fee=DEFAULT_PLATFORM_FEE,
    )
    ui = MenuUI(router)
    ui.clone_username_fn = lambda token: "LiveCloneBot"
    try:
        listing = ui.button("platform-owner", "a:cl")
        assert "@LiveCloneBot" in listing.text
        ldata = [d for row in (listing.rows or ()) for _l, d in row]
        assert "url:https://t.me/LiveCloneBot" in ldata
        assert registry.find(clone.id).bot_username == "LiveCloneBot"
        detail = ui.button("platform-owner", f"a:cld:{clone.id}")
        assert "@LiveCloneBot" in detail.text
        assert "url:https://t.me/LiveCloneBot" in [
            d for row in (detail.rows or ()) for _l, d in row]
    finally:
        ledger.close()


def test_clone_list_omits_open_button_without_username():
    """No @username → no t.me button (empty URL would kill the whole keyboard)."""
    catalog = Catalog({
        "blinkit": ServiceCost(
            "blinkit", "Blinkit", "food", INR(10),
            Decimal("0.94"), Decimal("0.04"), Decimal("0.95"),
        ),
    }, (WalletPack("Pro", INR(1000), INR(1150)),))
    ledger = Ledger()
    pricer = Pricer(catalog)
    provider = MockProvider({"blinkit": INR(10)}, balance=INR(5000), seed=3)
    engine = BotEngine(catalog, provider, ledger, pricer)
    store = SqliteWallets(":memory:")
    registry = SubBotRegistry()
    clone = SubBot(
        owner_id="ownerA", bot_token=GOOD_TOKEN,
        mode=SubBotMode.PLATFORM_API, fee=DEFAULT_PLATFORM_FEE,
        reseller_rate=Decimal("0.38"),
    )
    registry.add(clone)
    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="platform-owner",
        wallets=store, subbots=registry, platform_fee=DEFAULT_PLATFORM_FEE,
    )
    ui = MenuUI(router)
    ui.clone_username_fn = False
    try:
        listing = ui.button("platform-owner", "a:cl")
        ldata = [d for row in (listing.rows or ()) for _l, d in row]
        assert not any(str(d).startswith("url:") for d in ldata)
        assert clone.id[:8] in listing.text or clone.id in listing.text
        detail = ui.button("platform-owner", f"a:cld:{clone.id}")
        ddata = [d for row in (detail.rows or ()) for _l, d in row]
        assert not any(str(d).startswith("url:") for d in ddata)
        assert "Open clone" not in " ".join(
            l for row in (detail.rows or ()) for l, _ in row)
    finally:
        ledger.close()


def test_clone_list_hides_stale_crash_when_poller_is_live():
    """Live 2026-09-08: list said live — NameError: note_telegram_loop.

    The supervisor keeps the last crash string even after a successful
    restart. A live clone must not look broken.
    """
    catalog = Catalog({
        "blinkit": ServiceCost(
            "blinkit", "Blinkit", "food", INR(10),
            Decimal("0.94"), Decimal("0.04"), Decimal("0.95"),
        ),
    }, (WalletPack("Pro", INR(1000), INR(1150)),))
    ledger = Ledger()
    pricer = Pricer(catalog)
    provider = MockProvider({"blinkit": INR(10)}, balance=INR(5000), seed=3)
    engine = BotEngine(catalog, provider, ledger, pricer)
    store = SqliteWallets(":memory:")
    registry = SubBotRegistry()
    clone = SubBot(
        owner_id="8362763548", bot_token=GOOD_TOKEN,
        mode=SubBotMode.PLATFORM_API, fee=DEFAULT_PLATFORM_FEE,
        reseller_rate=Decimal("0.38"),
    )
    registry.add(clone)

    class _Mgr:
        def running(self):
            return [clone.id]

        def errors(self):
            return {clone.id: "NameError: name 'note_telegram_loop' is not defined"}

    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="platform-owner",
        wallets=store, subbots=registry, platform_fee=DEFAULT_PLATFORM_FEE,
        subbot_manager=_Mgr(),
    )
    ui = MenuUI(router)
    ui.clone_username_fn = False
    try:
        listing = ui.button("platform-owner", "a:cl")
        assert listing.ok
        assert clone.id in listing.text
        assert "live" in listing.text
        assert "NameError" not in listing.text
        assert "note_telegram_loop" not in listing.text
        detail = ui.button("platform-owner", f"a:cld:{clone.id}")
        assert "NameError" not in detail.text
        assert "live" in detail.text.lower()
    finally:
        ledger.close()


def test_clone_withdraw_request_pings_platform_bot_not_clone():
    """Payout request must land on YC OTP (platform token), not the clone chat."""
    router, ui, store, _, ledger, _ = _clone_rig()
    sent = []
    ui.direct_send_fn = lambda t, c, x: sent.append((t, c, x)) or True
    try:
        credit_earnings(store, "clone-owner", INR(100))
        ui.button("clone-owner", "ax:withdraw")
        reply = ui.text("clone-owner", "50 name@okaxis")
        assert reply.ok
        assert not reply.notify
        assert "Withdrawal request submitted" in reply.text
        assert "Pending" in reply.text
        assert sent, "platform owner must be pinged via the main bot token"
        tok, chat, text = sent[0]
        assert tok == router.platform_bot_token
        assert chat == "platform-owner"
        assert "Clone payout request" in text
        assert "50" in text
        pending = pending_withdrawals(store)
        assert len(pending) == 1
        assert pending[0].get("bot_id") == "clone1"
        assert store.kv_get("wd_upi:clone-owner") == "name@okaxis"
    finally:
        ledger.close()


def test_clone_withdraw_saves_upi_and_one_tap_submits():
    """Add UPI once; Withdraw now submits instantly with a pending receipt."""
    from uotpbot.reseller import payout_upi

    router, ui, store, _, ledger, _ = _clone_rig()
    sent = []
    ui.direct_send_fn = lambda t, c, x: sent.append((t, c, x)) or True
    try:
        credit_earnings(store, "clone-owner", INR(80))
        hub = ui.button("clone-owner", "ax:withdraw")
        assert hub.ok
        assert "not set" in hub.text.lower()
        datas = {d for row in (hub.rows or ()) for _l, d in row}
        assert "ax:wdupi" in datas
        assert "ax:wdall" not in datas
        prompt = ui.button("clone-owner", "ax:wdupi")
        assert "UPI" in prompt.text
        saved = ui.text("clone-owner", "me@okaxis")
        assert saved.ok
        assert "UPI saved" in saved.text
        assert payout_upi(store, "clone-owner") == "me@okaxis"
        assert "Withdraw" in saved.text
        assert "ax:wdall" in {d for row in (saved.rows or ()) for _l, d in row}
        sent.clear()
        done = ui.button("clone-owner", "ax:wdall")
        assert done.ok
        assert "Withdrawal request submitted" in done.text
        assert "Pending" in done.text
        assert "me@okaxis" in done.text
        assert "80" in done.text
        assert earnings_balance(store, "clone-owner").is_zero
        pending = pending_withdrawals(store)
        assert len(pending) == 1
        assert pending[0]["upi"] == "me@okaxis"
        assert sent and sent[0][1] == "platform-owner"
        # Change UPI without withdrawing.
        ui.button("clone-owner", "ax:wdupi")
        changed = ui.text("clone-owner", "new@ybl")
        assert changed.ok
        assert payout_upi(store, "clone-owner") == "new@ybl"
        # Different amount uses the saved UPI.
        credit_earnings(store, "clone-owner", INR(25))
        ui.button("clone-owner", "ax:wdamt")
        part = ui.text("clone-owner", "10")
        assert part.ok
        assert "Withdrawal request submitted" in part.text
        assert "new@ybl" in part.text
        assert earnings_balance(store, "clone-owner") == INR(15)
    finally:
        ledger.close()


def test_paid_payout_button_drops_the_row():
    """Tapping ✅ Paid (apw:) must settle and remove the request from the list.

    The payouts screen always rendered Paid/Decline buttons, but button()
    never dispatched ``apw`` / ``adw``, so an already-accepted request kept
    showing under 💸 Clone payouts.
    """
    catalog = Catalog({
        "blinkit": ServiceCost(
            "blinkit", "Blinkit", "food", INR(10),
            Decimal("0.94"), Decimal("0.04"), Decimal("0.95"),
        ),
    }, (WalletPack("Pro", INR(1000), INR(1150)),))
    ledger = Ledger()
    pricer = Pricer(catalog)
    provider = MockProvider({"blinkit": INR(10)}, balance=INR(5000), seed=3)
    engine = BotEngine(catalog, provider, ledger, pricer)
    store = SqliteWallets(":memory:")
    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="platform-owner",
        wallets=store,
    )
    ui = MenuUI(router)
    try:
        credit_earnings(store, "clone-owner", INR(80))
        wd = request_withdraw(store, "clone-owner", INR(40), "me@okaxis")
        listing = ui.button("platform-owner", "a:wd")
        assert listing.ok
        assert wd in listing.text
        assert f"apw:{wd}" in {d for row in (listing.rows or ()) for _l, d in row}
        paid = ui.button("platform-owner", f"apw:{wd}")
        assert paid.ok, paid.text
        assert "Marked paid" in paid.text
        assert "Nothing waiting" in paid.text
        again = ui.button("platform-owner", "a:wd")
        assert again.ok
        assert "Nothing waiting" in again.text
        assert wd not in again.text
        assert pending_withdrawals(store) == []
        stale = ui.button("platform-owner", f"apw:{wd}")
        assert not stale.ok
        assert "isn't pending" in stale.text
    finally:
        ledger.close()


def test_settle_payout_pings_clone_owner_on_clone_bot():
    """Mark paid/decline must notify the clone owner on their clone, not YC OTP."""
    catalog = Catalog({
        "blinkit": ServiceCost(
            "blinkit", "Blinkit", "food", INR(10),
            Decimal("0.94"), Decimal("0.04"), Decimal("0.95"),
        ),
    }, (WalletPack("Pro", INR(1000), INR(1150)),))
    ledger = Ledger()
    pricer = Pricer(catalog)
    provider = MockProvider({"blinkit": INR(10)}, balance=INR(5000), seed=3)
    engine = BotEngine(catalog, provider, ledger, pricer)
    store = SqliteWallets(":memory:")
    registry = SubBotRegistry()
    clone = SubBot(
        owner_id="clone-owner", bot_token=GOOD_TOKEN,
        mode=SubBotMode.PLATFORM_API, fee=DEFAULT_PLATFORM_FEE,
        reseller_rate=Decimal("0.38"),
    )
    registry.add(clone)
    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="platform-owner",
        wallets=store, subbots=registry, platform_fee=DEFAULT_PLATFORM_FEE,
        platform_bot_token="123:AAFplatformxxxxxxxxxxxxxxxxxxxxxxx",
    )
    ui = MenuUI(router)
    sent = []
    ui.direct_send_fn = lambda t, c, x: sent.append((t, c, x)) or True
    try:
        credit_earnings(store, "clone-owner", INR(80))
        wd = request_withdraw(
            store, "clone-owner", INR(40), "me@okaxis", bot_id=clone.id)
        paid = ui.settle_payout("platform-owner", wd, paid=True)
        assert paid.ok
        assert not paid.notify
        assert sent
        tok, chat, text = sent[0]
        assert tok == GOOD_TOKEN
        assert chat == "clone-owner"
        assert "Payout" in text or "sent" in text.lower()
        sent.clear()
        credit_earnings(store, "clone-owner", INR(20))
        wd2 = request_withdraw(
            store, "clone-owner", INR(10), "me@okaxis", bot_id=clone.id)
        declined = ui.settle_payout("platform-owner", wd2, paid=False)
        assert declined.ok
        assert not declined.notify
        assert sent
        tok, chat, text = sent[0]
        assert tok == GOOD_TOKEN
        assert chat == "clone-owner"
        assert "declined" in text.lower()
    finally:
        ledger.close()


def test_platform_owner_can_delete_a_clone_from_admin():
    catalog = Catalog({
        "blinkit": ServiceCost(
            "blinkit", "Blinkit", "food", INR(10),
            Decimal("0.94"), Decimal("0.04"), Decimal("0.95"),
        ),
    }, (WalletPack("Pro", INR(1000), INR(1150)),))
    ledger = Ledger()
    pricer = Pricer(catalog)
    engine = BotEngine(
        catalog, MockProvider({"blinkit": INR(10)}, balance=INR(5000), seed=3),
        ledger, pricer,
    )
    store = SqliteWallets(":memory:")
    registry = SubBotRegistry()
    clone = SubBot(
        owner_id="ownerA", bot_token=GOOD_TOKEN,
        mode=SubBotMode.PLATFORM_API, fee=DEFAULT_PLATFORM_FEE,
        reseller_rate=Decimal("0.38"), bot_username="DoomedClone",
    )
    registry.add(clone)
    stopped = []

    class _Mgr:
        def running(self):
            return [clone.id] if registry.find(clone.id) else []

        def errors(self):
            return {}

        def stop(self, bot_id, timeout=10.0):
            stopped.append(bot_id)
            return True

    router = CommandRouter(
        engine, catalog, pricer, ledger, owner_id="platform-owner",
        wallets=store, subbots=registry, platform_fee=DEFAULT_PLATFORM_FEE,
        subbot_manager=_Mgr(),
    )
    ui = MenuUI(router)
    ui.clone_username_fn = False
    try:
        stranger = ui.button("not-owner", f"a:clx:{clone.id}")
        assert not stranger.ok
        assert registry.find(clone.id) is not None
        clone_router = CommandRouter(
            engine, catalog, pricer, ledger, owner_id="ownerA",
            wallets=ScopedWallets(store, "x"),
            is_clone=True, clone_bot_id="x", platform_wallets=store,
            subbots=registry, platform_fee=DEFAULT_PLATFORM_FEE,
        )
        clone_ui = MenuUI(clone_router)
        clone_ui.clone_username_fn = False
        blocked = clone_ui.button("ownerA", f"a:clx:{clone.id}")
        assert not blocked.ok
        assert "isn't on clone bots" in blocked.text.lower()
        assert registry.find(clone.id) is not None
        ask = ui.button("platform-owner", f"a:clx:{clone.id}")
        assert ask.ok
        assert "cannot be undone" in ask.text.lower()
        assert f"a:clok:{clone.id}" in {d for row in (ask.rows or ()) for _l, d in row}
        gone = ui.button("platform-owner", f"a:clok:{clone.id}")
        assert gone.ok
        assert "Deleted clone @DoomedClone" in gone.text
        assert registry.find(clone.id) is None
        assert stopped == [clone.id]
        again = clone_ui.button("ownerA", f"a:clok:{clone.id}")
        assert not again.ok
    finally:
        ledger.close()


def test_delete_newest_clones_drops_latest_rows():
    from uotpbot.whitelabel import delete_newest_clones
    from uotpbot.wallets import claim_kv

    registry = SubBotRegistry()
    bots = []
    for i in range(5):
        bots.append(registry.add(SubBot(
            owner_id=f"u{i}",
            bot_token=f"{1000 + i}:AAF{'x' * 32}",
            mode=SubBotMode.PLATFORM_API, fee=DEFAULT_PLATFORM_FEE,
            created_at=f"2026-09-0{i + 1}T00:00:00+00:00",
        )))
    stopped = []
    gone = delete_newest_clones(registry, 2, stop_fn=lambda bid, **k: stopped.append(bid))
    assert [b.id for b in gone] == [bots[-2].id, bots[-1].id]
    assert stopped == [bots[-2].id, bots[-1].id]
    assert registry.count() == 3
    assert registry.find(bots[0].id) is not None
    store = SqliteWallets(":memory:")
    assert claim_kv(store, "trim_newest_clones_v1")
    assert not claim_kv(store, "trim_newest_clones_v1")
    gone2 = delete_newest_clones(registry, 0)
    assert gone2 == []
    assert registry.count() == 3

