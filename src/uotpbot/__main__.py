"""``python -m uotpbot`` entry point.

Modes::

    python -m uotpbot serve     HTTP server on $PORT + Telegram poller (deploy)
    python -m uotpbot check     verify config and provider, then exit (CI/smoke)
    python -m uotpbot <cmd>     anything else is forwarded to the CLI

``serve`` is what a platform Web Service should run: it binds ``$PORT``,
answers ``/healthz`` and ``/readyz``, and runs the Telegram poller in a
background thread.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from .whitelabel import MultiBotManager, SubBotRegistry

from .cli import main as cli_main
from .config import ConfigError, Settings, from_environment
from .engine import BotEngine
from .money import Rate
from .provider.base import ProviderError, ServiceUnavailable
from .pricing import Pricer
from .store import backend_name, make_ledger, make_registry

log = logging.getLogger("uotpbot")

#: Paths that are wiped on every deploy on platforms like Render. A sqlite
#: ledger stored here is silently destroyed by the next release, which means
#: the audit trail -- and any unreconciled order -- disappears.
EPHEMERAL_PREFIXES = ("/opt/render", "/var/task", "/tmp", "/app")


def _warn_if_ephemeral(path: str, *, var: str = "LEDGER_PATH") -> None:
    """Shout when a database sits on storage that a redeploy will wipe."""
    resolved = str(Path(path).resolve())
    if any(resolved.startswith(p) for p in EPHEMERAL_PREFIXES):
        log.warning(
            "%s=%s is on ephemeral storage and WILL BE WIPED on the next "
            "deploy. For the ledger that means the whole audit trail; for the "
            "sub-bot registry it means every white-label bot and the fee terms "
            "its owner agreed to. Attach a persistent disk and point %s at it "
            "(e.g. /var/data/), or move to a managed database.",
            var, resolved, var,
        )



def _enrich_catalog(catalog, provider) -> None:
    """Add missing handler-vocab services and overlay live getPrices.

    Markup is unchanged: only the provider cost (list_price) moves. A live
    getPrices failure is non-fatal — the bundled CSV stays in force.
    """
    from .catalog import ingest_handler_vocab

    try:
        n = ingest_handler_vocab(catalog)
        if n:
            log.info("catalogue: added %s missing services from handler vocab", n)
    except Exception as exc:  # noqa: BLE001
        log.warning("catalogue vocab ingest skipped: %s", exc)
    get_prices = (getattr(provider, "get_catalog_prices", None)
                  or getattr(provider, "get_prices", None))
    if not callable(get_prices):
        return
    try:
        prices = get_prices() or {}
    except Exception as exc:  # noqa: BLE001 - CSV stays
        log.warning("catalogue: live prices skipped (%s), using snapshot", type(exc).__name__)
        return
    if not prices:
        log.warning("catalogue: empty price feeds, using snapshot")
        return
    aliases: dict[str, str] = {}
    hmap = getattr(provider, "_handler_map", None) or {}
    for slug, code in hmap.items():
        aliases[str(code).lower()] = str(slug)
    try:
        stats = catalog.apply_live_prices(prices, aliases=aliases)
        log.info(
            "catalogue: live prices updated=%s added=%s skipped=%s (markup unchanged)",
            stats.get("updated"), stats.get("added"), stats.get("skipped"),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("catalogue live price merge failed: %s", exc)


def _open_ledger(settings: Settings):
    """Retry only database initialization, never an order or a wallet write."""
    if not settings.database_url:
        return make_ledger(settings)
    from .pgstore import _import_psycopg

    psycopg = _import_psycopg()
    for delay in (2, 5, 10, 20, 40, None):
        try:
            return make_ledger(settings)
        except psycopg.OperationalError as exc:
            # A driver error can include the DSN, project ref and IPs.
            reason = str(exc).lower()
            hint = "Check the database host and availability."
            if "tenant/user" in reason or "tenant or user" in reason:
                hint = ("Supabase pooler cannot find the project. Check project "
                        "status and the session pooler host and user in DATABASE_URL.")
            if "password authentication failed" in reason:
                hint = "Check the database credentials in DATABASE_URL."
                delay = None
            if delay is None:
                raise RuntimeError("Database unavailable. " + hint) from None
            log.warning("Database unavailable. %s Retrying in %ds.", hint, delay)
            time.sleep(delay)


def _build(settings: Settings):
    """Wire up catalogue, provider, ledger, pricer and engine."""
    from .catalog import load_catalog
    from .provider.uotp import UotpProvider

    catalog = load_catalog(Path(settings.prices_path) if settings.prices_path else None)
    provider = UotpProvider(settings.uotp)
    _enrich_catalog(catalog, provider)
    log.info("catalogue: %d entries including bundled data", len(catalog))
    ledger = _open_ledger(settings)
    if not settings.database_url:
        # With Postgres the durability story is the database's, not the disk's.
        _warn_if_ephemeral(settings.ledger_path)
    from .pricing import Strategy
    pricer = Pricer(
        catalog, fees=settings.fees,
        target_margin=Rate(str(settings.pricing_target_margin)),
        strategy=Strategy(settings.pricing_strategy),
        markup=Rate(str(settings.pricing_markup_rate)),
    )
    engine = BotEngine(
        catalog, provider, ledger, pricer, fees=settings.fees, config=settings.engine
    )
    return catalog, provider, ledger, pricer, engine


def _make_poller(settings: Settings, router_factory, *, owner_alert=None,
                 payment_notifier=None, updates_poster=None):
    """Return a callable that runs the Telegram poller, or None."""
    if not settings.has_telegram:
        log.warning(
            "TELEGRAM_BOT_TOKEN is not set: serving HTTP only, no bot. "
            "Set it to accept orders."
        )
        return None
    from .bot.telegram import HAS_TELEGRAM, run_bot

    if not HAS_TELEGRAM:
        log.error(
            "python-telegram-bot is not installed, so no bot will run. "
            "Install with: pip install '.[telegram]'"
        )
        return None
    return lambda: run_bot(settings, router_factory, owner_alert=owner_alert,
                           payment_notifier=payment_notifier,
                           updates_poster=updates_poster)


def _credit_fg_wallet(store, uid: str, order_id: str, amount_dec, *, notifier=None,
                      updates=None) -> bool:
    """Credit ``amount_dec`` rupees to ``uid`` once per order.

    Claims ``fg_credited:<order>`` *before* the wallet adjust so webhook,
    sweep, and Check status cannot all pay the same UPI. Returns True when
    this call credited *or* the order was already claimed (idempotent).
    """
    from decimal import Decimal
    from .money import Money
    from .wallets import claim_kv

    try:
        money = Money(int(amount_dec * Decimal(100)))
        if not claim_kv(store, f"fg_credited:{order_id}"):
            log.info("FamGateway order %s already credited; skip", order_id)
            return True
        get_ = getattr(store, "kv_get", None)
        scope = ""
        if callable(get_):
            try:
                scope = (get_(f"fg_scope:{order_id}") or "").strip()
            except Exception:  # noqa: BLE001
                scope = ""
        wallet_uid = f"{scope}:{uid}" if scope else f"{uid}"
        try:
            store.adjust(wallet_uid, money, kind="deposit", note="FamPay")
        except TypeError:
            store.adjust(wallet_uid, money)
        touch = getattr(store, "touch_user", None)
        if callable(touch):
            try:
                try:
                    touch(uid, scope=scope)
                except TypeError:
                    touch(uid)
            except Exception:  # noqa: BLE001 - directory is not the money path
                pass
    except Exception as exc:  # noqa: BLE001
        log.error("FamGateway credit failed for %s: %s", order_id, exc)
        return False
    log.info("FamGateway credited %s to user %s (order %s)", money, uid, order_id)
    # Edit the QR message the customer was looking at so they SEE the credit
    # instantly, without tapping anything.
    _notify_paid(store, order_id, money, notifier)
    if updates is not None:
        try:
            from .bot.alerts import deposit_update
            updates.post(deposit_update(
                money, method="FamPay Automatic",
                bot=getattr(updates, "bot_username", "") or ""))
        except Exception:  # noqa: BLE001
            log.debug("updates channel deposit post failed", exc_info=True)
    return True


def _notify_paid(store, order_id: str, money, notifier) -> None:
    """Turn the customer's QR message into a 'Payment received' note.

    Fired right after a credit (webhook OR sweep) so the exact message the
    customer just paid on is edited in place. Best-effort: no notifier, no
    stored message location, or a failure means we simply don't edit -- the
    credit is already done and 'Check status' still works.
    """
    from .bot.alerts import pay_message
    pay_message(store, notifier, order_id, money)


def _live_fg_key(store, env_key: str) -> str:
    """The live FamGateway API key: kv override wins over the env default."""
    get_ = getattr(store, "kv_get", None)
    if callable(get_):
        try:
            return (get_("famgateway_api_key") or "").strip() or env_key
        except Exception:  # noqa: BLE001
            return env_key
    return env_key


def _famgateway_sweep(store, key: str, base_url: str, *, notifier: object = None,
                      updates: object = None) -> None:
    """Verify every open (uncredited) order once and credit any that is paid.

    Safety net for the case where a payment webhook is dropped, missed, or the
    customer pays without the push ever arriving. Each pass scans the
    ``fg_order:<id>`` mappings and checks the gateway; paid orders are credited
    through ``_credit_fg_wallet`` (idempotent, same marker the webhook uses).
    Orders that fail to verify are left for the next pass, so a transient
    gateway hiccup never loses a payment.
    """
    from .gateway import FamGateway

    scan = getattr(store, "kv_scan", None)
    if not callable(scan):
        return
    get_ = getattr(store, "kv_get", None)
    if not callable(get_):
        return
    try:
        gateway = FamGateway(key, base_url=base_url)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not build FamGateway client for sweep: %s", exc)
        return
    set_ = getattr(store, "kv_set", None)
    for order_key, uid in scan("fg_order:").items():
        if not uid:
            continue
        order_id = order_key.split("fg_order:", 1)[-1]
        if get_(f"fg_credited:{order_id}") or get_(f"fg_dead:{order_id}"):
            continue
        amt_s = get_(f"fg_amt:{order_id}")
        if not amt_s:
            continue
        try:
            status = gateway.verify(order_id)
        except Exception as exc:  # noqa: BLE001 - leave for next pass
            log.warning("sweep verify failed for %s: %s", order_id, exc)
            continue
        if status.is_paid:
            try:
                from decimal import Decimal
                amt = Decimal(amt_s)
            except Exception:  # noqa: BLE001
                continue
            _credit_fg_wallet(store, uid, order_id, amt, notifier=notifier,
                              updates=updates)
            continue
        state = str(getattr(status, "state", "") or "").lower()
        if state in {"expired", "not_found"}:
            # Terminal: keep polling these would 408 the gateway every minute
            # and can delay a real pending payment behind a pile of dead QRs.
            if callable(set_):
                try:
                    set_(f"fg_dead:{order_id}", state)
                except Exception:  # noqa: BLE001
                    pass
            log.info("FamGateway order %s is %s; stopping sweep", order_id, state)


def _start_fg_sweeper(settings: Settings, wallets, stop: threading.Event,
                      *, interval: float = 60.0,
                      notifier: object = None,
                      updates: object = None) -> Optional[threading.Thread]:
    """Start the background FamGateway sweep thread, or return None.

    Returns None when there is no live API key (nothing to poll) or the
    interval is <= 0. The thread loops: read the live key each pass (so a key
    set live via the admin panel is honoured), sweep open orders, sleep.
    """
    base_url = getattr(settings, "famgateway_base_url",
                       "https://famgateway.in")

    def run() -> None:
        while not stop.is_set():
            key = _live_fg_key(wallets, getattr(settings, "famgateway_api_key", ""))
            if key:
                try:
                    _famgateway_sweep(wallets, key, base_url, notifier=notifier,
                                      updates=updates)
                except Exception as exc:  # noqa: BLE001 - never kill the thread
                    log.warning("FamGateway sweep failed: %s", exc)
            if interval <= 0:
                return
            stop.wait(interval)

    thread = threading.Thread(target=run, name="fg-sweep", daemon=True)
    thread.start()
    log.info("FamGateway sweep started (every %ss)", interval)
    return thread


def _famgateway_webhook(settings: Settings, wallets, *, notifier: object = None,
                        updates: object = None):
    """Build the FamGateway webhook handler.

    Always registered, so ``POST /webhooks/famgateway`` exists even when the
    owner configures the key live (admin panel -> 💳 FamGateway) rather than
    in the env. The live key is read from the wallet kv table on every request
    (falling back to the env default), so a runtime-configured key is honoured
    without a redeploy.

    Credits a paid order idempotently, keyed on the order id. Uses the same
    kv table the bot writes order->user+amount mappings into, so a webhook
    that arrives after a redeploy still credits the right wallet. ``adjust``
    is atomic; the ``fg_credited:<order>`` marker is the single-flight lock
    against duplicate webhooks / retries.
    """
    env_key = getattr(settings, "famgateway_api_key", "")
    base_url = getattr(settings, "famgateway_base_url",
                       "https://famgateway.in")
    store = wallets  # the wallet store has kv_get/kv_set + adjust

    get_ = getattr(store, "kv_get", None)
    kv_ok = callable(get_)

    def handle(raw_body: bytes, signature: str, _content_type: str = ""):
        # Resolve the live API key: kv override wins over the env default,
        # matching exactly what the Add Money flow screens show the customer.
        key = ""
        if kv_ok:
            try:
                key = (get_("famgateway_api_key") or "").strip()
            except Exception:  # noqa: BLE001 - fall back to env
                key = ""
        if not key:
            key = env_key
        if not key:
            log.warning("FamGateway webhook but no API key configured")
            return 400, {"status": "not_configured"}

        from .gateway import verify_webhook_signature
        if not verify_webhook_signature(raw_body, signature, key):
            log.warning("FamGateway webhook rejected: bad signature")
            return 401, {"status": "invalid_signature"}
        try:
            import json as _json
            payload = _json.loads(raw_body.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return 400, {"status": "bad_json"}
        order_id = str(payload.get("order_id", "") or "")
        event = payload.get("event", "")
        if event != "payment.success" or not order_id:
            # Acknowledge-but-ignore (refund/expire etc.) so the gateway stops
            # retrying; never credit on a non-success event.
            return 200, {"status": "acknowledged"}
        set_ = getattr(store, "kv_set", None)
        if not kv_ok or not callable(set_):
            log.error("wallet store has no kv interface; cannot credit webhook")
            return 200, {"status": "no_store"}
        if get_(f"fg_credited:{order_id}"):
            return 200, {"status": "already_credited"}
        uid = get_(f"fg_order:{order_id}")
        amt_s = get_(f"fg_amt:{order_id}")
        if not uid or not amt_s:
            log.error(
                "FamGateway webhook for %s but no order mapping; amount %s "
                "needs manual credit", order_id, payload.get("amount"))
            return 200, {"status": "no_mapping"}
        try:
            from decimal import Decimal
            amt_dec = Decimal(amt_s)
        except Exception:  # noqa: BLE001
            return 200, {"status": "bad_amount"}
        if not _credit_fg_wallet(store, uid, order_id, amt_dec, notifier=notifier,
                                 updates=updates):
            return 200, {"status": "credit_error"}
        return 200, {"status": "credited"}

    return handle


def _serve(settings: Settings) -> int:
    from .web import HealthServer

    catalog, provider, ledger, pricer, engine = _build(settings)
    try:
        balance = provider.probe()
    except Exception as exc:  # noqa: BLE001 - report and continue serving
        log.error("provider probe failed: %s", exc)
        log.error(
            "Continuing to serve so /readyz can report the failure. Fix the "
            "key or endpoint, then redeploy."
        )
        balance = None
    else:
        log.info("connected to %s; wallet %s", provider.name, balance.credit)

    from .bot.commands import CommandRouter
    from .createbot import platform_username_from_token
    from .store import make_wallets

    wallets = make_wallets(settings)
    from .bot.alerts import ChannelPoster, PaymentNotifier, start_fake_feed
    updates_poster = ChannelPoster(
        wallets, bot_token=getattr(settings, "telegram_token", "") or "",
    )
    smm_box: list = []
    subbots = _make_whitelabel(settings, catalog, ledger, pricer, wallets,
                              updates_poster=updates_poster, smm_box=smm_box)
    platform_username = platform_username_from_token(settings.telegram_token)
    if platform_username:
        log.info("platform bot @%s", platform_username)
    updates_poster.bot_username = platform_username

    # Bridge that edits a customer's QR message to a success note when a payment
    # is confirmed. Must exist BEFORE the router so every credit path (webhook,
    # sweep AND the customer's own Check status tap) can reach it.
    payment_notifier = PaymentNotifier()

    # One persistent router for the platform bot (sub-bots each get their own
    # inside _make_whitelabel). Holding it lets the health server read Phase-1
    # subsystem stats (rate limiter + cancel tracker) on /metrics.
    from .ratelimit import RateLimitConfig

    main_router = CommandRouter(
        engine, catalog, pricer, ledger,
        owner_id=settings.owner_id, allowed_users=settings.allowed_users,
        wallets=wallets,
        subbots=subbots.registry if subbots else None,
        subbot_manager=subbots.manager if subbots else None,
        platform_fee=_platform_fee(settings),
        rate_limit=RateLimitConfig(
            max_buys=settings.rate_limit_max_buys,
            window_seconds=settings.rate_limit_window,
        ),
        payment_notifier=payment_notifier,
        platform_bot_token=settings.telegram_token,
        platform_bot_username=platform_username,
    )
    main_router.updates_poster = updates_poster

    def router_factory() -> CommandRouter:
        return main_router

    # Phase-1 provider wallet monitor (P2): alert the owner BEFORE the wallet
    # runs dry, so an order never dies to NO_BALANCE mid-bulk.
    from .bot.alerts import OwnerAlert
    from .wallet_monitor import WalletMonitor

    owner_alert = OwnerAlert(settings.owner_id)

    smm_shop, smm_stop = _try_smm_shop(
        settings, wallets, owner_alert=owner_alert.send,
        registry=subbots.registry if subbots else None,
        updates_poster=updates_poster,
    )
    smm_stop_holder: list = [smm_stop]
    if smm_shop is not None:
        main_router.smm_shop = smm_shop
        smm_box.append(smm_shop)

    def smm_boot(key: str) -> None:
        """Wire / re-key the shop from the owner panel. Never logs the key."""
        key = (key or "").strip()
        if not key:
            return
        existing = getattr(main_router, "smm_shop", None)
        if existing is not None:
            prov = getattr(existing, "provider", None)
            if prov is not None and hasattr(prov, "api_key"):
                prov.api_key = key
            return
        from dataclasses import replace as _replace
        shop, stop = _try_smm_shop(
            _replace(settings, smm_api_key=key), wallets,
            owner_alert=owner_alert.send,
            registry=subbots.registry if subbots else None,
            updates_poster=updates_poster,
        )
        if shop is None:
            return
        main_router.smm_shop = shop
        smm_box.append(shop)
        if stop is not None:
            smm_stop_holder[0] = stop

    main_router.smm_boot = smm_boot
    wallet_monitor = WalletMonitor(
        provider, notify_owner=owner_alert.send,
        check_interval=float(settings.wallet_monitor_seconds),
    )
    wallet_monitor.start()

    poller = _make_poller(settings, router_factory, owner_alert=owner_alert,
                          payment_notifier=payment_notifier,
                          updates_poster=updates_poster)
    if subbots is not None:
        # MUST land on the router (not WhiteLabel.on_created). /createbot
        # calls CommandRouter.on_bot_created; the previous assignment never
        # ran, so new clones were saved but never polled until a redeploy.
        def _on_created(bot) -> None:
            if bot.id in subbots.manager.running():
                return
            if not subbots.manager.start(bot.id):
                err = subbots.manager.errors().get(bot.id, "poller did not start")
                log.error("could not start sub-bot %s: %s", bot.id, err)
                raise RuntimeError(err)
            log.info("sub-bot %s poller started", bot.id)

        main_router.on_bot_created = _on_created
        # Never delete registered clones during startup or database recovery.
        started = subbots.manager.start_all()
        log.info("white-label: %d sub-bot(s) registered, started %d",
                 subbots.registry.count(), len(started))
        # `started` means "a thread was launched", not "it is working". Pollers
        # fail asynchronously, so give them a moment before reporting.
        time.sleep(1.0)
        live = subbots.manager.running()
        if subbots.manager.errors():
            log.error(
                "sub-bot pollers are not running: %s", subbots.manager.errors()
            )
        log.info("white-label: %d of %d sub-bot poller(s) alive", len(live), len(started))

    from .bot.telegram import telegram_loop_age

    server = HealthServer(
        engine, ledger,
        poller=poller,
        subbots=subbots.manager if subbots else None,
        wallet_monitor=wallet_monitor,
        subsystem_stats=main_router.phase1_snapshot,
        metrics_token=settings.metrics_token,
        famgateway_webhook=_famgateway_webhook(settings, wallets,
                                               notifier=payment_notifier,
                                               updates=updates_poster),
        telegram_loop_age=telegram_loop_age,
    )
    # Background FamGateway sweeper: verify open orders and credit any that are
    # paid, so a dropped/missed webhook never loses a payment. Daemon thread;
    # dies with the process. Skipped entirely when no API key is available.
    sweep_stop = threading.Event()
    sweep_thread = _start_fg_sweeper(
        settings, wallets, sweep_stop,
        interval=max(0.0, settings.fg_sweep_seconds),
        notifier=payment_notifier,
        updates=updates_poster,
    )
    fake_stop = threading.Event()
    start_fake_feed(
        updates_poster, fake_stop,
        catalog=catalog, pricer=pricer, smm_box=smm_box,
    )
    try:
        server.serve_forever()
    finally:
        fake_stop.set()
        sweep_stop.set()
        if smm_stop_holder[0] is not None:
            smm_stop_holder[0].set()
        wallet_monitor.stop()
    if subbots is not None:
        subbots.manager.stop_all()
        subbots.registry.close()
    return 0


def _try_smm_shop(settings: Settings, wallets, *, owner_alert=None,
                  registry=None, updates_poster=None):
    """Build the social-boost shop if SMM_API_KEY is set. Never fails boot."""
    from decimal import Decimal

    from .money import Money

    key = (getattr(settings, "smm_api_key", "") or "").strip()
    if not key:
        return None, None
    try:
        from .smm.catalog import SmmCatalog
        from .smm.panel import PanelV2Client
        from .smm.shop import SmmShop
        from .bot.alerts import _telegram_http
    except Exception:
        log.exception("smm imports failed; shop disabled")
        return None, None

    url = getattr(settings, "smm_api_url", "") or "https://caspersmm.com/api/v2"
    try:
        client = PanelV2Client(key, url)
    except Exception as exc:  # noqa: BLE001
        log.warning("smm panel client not started: %s", exc)
        return None, None

    last_usd = None
    try:
        last_usd, currency = client.get_balance()
        log.info("smm panel wallet %s %s", last_usd, currency)
    except Exception as exc:  # noqa: BLE001 - do not fail boot
        log.warning("smm balance probe failed (shop still on): %s", exc)

    catalog = SmmCatalog(
        client,
        usd_inr=Decimal(str(getattr(settings, "smm_usd_inr", "95") or "95")),
        markup=Decimal(str(
            getattr(settings, "smm_markup_rate", None)
            or getattr(settings, "pricing_markup_rate", "0.45")
            or "0.45"
        )),
        min_charge=Money(int(getattr(settings, "smm_min_charge_paise", 100) or 100)),
        cache_seconds=float(getattr(settings, "smm_cache_seconds", 1800) or 1800),
    )
    try:
        catalog.refresh()
    except Exception as exc:  # noqa: BLE001
        log.warning("smm catalogue refresh failed (will retry on tap): %s", exc)

    def notify(scope: str, user_id: str, text: str) -> None:
        token = getattr(settings, "telegram_token", "") or ""
        if scope and registry is not None:
            try:
                bot = registry.find(scope)
                if bot is not None and getattr(bot, "bot_token", ""):
                    token = bot.bot_token
            except Exception:  # noqa: BLE001
                pass
        if not token or not user_id:
            log.info("smm notify (no token) to %s: %s", user_id, text.splitlines()[0])
            return
        ok, err = _telegram_http(
            None, "sendMessage",
            {"chat_id": int(user_id), "text": text},
            token=token,
        )
        if not ok:
            log.warning("smm notify failed for %s: %s", user_id, err)

    def announce(service, amount, *, delivered=False, order_id=""):
        if updates_poster is None:
            return
        try:
            from .bot.alerts import boost_update
            updates_poster.post(boost_update(
                service, amount,
                bot=getattr(updates_poster, "bot_username", "") or "",
                delivered=delivered,
                order_id=str(order_id or ""),
            ))
        except Exception:  # noqa: BLE001 - never roll back money for a channel post
            log.debug("smm updates channel post failed", exc_info=True)

    shop = SmmShop(
        client, catalog, wallets,
        notify=notify,
        alert=owner_alert,
        announce=announce,
        margin_fee_rate=Decimal(str(getattr(settings, "platform_fee_rate", "0.05") or "0.05")),
    )
    shop.last_usd = last_usd
    stop = threading.Event()
    interval = float(getattr(settings, "smm_poll_seconds", 45) or 45)
    try:
        shop.start_poller(stop, interval=interval)
    except Exception:
        log.exception("smm poller failed to start")
    return shop, stop


def _platform_fee(settings: Settings):
    """The disclosed fee owners will be shown, from PLATFORM_FEE_RATE."""
    from .whitelabel import PlatformFee

    return PlatformFee(rate=settings.platform_fee_rate)


@dataclass
class WhiteLabel:
    """The white-label pieces ``serve`` needs, grouped for teardown."""

    registry: "SubBotRegistry"
    manager: "MultiBotManager"
    on_created: Optional[Callable[[object], None]] = None


def _clone_username(token: str) -> str:
    """Public @username for a clone token (getMe). Empty on failure."""
    if not token:
        return ""
    try:
        from .createbot import platform_username_from_token
        return (platform_username_from_token(token) or "").lstrip("@")
    except Exception:  # noqa: BLE001 - invite card can retry later
        return ""


def _remember_clone_username(registry, bot) -> str:
    """Return this clone's @username, persisting getMe when the row is empty."""
    handle = (getattr(bot, "bot_username", "") or "").strip().lstrip("@")
    if handle in {"", "?"}:
        handle = _clone_username(getattr(bot, "bot_token", "") or "")
        if handle:
            try:
                registry.set_username(bot.id, handle)
                bot.bot_username = handle
            except Exception:  # noqa: BLE001 - list can still use the live value
                log.debug("could not persist clone username for %s", bot.id, exc_info=True)
    return handle


def _make_whitelabel(settings: Settings, catalog, ledger, pricer, wallets,
                     updates_poster=None, smm_box=None) -> Optional[WhiteLabel]:
    """Build the sub-bot registry and manager, or None when disabled."""
    if not settings.whitelabel_enabled:
        return None
    from .bot.commands import CommandRouter
    from .wallets import ScopedWallets
    from .whitelabel import MultiBotManager

    registry = make_registry(settings)
    if not settings.database_url:
        _warn_if_ephemeral(settings.subbots_path, var="SUBBOTS_PATH")

    def router_factory(bot):
        """One router per sub-bot.

        New clones always sell our numbers at (our price × (1 + extra %)).
        Customers pay our FamGateway. The engine posts the clone owner's
        share as the platform-fee line so our P&L is net of what we owe them;
        the same share is credited to their withdrawable earnings.
        Legacy OWN_API bots (if any) still bill their own key.
        """
        from decimal import Decimal as _Dec
        from .pricing import ResellerPricer
        from .reseller import reseller_split

        extra = _Dec(getattr(bot, "reseller_rate", 0) or 0)
        clone_pricer = ResellerPricer(pricer, extra) if extra > 0 else pricer
        fee_rate = bot.fee.rate

        def fee_fn(gross):
            if bot.mode.value == "own_api":
                return bot.fee.on(gross)
            return reseller_split(gross, extra, fee_rate).owner_share

        use_fee = fee_fn if (bot.mode.value == "own_api" or extra > 0) else None
        sub_engine = BotEngine(
            catalog, _provider_for(bot, settings), ledger, clone_pricer,
            fees=settings.fees, config=settings.engine,
            platform_fee_fn=use_fee, fee_disclosure=bot.disclosure,
        )
        mgr = mgr_box[0] if mgr_box else None

        def _on_created(new_bot) -> None:
            if mgr is None:
                return
            if new_bot.id in mgr.running():
                return
            if not mgr.start(new_bot.id):
                err = mgr.errors().get(new_bot.id, "poller did not start")
                log.error("could not start sub-bot %s: %s", new_bot.id, err)
                raise RuntimeError(err)
            log.info("sub-bot %s poller started", new_bot.id)

        router = CommandRouter(
            sub_engine, catalog, clone_pricer, ledger,
            owner_id=bot.owner_id, allowed_users=(),
            wallets=ScopedWallets(wallets, bot.id),
            is_clone=True,
            reseller_rate=extra,
            clone_bot_id=bot.id,
            platform_wallets=wallets,
            platform_owner_id=settings.owner_id,
            margin_fee_rate=fee_rate,
            clone_bot_token=bot.bot_token,
            platform_bot_token=settings.telegram_token,
            subbots=registry,
            subbot_manager=mgr,
            platform_fee=_platform_fee(settings),
            platform_bot_username=platform_username,
            clone_bot_username=_remember_clone_username(registry, bot),
        )
        router.on_bot_created = _on_created
        router.updates_poster = updates_poster
        if smm_box:
            router.smm_shop = smm_box[0]
        return router

    from .createbot import platform_username_from_token
    platform_username = platform_username_from_token(settings.telegram_token)
    mgr_box: list = []
    manager = MultiBotManager(
        registry, router_factory,
        poller_factory=lambda b, r: (
            lambda: _run_subbot(b, r, settings, manager=mgr_box[0] if mgr_box else None)
        ),
    )
    mgr_box.append(manager)
    wl = WhiteLabel(registry=registry, manager=manager)
    return wl


def _provider_for(bot, settings: Settings):
    """Provider for a sub-bot: its own key in OWN_API mode, the platform's otherwise.

    Only the credential changes. The endpoint, vocabulary and unit divisor are
    inherited, because an OWN_API owner registers on the same provider -- they
    supply a key, not a different API. ``bot.provider_url`` deliberately holds
    the *signup page* shown to the owner, so it is never used as a base URL;
    doing so would point every purchase at a web form.
    """
    import dataclasses

    from .provider.uotp import UotpProvider

    if bot.mode.value == "own_api" and bot.provider_key:
        return UotpProvider(dataclasses.replace(settings.uotp, api_key=bot.provider_key))
    return UotpProvider(settings.uotp)


def _run_subbot(bot, router, settings: Settings, manager=None) -> None:
    """Long-poll one sub-bot. Raises if the transport is unavailable."""
    from .bot.telegram import (
        HAS_TELEGRAM, TelegramFrontend, _post_init, _start_polling,
    )

    if not HAS_TELEGRAM:
        raise RuntimeError("python-telegram-bot is not installed")
    from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

    log.info("sub-bot %s starting poller", getattr(bot, "id", "?"))
    # Sub-bots get the same button UI. When the main owner turns Clone-bot ON,
    # "Run your own bot" also appears here (clones cannot toggle it).
    frontend = TelegramFrontend(
        router,
        bot_token=getattr(bot, "bot_token", "") or "",
        famgateway_api_key=getattr(settings, "famgateway_api_key", "") or "",
        famgateway_base_url=getattr(settings, "famgateway_base_url",
                                    "https://famgateway.in"),
        public_url=getattr(settings, "public_url", "") or "",
    )
    # Same builder as the main bot: concurrent_updates so one slow tap cannot
    # freeze the clone, post_init so the loop beat keeps the process alive.
    app = (
        Application.builder()
        .token(bot.bot_token)
        .post_init(_post_init)
        .concurrent_updates(True)
        .build()
    )
    app.add_handler(CallbackQueryHandler(frontend.on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, frontend.on_message))
    app.add_handler(MessageHandler(filters.COMMAND, frontend.on_message))
    app.add_handler(MessageHandler(filters.PHOTO, frontend.on_photo))  # payments/QR
    if manager is not None:
        bind = getattr(manager, "bind_app", None)
        if callable(bind):
            bind(bot.id, app)
    try:
        # stop_signals=() + fresh loop live inside _start_polling, same as main.
        _start_polling(app)
    finally:
        if manager is not None:
            unbind = getattr(manager, "unbind_app", None)
            if callable(unbind):
                unbind(bot.id)


def _check(settings: Settings) -> int:
    """Verify everything the bot needs, then exit. Good for CI and smoke tests."""
    catalog, provider, ledger, pricer, engine = _build(settings)
    problems: list[str] = []
    try:
        balance = provider.probe()
        print(f"provider   ok   wallet {balance.credit}")
        # Layer the diagnosis: auth passing does not mean orders can run.
        # getPrices is read-only and exercises the provider's database, so
        # it separates "your parameters are wrong" from "their backend is
        # down" -- exactly the distinction that decides whether to fund the
        # wallet or wait for the provider.
        get_prices = getattr(provider, "get_catalog_prices", None)
        if callable(get_prices):
            try:
                prices = get_prices()
                if prices:
                    print(f"prices     ok   {len(prices)} live entries")
                else:
                    print("prices     warn provider accepted the query but "
                          "returned no price book; catalog CSV stays in force")
            except ServiceUnavailable as exc:
                problems.append(f"provider backend down: {exc}")
                print(f"prices     DOWN auth+params passed, provider's own "
                      f"backend refused: {exc}")
            except ProviderError as exc:
                problems.append(f"prices: {exc}")
                print(f"prices     FAIL {exc}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"provider: {exc}")
        print(f"provider   FAIL {exc}")
    try:
        ledger.verify()
        print(f"ledger     ok   {backend_name(settings)}")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"ledger: {exc}")
        print(f"ledger     FAIL {exc}")
    print(f"catalog    ok   {len(catalog)} services, floor "
          f"{catalog.cheapest_price()}, best pack "
          f"{catalog.best_pack().label if catalog.best_pack() else 'none'}")
    book = pricer.price_book()
    unviable = pricer.loss_makers(book)
    print(f"pricing    ok   {len(book) - len(unviable)}/{len(book)} viable")
    if unviable:
        print(f"           warn unviable: {', '.join(a.service.slug for a in unviable)}")
    print(f"telegram   {'ok' if settings.has_telegram else 'not configured'}")
    if problems:
        print("\nNOT READY")
        return 1
    print("\nREADY")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = argv[0] if argv else "serve"

    try:
        settings = from_environment()
    except ConfigError as exc:
        # Fail fast and loudly: a silent half-started bot loses money.
        print(f"configuration error: {exc}", file=sys.stderr)
        print("Set the required variables -- see .env.example.", file=sys.stderr)
        return 2

    if mode == "serve":
        return _serve(settings)
    if mode == "check":
        return _check(settings)
    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
