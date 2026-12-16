"""Button-first guided interface.

Commands are for developers; customers get buttons. A purchase is three
taps -- [🛒 Buy] → [the service, price printed on it] → [✅ Buy now] -- and
the OTP is edited into the same message when it lands.

Everything here is transport-free: the module speaks in :class:`Reply`
objects (same contract as the /createbot flow), so the whole guided
experience is unit-testable without Telegram and ``telegram.py`` stays a
thin shell.

Money never moves here: the final ["✅ Buy now"] tap calls
``router.handle(user, "/buy <slug>")`` -- one line through the exact path
/commands already use, so wallet debit, fulfilment, refund and ledger
postings exist in precisely one place.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import replace
from decimal import Decimal
from typing import Callable, Optional

from ..catalog import Catalog
from ..money import Money
from ..pricing import Pricer
from ..tz import format_ts
from .commands import CommandRouter, Reply

log = logging.getLogger("uotpbot.ui")

__all__ = ["MenuUI", "WELCOME"]

WELCOME = """👋 Welcome to YC OTP numbers.

Get a real phone number, receive your OTP in Telegram, pay only on success.
Prices include everything — no hidden fees, and a failed order refunds itself
automatically within seconds.

Tap 🛒 Buy a number below, or just type the service name (e.g. `zomato`)."""

_HELP = """ℹ️ How it works

1. Top up: message the bot owner.
2. 🛒 Buy a number → pick a service → ✅ Buy now.
3. The number + OTP appear right here. Average wait ~1 minute.
4. No OTP in ~5 minutes? Automatic full refund, no questions.

Tips
• A number is yours for 20 minutes and can receive the service's OTPs
  more than once inside that window.
• /wallet, /price <service> and /buy <service> still work if you prefer
  typing — commands remain fully supported.
• Prices refresh with the provider's catalogue; the price printed on the
  Buy button is always the one you are charged."""


#: Slug → emoji. Cosmetics only; unknown slugs get the default dot.
_EMOJI: dict[str, str] = {
    "telegram": "✈️", "whatsapp": "🟢", "discord": "🎮", "line": "🟩",
    "wechat": "🐉", "snapchat": "👻", "viber": "☎️", "signal": "📶",
    "instagram": "📸", "facebook": "👥", "twitter": "🐦", "tiktok": "🎵",
    "youtube": "▶️", "vk": "🌊", "reddit": "🤖",
    "google": "🔍", "microsoft": "🪟", "apple": "🍎", "yahoo": "🟣",
    "steam": "🎯", "epicgames": "🕹️",
    "uber": "🚗", "ola": "🚕", "bolt": "⚡", "grab": "🛺", "lyft": "🚙",
    "deliveroo": "🍟", "doordash": "🍔", "swiggy": "🍜", "zomato": "🍅",
    "booking": "🛎️", "airbnb": "🏠", "expedia": "🧳", "agoda": "🌏",
    "netflix": "🎬", "spotify": "🎧", "hotstar": "📺", "prime": "📦",
    "amazon": "🛒", "flipkart": "🛍️", "ebay": "🔨", "aliexpress": "🧧",
    "binance": "🪙", "coinbase": "🔵", "kraken": "🐙", "wazirx": "📈",
    "paypal": "💳", "paytm": "💸", "phonepe": "💰", "gpay": "💵",
    "tinder": "❤️", "bumble": "💛", "hinge": "💜", "okcupid": "💘",
    "linkedin": "💼",
}
_CATEGORY_EMOJI: dict[str, str] = {
    "messaging": "💬", "social": "🌐", "dating": "❤️", "transport": "🚗",
    "gaming": "🎮", "food": "🍔", "travel": "✈️", "entertainment": "🎬",
    "tech": "💻", "shopping": "🛍️", "crypto": "🪙", "finance": "🏦",
    "professional": "💼", "other": "📦", "betting": "🎰", "payments": "💸",
    "trading": "📈", "edtech": "📚", "govt": "🏛️", "jobs": "💼",
    "health": "💊", "streaming": "📺",
}

# A number is live this long; mirrored from catalog constants so the UI
# copy cannot silently drift from engine reality.
_VALIDITY = "20 minutes"
#: The platform validity window in seconds. The UI clamps the "minutes left"
#: figure to this at DISPLAY time so a stale or provider-skewed
#: ``activenumbers`` row (e.g. one that recorded ``valid_until`` ~100 min out)
#: can never claim the customer owns the number longer than they really do.
_VALIDITY_SECONDS = 20 * 60

#: The label -> callback pair(s) for the persistent bottom menu
#: (ReplyKeyboardMarkup). Customers tap these without typing; Telegram delivers
#: the button text as a normal message, so ``text()`` routes it here.
_REPLY_MENU: tuple[tuple[tuple[str, str], ...], ...] = (
    (("🛒 Buy Number", "l"), ("🧾 My Numbers", "o")),
    (("💰 Wallet", "w"), ("❓ Help", "h")),
    (("⭐ Favourites", "fav"), ("🆘 Support", "support")),
    # Admin is NEVER on the persistent keyboard. Telegram caches this keyboard
    # on the client, so a customer who once received an Admin key kept seeing
    # it. The owner opens the panel from the inline "📊 Owner" button on the
    # main menu (or /admin). A typed "admin panel" still routes, owner-gated.
)
#: Shown on the bottom keyboard only while Social boost is ON (shop + toggle).
_SOCIAL_BOOST_LABEL = "📣 Social boost"
#: Shown on the bottom keyboard while referral is ON.
_INVITE_LABEL = "👥 Invite & earn"
#: Shown on the bottom keyboard while clone-bot is ON.
_CLONE_LABEL = "🤖 Create my own clone"
#: Cached Telegram keyboards may still send the old clone label.
_CLONE_LABEL_LEGACY = "🤖 Run your own bot"

def reply_keyboard_rows(*, include_smm: bool = False,
                        include_referral: bool = False,
                        include_createbot: bool = False
                        ) -> tuple[tuple[tuple[str, str], ...], ...]:
    """Persistent keyboard rows. Extra keys appear only while their feature is ON."""
    if include_smm:
        rows: list[tuple[tuple[str, str], ...]] = [
            (("🛒 Buy Number", "l"), (_SOCIAL_BOOST_LABEL, "sm")),
            (("🧾 My Numbers", "o"), ("💰 Wallet", "w")),
            (("⭐ Favourites", "fav"), ("❓ Help", "h")),
            (("🆘 Support", "support"),),
        ]
    else:
        rows = [tuple(row) for row in _REPLY_MENU]
    extras: list[tuple[str, str]] = []
    if include_referral:
        extras.append((_INVITE_LABEL, "rf"))
    if include_createbot:
        extras.append((_CLONE_LABEL, "cb"))
    if extras:
        if len(extras) == 1:
            rows.append((extras[0],))
        else:
            rows.append((extras[0], extras[1]))
    return tuple(rows)

REPLY_MENU_LABELS: dict[str, str] = {
    label: cb for row in _REPLY_MENU for label, cb in row
}
REPLY_MENU_LABELS[_SOCIAL_BOOST_LABEL] = "sm"
REPLY_MENU_LABELS[_INVITE_LABEL] = "rf"
REPLY_MENU_LABELS[_CLONE_LABEL] = "cb"
REPLY_MENU_LABELS[_CLONE_LABEL_LEGACY] = "cb"
#: Case-insensitive lookup (a Telegram reply-keyboard press arrives lowercased).
REPLY_MENU_LABELS_LOW: dict[str, str] = {
    label.lower(): cb for label, cb in REPLY_MENU_LABELS.items()
}


def _emoji(slug: str) -> str:
    return _EMOJI.get(slug, "🔹")


def _int(text: str, default: int) -> int:
    try:
        return int(text)
    except (TypeError, ValueError):
        return default


class MenuUI:
    """Guided interface over a :class:`CommandRouter`.

    Keeps zero money state itself; the only per-process state is the
    order-history cache, which is openly labelled "this session" because a
    redeploy legitimately loses it.
    """

    def __init__(
        self,
        router: CommandRouter,
        *,
        support_contact: str = "",
        pay_upi_id: str = "",
        famgateway_api_key: str = "",
        famgateway_base_url: str = "https://famgateway.in",
        public_url: str = "",
        smm_api_key: str = "",
        history_size: int = 20,
        now: Optional[Callable[[], float]] = None,
    ) -> None:
        self.router = router
        self.catalog: Catalog = router.catalog
        self.pricer: Pricer = router.pricer
        #: Wire the live owner toggles into the router so typed commands (/buy,
        #: /createbot, ...) honour the same switches the buttons use. The router
        #: treats a None hook as "enabled", so commands keep working in tests and
        #: in deployments (main bot) before any UI is constructed.
        self.router.bot_enabled_fn = self.bot_enabled
        self.router.createbot_enabled_fn = self.createbot_enabled
        #: Default support contact (from SUPPORT_CONTACT env). The owner can
        #: change it live from the admin panel, which persists an override in
        #: the wallet store's kv table; ``support_contact`` reads that first.
        self._support_default = support_contact.strip()
        #: Default UPI VPA (from PAY_UPI_ID env). The owner can edit it live
        #: from the admin panel ("💳 UPI ID"), which persists an override in
        #: the wallet store's kv table so it survives redeploys; ``pay_upi_id``
        #: reads that override first. The QR image is a separate admin setting.
        self._upi_default = pay_upi_id.strip()
        #: FamGateway config. The owner can set the API key live from the admin
        #: panel ("💳 FamGateway"): a kv override wins over this env default.
        #: When a key is present, Add Money creates a live, auto-verifying UPI
        #: order instead of asking customers to screenshot a manual QR.
        self._fg_api_default = famgateway_api_key.strip()
        self._fg_base_url = famgateway_base_url
        #: Public base URL of this deployment. When set, the FamGateway order is
        #: created with a per-order ``webhook_url`` so FamGateway pushes the
        #: payment callback straight to this bot -- fully automatic credit with
        #: no dashboard config. Empty relies on the dashboard/webhook or the
        #: customer's 🔄 Check status tap to poll+credit.
        self.public_url = (public_url or "").rstrip("/")
        self._fg_client = None  # lazy, built from the (possibly kv-overridden) key
        #: order_id -> (user_id, amount Decimal, payable Decimal, created_ts).
        #: Session-scoped: a redeploy loses it, but the customer just re-taps
        #: Add Money and the old order is irrelevant (nobody pays twice).
        self._fg_orders: dict[str, tuple[str, Decimal, Decimal, float]] = {}
        self._maintenance_memory = False  # in-memory fallback if no kv store
        #: In-memory fallbacks for the two owner feature toggles when there is
        #: no kv store (tests / dev). Real deployments persist in the kv table.
        self._bot_enabled_memory = True   # allow users to use this bot
        #: Cloning is disabled BY DEFAULT ("for now disable the bot cloning
        #: feature for users"); the owner re-enables it live from the admin
        #: panel, which persists the choice so a redeploy keeps it.
        self._createbot_memory = False    # allow users to clone this bot
        #: Social boost is OFF by default even when SMM_API_KEY is set. The
        #: owner flips it from the admin panel; persists in kv across deploys.
        self._smm_memory = False
        #: Referral programme: OFF by default; owner flips from admin.
        self._referral_memory = False
        self._referral_rate_memory = None
        #: Fake activity feed on the updates channel. Default OFF.
        self._updates_auto_memory = False
        #: Env default for the panel API key. Owner can set a kv override from
        #: the admin panel (same pattern as FamGateway) without a redeploy.
        self._smm_api_default = (smm_api_key or "").strip()
        #: user_id -> [(timestamp, slug, ok, one-line summary)].
        #: Session-scoped by design; say that on the screen.
        self._history: dict[str, list[tuple[float, str, bool, str]]] = {}
        self._history_size = history_size
        #: In-memory favourites fallback when there is no kv store (tests/dev).
        self._fav_fallback: dict[str, list[str]] = {}
        self._now = now or time.time
        #: Active top-up / QR wizards. Session-scoped is fine: a restart
        #: just makes the customer re-tap Add Money, it never loses money
        #: (rows are written only after the screenshot lands).
        self._wizard: dict[str, dict] = {}
        #: Force-subscribe channel. Empty chat = off. Persisted in kv;
        #: this dict is the in-memory fallback for tests / no store.
        self._force_sub_memory: dict[str, str] = {
            "chat": "", "title": "", "username": "", "link": "",
        }
        self._updates_memory: dict[str, str] = {
            "chat": "", "title": "", "username": "", "link": "",
        }
        #: Injected by the Telegram transport: (chat_id, user_id) -> member
        #: status string (creator/administrator/member/restricted/left/kicked/error).
        self.chat_member_fn: Optional[Callable[[str, str], str]] = None
        #: Injected: chat identifier -> {ok, id, title, username, invite_link, bot_is_admin}.
        self.chat_info_fn: Optional[Callable[[str], dict]] = None
        #: user_id -> (epoch, is_member). Short TTL so a join is picked up
        #: quickly without calling getChatMember on every tap.
        self._fs_cache: dict[str, tuple[float, bool]] = {}
        #: Peek of ``user_exists`` taken *before* ``note_user``/``touch_user``
        #: on this request. Telegram notes the user before ``text()``, so
        #: without this stash a first ``/start r_*`` would look like an
        #: existing customer and never bind.
        self._known_before_touch: dict[str, bool] = {}

    def favourites_card(self, user_id: str) -> Reply:
        """⭐ Favourites: the services this customer starred, each buyable."""
        favs = self.favourites(user_id)
        if not favs:
            return Reply(
                "⭐ Favourites\n\nYou haven't starred anything yet. Open a service "
                "and tap ★ to save it here for one-tap access.",
                rows=((("🛒 Browse services", "l"), ("🏠 Menu", "m")),),
            )
        rows: list[tuple[tuple[str, str], ...]] = []
        lines = ["⭐ Your favourites:\n"]
        for slug in favs:
            try:
                cost = self.catalog.get(slug)
                name = cost.name
                price = self.pricer.price(cost).gross_price
            except Exception:  # noqa: BLE001 - a removed service shouldn't blank it
                continue
            lines.append(f"{_emoji(slug)} {name} · {price}")
            rows.append(((f"🎯 Open · {price}", f"s:{slug}"),
                         ("★ Remove", f"fvt:{slug}")))
        rows.append((("🛒 Browse services", "l"), ("🏠 Menu", "m")))
        return Reply("\n".join(lines), rows=tuple(rows))

    def support_card(self, user_id: str) -> Reply:
        """🆘 Support screen: how to reach the owner."""
        contact = self.support_contact
        if contact:
            # If it's a bare @username, keep the @; the helper formats it.
            handle = contact if contact.startswith("@") else f"@{contact}"
            lines = (
                f"🆘 Need help?\n\n"
                f"Message the owner on Telegram: {handle}\n\n"
                "For issues, include the order/number and what happened. "
                "Refunds happen automatically if no OTP arrives."
            )
            rows = ((("🛒 Buy a number", "l"), ("🧾 My numbers", "o"),
                     ("🏠 Menu", "m")),)
            return Reply(lines, rows=rows)
        return Reply(
            "🆘 Need help?\n\n"
            "Support is being set up — message the bot owner directly for now.",
            rows=((("🛒 Buy a number", "l"), ("🏠 Menu", "m")),),
        )

    # -- stores / small helpers -------------------------------------------
    @property
    def _store(self):
        """The wallet store backing top-ups, or None in dict-mode (tests/dev)."""
        return getattr(self.router, "wallets", None)

    def _touch_user(self, user_id: str, username: str = "") -> None:
        """Remember this Telegram id used the bot, even with a ₹0 wallet.

        Best-effort: a directory write must never block a tap. Tests and
        dict-mode routers have no store and skip.
        """
        store = self._store
        fn = getattr(store, "touch_user", None)
        if not callable(fn) or not user_id:
            return
        try:
            fn(user_id, username=username)
        except TypeError:
            try:
                fn(user_id)
            except Exception:  # noqa: BLE001
                log.debug("touch_user failed for %s", user_id, exc_info=True)
        except Exception:  # noqa: BLE001 - directory is not the money path
            log.debug("touch_user failed for %s", user_id, exc_info=True)

    def note_user(self, user_id: str, username: str = "") -> None:
        """Transport hook: record last-seen + Telegram username.

        Snapshots whether this id was already a customer *before* the upsert
        so a first-ever ``/start r_*`` can still bind.
        """
        if user_id and user_id not in self._known_before_touch:
            self._known_before_touch[user_id] = self._user_known(user_id)
        self._touch_user(user_id, username=username)

    def _user_known(self, user_id: str) -> bool:
        """True if this Telegram id has used the bot before this request."""
        store = self._store
        fn = getattr(store, "user_exists", None)
        if not callable(fn) or not user_id:
            return False
        try:
            return bool(fn(user_id))
        except Exception:  # noqa: BLE001
            return False

    def _consume_known_before(self, user_id: str) -> bool:
        if user_id in self._known_before_touch:
            return self._known_before_touch.pop(user_id)
        return self._user_known(user_id)

    _USERS_BTN_PAGE = 8

    def _username_of(self, uid: str) -> str:
        store = self._store
        fn = getattr(store, "usernames", None)
        if not callable(fn) or not uid:
            return ""
        try:
            return str((fn() or {}).get(str(uid), "") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _tg_profile_url(self, uid: str, username: str = "") -> str:
        """URL-button payload, or empty when Telegram would reject it.

        ``tg://user?id=`` is legal in the Bot API but Telegram rejects the
        *whole* inline keyboard (BUTTON_URL_INVALID) when any listed user
        hides their forward-link. That made 👥 All users look dead: the
        callback answered, the message never changed. Only ``https://t.me/``
        usernames are safe on a multi-button screen.
        """
        handle = (username or self._username_of(uid) or "").lstrip("@")
        if handle and all(c.isalnum() or c == "_" for c in handle):
            return f"url:https://t.me/{handle}"
        return ""

    @staticmethod
    def _clone_bot_handle(bot) -> str:
        """Public @username of a clone bot (no @), or empty."""
        handle = (getattr(bot, "bot_username", "") or "").strip().lstrip("@")
        if handle in {"", "?"}:
            return ""
        if all(c.isalnum() or c == "_" for c in handle):
            return handle
        return ""

    def _ensure_clone_username(self, bot) -> str:
        """Stored @username, else getMe + persist. Tests stub ``clone_username_fn``.

        ``clone_username_fn``: callable(token)->name, ``False`` to skip network,
        ``None`` (default) to call Telegram getMe.
        """
        handle = self._clone_bot_handle(bot)
        if handle:
            return handle
        fn = getattr(self, "clone_username_fn", None)
        if fn is False:
            return ""
        token = getattr(bot, "bot_token", "") or ""
        if callable(fn):
            try:
                handle = (fn(token) or "").strip().lstrip("@")
            except Exception:  # noqa: BLE001
                handle = ""
        else:
            try:
                from ..createbot import platform_username_from_token
                handle = (platform_username_from_token(token) or "").lstrip("@")
            except Exception:  # noqa: BLE001 - list still renders without it
                handle = ""
        if handle in {"", "?"}:
            return ""
        if not all(c.isalnum() or c == "_" for c in handle):
            return ""
        try:
            bot.bot_username = handle
        except Exception:  # noqa: BLE001
            pass
        registry = getattr(self.router, "subbots", None)
        setter = getattr(registry, "set_username", None) if registry is not None else None
        if callable(setter) and getattr(bot, "id", ""):
            try:
                setter(bot.id, handle)
            except Exception:  # noqa: BLE001
                log.debug("could not persist clone username for %s", bot.id, exc_info=True)
        return handle

    @property
    def support_contact(self) -> str:
        """The support username customers see, live-editable by the owner.

        An owner-set override wins (persisted in the wallet kv table, so it
        survives redeploys); otherwise the SUPPORT_CONTACT env default is used.
        """
        store = self._store_for_kv()
        if store is not None:
            try:
                v = store.kv_get("support_contact")
                if v:
                    return v
            except Exception:  # noqa: BLE001 - fall back to default
                pass
        return self._support_default

    def _set_support_contact(self, value: str) -> None:
        """Persist the owner-edited support username."""
        store = self._store_for_kv()
        if store is not None:
            try:
                store.kv_set("support_contact", value.strip())
                return
            except Exception:  # noqa: BLE001
                pass
        # In-memory fallback (tests / no kv store).
        self._support_default = value.strip()

    @property
    def pay_upi_id(self) -> str:
        """The UPI VPA customers pay to, live-editable by the owner.

        An owner-set override wins (persisted in the wallet kv table, so it
        survives redeploys); otherwise the PAY_UPI_ID env default is used.
        """
        store = self._store_for_kv()
        if store is not None:
            try:
                v = store.kv_get("pay_upi_id")
                if v:
                    return v
            except Exception:  # noqa: BLE001 - fall back to default
                pass
        return self._upi_default

    def _set_pay_upi_id(self, value: str) -> None:
        """Persist the owner-edited UPI VPA."""
        store = self._store_for_kv()
        if store is not None:
            try:
                store.kv_set("pay_upi_id", value.strip())
                return
            except Exception:  # noqa: BLE001
                pass
        # In-memory fallback (tests / no kv store).
        self._upi_default = value.strip()

    # -- FamGateway ------------------------------------------------------
    @property
    def famgateway_api_key(self) -> str:
        """The live FamGateway API key, owner-live-editable.

        An owner-set override wins (persisted in the wallet kv table so it
        survives redeploys); otherwise the FAMGATEWAY_API_KEY env default.
        """
        store = self._fg_store()
        if store is not None:
            try:
                v = store.kv_get("famgateway_api_key")
                if v:
                    return v
            except Exception:  # noqa: BLE001 - fall back to default
                pass
        return self._fg_api_default

    def _set_famgateway_api_key(self, value: str) -> None:
        """Persist the owner-edited FamGateway API key."""
        if self._is_clone:
            return
        store = self._fg_store()
        if store is not None:
            try:
                store.kv_set("famgateway_api_key", value.strip())
                if value.strip():
                    self._fg_client = None  # force rebuild from the new key
                return
            except Exception:  # noqa: BLE001
                pass
        self._fg_api_default = value.strip()
        self._fg_client = None

    def _new_fg_client(self):
        """Build a live FamGateway client from the current (kv-overridden) key."""
        from ..gateway import FamGateway  # local: optional dependency

        key = self.famgateway_api_key
        if not key:
            return None
        return FamGateway(key, base_url=self._fg_base_url)

    @property
    def fg_client(self):
        """A FamGateway client or None when no API key is configured."""
        if not self.famgateway_api_key:
            return None
        if self._fg_client is None:
            self._fg_client = self._new_fg_client()
        return self._fg_client

    @property
    def fg_enabled(self) -> bool:
        """True when automated UPI top-ups are configured (an API key is set)."""
        return self.fg_client is not None

    # -- favourites ------------------------------------------------------
    def _fav_key(self, user_id: str) -> str:
        return f"fav:{user_id}"

    def favourites(self, user_id: str) -> list[str]:
        """The slugs this user has starred, in the order added."""
        store = self._store_for_kv()
        raw = ""
        if store is not None:
            try:
                raw = store.kv_get(self._fav_key(user_id)) or ""
            except Exception:  # noqa: BLE001
                raw = ""
        else:
            raw = ",".join(self._fav_fallback.get(user_id, []))
        return [s for s in raw.split(",") if s and self.catalog.has(s)]

    def is_favourite(self, user_id: str, slug: str) -> bool:
        return slug in self.favourites(user_id)

    def toggle_favourite(self, user_id: str, slug: str) -> bool:
        """Flip a service's starred state; returns True if now a favourite."""
        cur = self.favourites(user_id)
        if slug in cur:
            cur.remove(slug)
            fav = False
        else:
            cur.append(slug)
            fav = True
        store = self._store_for_kv()
        if store is not None:
            try:
                store.kv_set(self._fav_key(user_id), ",".join(cur))
            except Exception:  # noqa: BLE001 - non-fatal
                pass
        else:
            self._fav_fallback[user_id] = cur
        return fav

    def maintenance_on(self) -> bool:
        """True while the owner has paused buying (admin panel toggle)."""
        store = self._store_for_kv()
        if store is not None:
            return (store.kv_get("maintenance") or "0") == "1"
        return self._maintenance_memory

    def _toggle_maintenance(self) -> bool:
        """Flip the flag; returns the new state. Persisted across redeploys."""
        new = not self.maintenance_on()
        store = self._store_for_kv()
        if store is not None:
            store.kv_set("maintenance", "1" if new else "0")
        self._maintenance_memory = new
        return new

    # -- owner feature toggles --------------------------------------------
    # Two live switches the owner flips from the admin panel: whether customers
    # may USE the bot at all, and whether customers may CLONE it ("Run your own
    # bot"). Both persist in the wallet kv table so they survive redeploys, and
    # both gate the exact entry points (button tap + typed command) so the UI
    # and the command router can never disagree.

    def bot_enabled(self) -> bool:
        """True while customers may use the bot (owner kill-switch OFF).

        Independent of maintenance, which only pauses buying; this gates ALL
        customer activity (manual top-ups too) because the owner asked for a
        plain "allow users to use this bot" on/off.
        """
        store = self._store_for_kv()
        if store is not None:
            try:
                v = store.kv_get("feature_bot_enabled")
                if v in ("1", "0"):
                    return v == "1"
            except Exception:  # noqa: BLE001 - fall back to memory
                pass
        return self._bot_enabled_memory

    def _toggle_bot_enabled(self) -> bool:
        """Flip the access switch; returns the new state."""
        if self._is_clone:
            return self.bot_enabled()
        new = not self.bot_enabled()
        store = self._store_for_kv()
        if store is not None:
            try:
                store.kv_set("feature_bot_enabled", "1" if new else "0")
            except Exception:  # noqa: BLE001 - memory still reflects the flip
                pass
        self._bot_enabled_memory = new
        return new

    def createbot_enabled(self) -> bool:
        """True while customers may create a clone ('Run your own bot').

        The feature only exists if this router has a sub-bot registry; if not,
        the whole button/command is unavailable regardless of the toggle.

        The master switch lives on the *platform* store so turning it on
        on the main bot also shows the button on every clone. Clones never
        write this flag.
        """
        if getattr(self.router, "subbots", None) is None:
            return False
        store = self._feature_store()
        if store is not None:
            try:
                v = store.kv_get("feature_createbot")
                if v in ("1", "0"):
                    return v == "1"
            except Exception:  # noqa: BLE001 - fall back to memory
                pass
        return self._createbot_memory

    def _toggle_createbot(self) -> bool:
        """Flip the master clone switch; returns the new state."""
        if self._is_clone:
            return self.createbot_enabled()
        new = not self.createbot_enabled()
        store = self._store_for_kv()
        if store is not None:
            try:
                store.kv_set("feature_createbot", "1" if new else "0")
            except Exception:  # noqa: BLE001 - memory still reflects the flip
                pass
        self._createbot_memory = new
        return new

    def smm_enabled(self) -> bool:
        """True while customers may see 📣 Social boost.

        Needs a wired shop (``SMM_API_KEY``). Default OFF; the owner flips
        it from the admin panel. Master switch lives on the platform store
        so clones follow the main bot. Clones never write this flag.
        """
        if getattr(self.router, "smm_shop", None) is None:
            return False
        store = self._feature_store()
        if store is not None:
            try:
                v = store.kv_get("feature_smm")
                if v in ("1", "0"):
                    return v == "1"
            except Exception:  # noqa: BLE001 - fall back to memory
                pass
        return self._smm_memory

    def _toggle_smm(self) -> bool:
        """Flip Social boost; returns the new state. Main owner only."""
        if self._is_clone:
            return self.smm_enabled()
        if getattr(self.router, "smm_shop", None) is None:
            return False
        new = not self.smm_enabled()
        store = self._store_for_kv()
        if store is not None:
            try:
                store.kv_set("feature_smm", "1" if new else "0")
            except Exception:  # noqa: BLE001 - memory still reflects the flip
                pass
        self._smm_memory = new
        return new

    def referral_enabled(self) -> bool:
        """True while customers may invite friends. Default OFF. Platform flag."""
        from ..referral import is_enabled
        store = self._feature_store()
        if store is not None:
            try:
                return is_enabled(store)
            except Exception:  # noqa: BLE001
                pass
        return bool(self._referral_memory)

    def referral_rate(self):
        from ..referral import get_rate, DEFAULT_RATE
        store = self._feature_store()
        if store is not None:
            try:
                return get_rate(store)
            except Exception:  # noqa: BLE001
                pass
        return self._referral_rate_memory or DEFAULT_RATE

    def referral_label(self) -> str:
        if not self.referral_enabled():
            return "off"
        rate = self.referral_rate()
        return f"on · {rate:.0%}"

    def _toggle_referral(self) -> bool:
        if self._is_clone:
            return self.referral_enabled()
        from ..referral import is_enabled, set_enabled
        store = self._feature_store() or self._store_for_kv()
        if store is not None:
            new = not is_enabled(store)
            set_enabled(store, new)
            self._referral_memory = new
            return new
        self._referral_memory = not self._referral_memory
        return self._referral_memory

    def _set_referral_rate(self, rate) -> None:
        if self._is_clone:
            return
        from ..referral import set_rate
        store = self._feature_store() or self._store_for_kv()
        if store is not None:
            set_rate(store, rate)
        self._referral_rate_memory = rate

    def updates_auto_on(self) -> bool:
        """Master switch for auto-posts to the updates channel. Default ON."""
        store = self._feature_store()
        if store is not None:
            try:
                v = store.kv_get("feature_updates")
                if v == "0":
                    return False
                if v == "1":
                    return True
            except Exception:  # noqa: BLE001
                pass
        return bool(self._updates_auto_memory)

    def _toggle_updates_auto(self) -> bool:
        if self._is_clone:
            return self.updates_auto_on()
        new = not self.updates_auto_on()
        store = self._feature_store() or self._store_for_kv()
        if store is not None:
            try:
                store.kv_set("feature_updates", "1" if new else "0")
            except Exception:  # noqa: BLE001
                pass
        self._updates_auto_memory = new
        return new

    def _invite_handle(self) -> str:
        """Public @username of *this* bot (clone or platform), no @.

        Clone invite links must open the clone, not YC OTP. Username is
        cached on the router; if missing we resolve it once from the clone
        token (getMe) and remember it.
        """
        if self._is_clone:
            handle = (getattr(self.router, "clone_bot_username", "") or "").lstrip("@")
            if handle:
                return handle
            token = getattr(self.router, "clone_bot_token", "") or ""
            if not token:
                return ""
            try:
                from ..createbot import platform_username_from_token
                handle = (platform_username_from_token(token) or "").lstrip("@")
            except Exception:  # noqa: BLE001 - never block the card
                handle = ""
            if handle:
                try:
                    self.router.clone_bot_username = handle
                except Exception:  # noqa: BLE001
                    pass
            return handle
        return (getattr(self.router, "platform_bot_username", "") or "").lstrip("@")

    def _try_bind_referral(self, user_id: str, body: str, *,
                           existing: bool = False) -> None:
        from ..referral import bind, parse_start_payload
        ref = parse_start_payload(body)
        if not ref:
            return
        store = self._store_for_kv()
        if store is None:
            return
        try:
            bind(store, user_id, ref, existing=existing)
        except Exception:  # noqa: BLE001
            log.debug("referral bind failed", exc_info=True)

    def invite_card(self, user_id: str) -> "Reply":
        """👥 Invite & earn — share link + personal stats."""
        from ..referral import invite_link, stats
        if not self.referral_enabled():
            return Reply(
                "👥 Invite & earn is off right now.",
                ok=False, rows=((("🏠 Menu", "m"),),),
            )
        rate = self.referral_rate()
        handle = self._invite_handle()
        link = invite_link(handle, user_id)
        store = self._store_for_kv()
        n, earned = (0, None)
        if store is not None:
            try:
                n, earned = stats(store, user_id)
            except Exception:  # noqa: BLE001
                n, earned = 0, None
        from ..money import Money as _M
        earned_s = str(earned) if earned is not None else str(_M(0))
        share = (
            f"Your link:\n`{link}`\n\n"
            if link else
            "Share this bot with friends. They must open this same bot "
            "so the invite counts.\n\n"
        )
        return Reply(
            "👥 Invite & earn\n\n"
            f"You earn {rate:.0%} of every number or social boost a friend "
            "buys after they join with your link. Refunds reverse the reward.\n\n"
            f"{share}"
            f"Friends joined: {n}\n"
            f"Earned: {earned_s}",
            rows=((("🏠 Menu", "m"),),),
        )

    def referral_admin(self, user_id: str) -> "Reply":
        if not self.router._is_owner(user_id) or self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        on = self.referral_enabled()
        rate = self.referral_rate()
        text = (
            f"👥 Referral — {'ON' if on else 'OFF'}\n\n"
            f"Friends earn {rate:.0%} of a referred customer's net spend "
            "(OTP delivered + social boost). Refunds claw it back.\n"
            "Cap is 10%. Clones follow this rate and cannot change it.\n\n"
            "Customers see 👥 Invite & earn on the menu when this is ON."
        )
        rows = (
            (("🟢 Turn on" if not on else "🔴 Turn off", "a:reftog"),
             ("✏️ Set percent", "ax:refrate")),
            (("◀️ Owner panel", "a"),),
        )
        return Reply(text, rows=rows)

    @property
    def smm_api_key(self) -> str:
        """Live panel API key: kv override wins over the env default."""
        store = self._feature_store()
        if store is not None:
            try:
                v = store.kv_get("smm_api_key")
                if v:
                    return v
            except Exception:  # noqa: BLE001
                pass
        return self._smm_api_default

    def _set_smm_api_key(self, value: str) -> None:
        """Persist the owner-edited Social boost panel key. Main owner only."""
        if self._is_clone:
            return
        value = (value or "").strip()
        store = self._feature_store() or self._store_for_kv()
        if store is not None:
            try:
                store.kv_set("smm_api_key", value)
            except Exception:  # noqa: BLE001
                pass
        self._smm_api_default = value
        boot = getattr(self.router, "smm_boot", None)
        if callable(boot) and value:
            try:
                boot(value)
            except Exception:  # noqa: BLE001 - kv is saved; next boot retries
                log.warning("smm_boot after key save failed", exc_info=True)
        elif value:
            shop = getattr(self.router, "smm_shop", None)
            prov = getattr(shop, "provider", None) if shop is not None else None
            if prov is not None and hasattr(prov, "api_key"):
                prov.api_key = value

    def _bot_closed_reply(self, user_id: str) -> Optional[Reply]:
        """A reply when a non-owner is shut out by the access switch, else None."""
        if self.router._is_owner(user_id):
            return None
        if not self.bot_enabled():
            return Reply(
                "🔒 This bot is temporarily switched off by the owner. "
                "\n\nYour balance and any active numbers are safe. Please try "
                "again later.",
                ok=False, rows=((("🏠 Menu", "m"),),),
            )
        return None

    # -- force subscribe --------------------------------------------------
    _FS_TTL = 90.0
    _FS_MEMBER = frozenset({"creator", "administrator", "member", "restricted"})

    def force_sub_config(self) -> Optional[dict[str, str]]:
        """The live force-sub channel, or None when the feature is off."""
        data = dict(self._force_sub_memory)
        store = self._store_for_kv()
        if store is not None:
            try:
                raw = store.kv_get("force_sub") or ""
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        data.update({k: str(parsed.get(k) or "") for k in
                                     ("chat", "title", "username", "link")})
            except Exception:  # noqa: BLE001
                pass
        chat = (data.get("chat") or "").strip()
        if not chat:
            return None
        return data

    def _set_force_sub(self, cfg: Optional[dict[str, str]]) -> None:
        payload = {"chat": "", "title": "", "username": "", "link": ""}
        if cfg and (cfg.get("chat") or "").strip():
            payload = {k: str(cfg.get(k) or "").strip() for k in payload}
        self._force_sub_memory = payload
        self._fs_cache.clear()
        store = self._store_for_kv()
        if store is not None:
            try:
                store.kv_set("force_sub", json.dumps(payload))
            except Exception:  # noqa: BLE001
                pass

    def force_sub_label(self) -> str:
        cfg = self.force_sub_config()
        if not cfg:
            return "off"
        handle = cfg.get("username") or ""
        if handle:
            return "ON · @" + handle.lstrip("@")
        title = cfg.get("title") or cfg.get("chat") or ""
        return f"ON · {title}" if title else "ON"

    @staticmethod
    def _parse_channel(raw: str) -> Optional[str]:
        """Normalise owner input to ``@username`` / ``-100id``, or ``''`` to disable.

        Returns None when the input isn't a channel at all (e.g. an invite
        hash with no chat id — getChatMember cannot use those).
        """
        s = (raw or "").strip()
        if not s:
            return None
        if s.lower() in ("off", "disable", "none", "clear", "-", "0"):
            return ""
        s = s.replace("https://", "").replace("http://", "")
        s = s.replace("www.", "")
        for prefix in ("t.me/", "telegram.me/", "telegram.dog/"):
            if s.lower().startswith(prefix):
                s = s[len(prefix):]
                break
        s = s.strip().strip("/")
        if not s or s.startswith("+") or s.lower().startswith("joinchat"):
            return None
        if s.startswith("@"):
            name = s[1:].split("/", 1)[0]
            return f"@{name}" if name else None
        if s.replace("-", "").isdigit():
            if s.startswith("-"):
                return s
            # Channel ids are -100… ; a pasted 100… is the same id unsigned.
            if s.startswith("100") and len(s) >= 10:
                return "-" + s
            return s
        # Bare public username.
        name = s.split("/", 1)[0]
        if re.match(r"^[A-Za-z][A-Za-z0-9_]{3,31}$", name):
            return "@" + name
        return None

    def _is_force_subscribed(self, user_id: str, *, fresh: bool = False) -> bool:
        """True when the user is a member of the force-sub channel (or feature off)."""
        cfg = self.force_sub_config()
        if not cfg:
            return True
        chat = cfg.get("chat") or ""
        if not chat:
            return True
        now = self._now()
        if not fresh:
            hit = self._fs_cache.get(user_id)
            if hit is not None and now - hit[0] < self._FS_TTL:
                return hit[1]
        fn = self.chat_member_fn
        if not callable(fn):
            # No Telegram wire (tests without a stub): treat as NOT joined so
            # the gate is actually exercised. Production always injects fn.
            joined = False
        else:
            try:
                status = str(fn(chat, user_id) or "")
            except Exception:  # noqa: BLE001 - never freeze the shop
                log.warning("force-sub membership check failed", exc_info=True)
                status = "error"
            if status in self._FS_MEMBER:
                joined = True
            elif status == "error":
                # Telegram blip: fail OPEN so a getChatMember outage does not
                # lock paying customers out. Left/kicked still block.
                log.warning("force-sub check errored for %s; allowing this tap", user_id)
                joined = True
            else:
                joined = False
        self._fs_cache[user_id] = (now, joined)
        return joined

    def _force_sub_prompt(self, *, again: bool = False) -> Reply:
        cfg = self.force_sub_config() or {}
        handle = (cfg.get("username") or "").lstrip("@")
        title = cfg.get("title") or (f"@{handle}" if handle else "our channel")
        link = (cfg.get("link") or "").strip()
        if not link and handle:
            link = f"https://t.me/{handle}"
        lead = (
            "⚠️ You're not in the channel yet. Join, then tap ✅ I've joined."
            if again else
            "🔒 Join our channel to use this bot."
        )
        rows: list[tuple[tuple[str, str], ...]] = []
        if link:
            rows.append((("📢 Join channel", f"url:{link}"),))
        rows.append((("✅ I've joined", "fs:ok"),))
        where = f"@{handle}" if handle else title
        return Reply(
            f"{lead}\n\n"
            f"1. Tap 📢 Join channel and join {where}\n"
            "2. Come back here and tap ✅ I've joined\n\n"
            "The bot checks membership for real — just tapping isn't enough.",
            ok=False,
            rows=tuple(rows),
        )

    def _force_sub_gate(self, user_id: str, *, allow_check: bool = False) -> Optional[Reply]:
        """Join-wall for non-owners when force-sub is on. None = let them through."""
        if self.router._is_owner(user_id):
            return None
        if not self.force_sub_config():
            return None
        if allow_check:
            return None
        if self._is_force_subscribed(user_id):
            return None
        return self._force_sub_prompt()

    def _force_sub_recheck(self, user_id: str) -> Reply:
        """✅ I've joined — live membership check, then menu or the wall again."""
        if self._is_force_subscribed(user_id, fresh=True):
            menu = self.main_menu(user_id)
            return replace(menu, text="✅ You're in. Welcome!\n\n" + menu.text)
        return self._force_sub_prompt(again=True)

    def force_sub_admin(self, user_id: str) -> Reply:
        """Owner screen: current channel + set / turn off."""
        if not self.router._is_owner(user_id):
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        cfg = self.force_sub_config()
        if cfg:
            handle = (cfg.get("username") or "").lstrip("@")
            shown = f"@{handle}" if handle else (cfg.get("title") or cfg.get("chat"))
            text = (
                "📢 Force subscribe — ON\n\n"
                f"Channel: {shown}\n"
                f"Chat id: `{cfg.get('chat')}`\n\n"
                "Customers must join this channel before they can use the bot.\n"
                "This bot must stay an administrator there so it can check "
                "membership via Telegram."
            )
            rows = (
                (("✏️ Change channel", "ax:fs"), ("🔴 Turn off", "a:fsoff")),
                (("◀️ Owner panel", "a"),),
            )
        else:
            text = (
                "📢 Force subscribe — OFF\n\n"
                "When ON, every customer has to join a channel you choose "
                "before they can use the bot.\n\n"
                "1. Add THIS bot as an administrator in your channel "
                "(membership check needs it).\n"
                "2. Tap ✏️ Set channel and send @username, or forward a post "
                "from the channel."
            )
            rows = (
                (("✏️ Set channel", "ax:fs"),),
                (("◀️ Owner panel", "a"),),
            )
        return Reply(text, rows=rows)

    def _apply_force_sub_input(self, user_id: str, body: str) -> Reply:
        """Persist / disable the force-sub channel from owner input."""
        ident = self._parse_channel(body)
        if ident is None:
            return Reply(
                "That doesn't look like a channel.\n\n"
                "Send `@username` (public) or the numeric id (`-100…`), "
                "or forward a post from the channel.\n"
                "Invite links alone aren't enough — Telegram needs the chat id "
                "to check membership.\n\n"
                "Send `off` to disable.",
                ok=False, rows=((("✖️ Cancel", "a"),),),
            )
        if ident == "":
            self._set_force_sub(None)
            self._wizard.pop(user_id, None)
            return Reply(
                "✅ Force subscribe is OFF. Anyone can use the bot again.",
                rows=((("📊 Admin Panel", "a"),),),
            )
        title = ident
        username = ident[1:] if ident.startswith("@") else ""
        link = f"https://t.me/{username}" if username else ""
        chat = ident
        info_fn = self.chat_info_fn
        if callable(info_fn):
            try:
                info = info_fn(ident) or {}
            except Exception as exc:  # noqa: BLE001
                log.warning("force-sub getChat failed: %s", exc)
                info = {"ok": False, "error": str(exc)}
            if not info.get("ok"):
                err = info.get("error") or "couldn't reach that chat"
                return Reply(
                    f"⚠️ Couldn't use that channel ({err}).\n\n"
                    "Add THIS bot as an administrator in the channel, then "
                    "send @username or forward a post from it again.",
                    ok=False, rows=((("✖️ Cancel", "a"),),),
                )
            if not info.get("bot_is_admin"):
                return Reply(
                    "⚠️ I can see the channel but I'm not an admin there.\n\n"
                    "Make this bot an administrator (any role is fine), then "
                    "send the channel again so membership checks work.",
                    ok=False, rows=((("✖️ Cancel", "a"),),),
                )
            chat = str(info.get("id") or chat)
            title = str(info.get("title") or title)
            username = str(info.get("username") or username)
            link = str(info.get("invite_link") or link)
        self._set_force_sub({
            "chat": chat, "title": title, "username": username, "link": link,
        })
        self._wizard.pop(user_id, None)
        shown = f"@{username}" if username else title
        return Reply(
            f"✅ Force subscribe is ON.\n\n"
            f"Customers must join {shown} before they can use the bot.\n"
            "They'll see a Join channel button and ✅ I've joined — we check "
            "membership with Telegram, not the honour system.",
            rows=((("📢 Force sub", "a:fs"),), (("📊 Admin Panel", "a"),)),
        )

    def updates_channel_config(self) -> Optional[dict[str, str]]:
        """The live updates channel, or None when posting is off."""
        data = dict(self._updates_memory)
        store = self._feature_store()
        if store is not None:
            try:
                raw = store.kv_get("updates_channel") or ""
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        data.update({k: str(parsed.get(k) or "") for k in
                                     ("chat", "title", "username", "link")})
            except Exception:  # noqa: BLE001
                pass
        chat = (data.get("chat") or "").strip()
        if not chat:
            return None
        return data

    def _set_updates_channel(self, cfg: Optional[dict[str, str]]) -> None:
        if self._is_clone:
            return
        payload = {"chat": "", "title": "", "username": "", "link": ""}
        if cfg and (cfg.get("chat") or "").strip():
            payload = {k: str(cfg.get(k) or "").strip() for k in payload}
        self._updates_memory = payload
        store = self._feature_store()
        if store is not None:
            try:
                store.kv_set("updates_channel", json.dumps(payload))
                # Turning the channel on/off also arms/disarms auto-post.
                on = bool((payload.get("chat") or "").strip())
                store.kv_set("feature_updates", "1" if on else "0")
                self._updates_auto_memory = on
            except Exception:  # noqa: BLE001
                pass
        poster = getattr(self.router, "updates_poster", None)
        if poster is not None:
            poster._store = store or getattr(poster, "_store", None)

    def updates_channel_label(self) -> str:
        cfg = self.updates_channel_config()
        if not cfg:
            return "off"
        handle = cfg.get("username") or ""
        if handle:
            return "ON · @" + handle.lstrip("@")
        title = cfg.get("title") or cfg.get("chat") or ""
        return f"ON · {title}" if title else "ON"

    def updates_channel_admin(self, user_id: str) -> Reply:
        """Owner screen: public updates channel for deposits / sales / payouts."""
        if not self.router._is_owner(user_id) or self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        cfg = self.updates_channel_config()
        if cfg:
            handle = (cfg.get("username") or "").lstrip("@")
            shown = f"@{handle}" if handle else (cfg.get("title") or cfg.get("chat"))
            text = (
                "📣 Updates channel — ON\n\n"
                f"Channel: {shown}\n"
                f"Chat id: `{cfg.get('chat')}`\n\n"
                "Successful deposits, completed number purchases, social "
                "boost orders, and paid clone withdrawals are posted here "
                "for subscribers.\n"
                "This bot must stay an administrator so it can post."
            )
            rows = (
                (("✏️ Change channel", "ax:uc"), ("🔴 Turn off", "a:ucoff")),
                (("◀️ Owner panel", "a"),),
            )
        else:
            text = (
                "📣 Updates channel — OFF\n\n"
                "When ON, this bot posts to a channel you choose whenever:\n"
                "• a deposit is credited\n"
                "• a number purchase completes (OTP delivered)\n"
                "• a social boost is bought or delivered\n"
                "• a clone withdrawal is marked paid\n\n"
                "1. Add THIS bot as an administrator in the channel "
                "(Post messages permission).\n"
                "2. Tap ✏️ Set channel and send @username, or forward a post "
                "from the channel."
            )
            rows = (
                (("✏️ Set channel", "ax:uc"),),
                (("◀️ Owner panel", "a"),),
            )
        return Reply(text, rows=rows)

    def _apply_updates_channel_input(self, user_id: str, body: str) -> Reply:
        if self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        ident = self._parse_channel(body)
        if ident is None:
            return Reply(
                "That doesn't look like a channel.\n\n"
                "Send `@username` (public) or the numeric id (`-100…`), "
                "or forward a post from the channel.\n"
                "Send `off` to disable.",
                ok=False, rows=((("✖️ Cancel", "a"),),),
            )
        if ident == "":
            self._set_updates_channel(None)
            self._wizard.pop(user_id, None)
            return Reply(
                "✅ Updates channel is OFF. No more public posts.",
                rows=((("📊 Admin Panel", "a"),),),
            )
        title = ident
        username = ident[1:] if ident.startswith("@") else ""
        link = f"https://t.me/{username}" if username else ""
        chat = ident
        info_fn = self.chat_info_fn
        if callable(info_fn):
            try:
                info = info_fn(ident) or {}
            except Exception as exc:  # noqa: BLE001
                log.warning("updates-channel getChat failed: %s", exc)
                info = {"ok": False, "error": str(exc)}
            if not info.get("ok"):
                err = info.get("error") or "couldn't reach that chat"
                return Reply(
                    f"⚠️ Couldn't use that channel ({err}).\n\n"
                    "Add THIS bot as an administrator (with Post messages), "
                    "then send @username or forward a post from it again.",
                    ok=False, rows=((("✖️ Cancel", "a"),),),
                )
            if not info.get("bot_is_admin"):
                return Reply(
                    "⚠️ I can see the channel but I'm not an admin there.\n\n"
                    "Make this bot an administrator with permission to post, "
                    "then send the channel again.",
                    ok=False, rows=((("✖️ Cancel", "a"),),),
                )
            chat = str(info.get("id") or chat)
            title = str(info.get("title") or title)
            username = str(info.get("username") or username)
            link = str(info.get("invite_link") or link)
        self._set_updates_channel({
            "chat": chat, "title": title, "username": username, "link": link,
        })
        self._wizard.pop(user_id, None)
        shown = f"@{username}" if username else title
        return Reply(
            f"✅ Updates channel is ON.\n\n"
            f"Deposits, purchases, social boosts and paid withdrawals will "
            f"post to {shown}.",
            rows=((("📣 Updates channel", "a:uc"),), (("📊 Admin Panel", "a"),)),
        )

    def _post_update(self, text: str) -> None:
        poster = getattr(self.router, "updates_poster", None)
        post = getattr(poster, "post", None) if poster is not None else None
        if callable(post):
            try:
                post(text)
                return
            except Exception:  # noqa: BLE001
                log.debug("updates post failed", exc_info=True)
        # Tests / no poster: still a no-op unless a channel is configured
        # and we can build a one-shot poster from the store.
        store = self._feature_store()
        if store is None:
            return
        try:
            from .alerts import ChannelPoster
            ChannelPoster(store, bot_username=getattr(
                self.router, "platform_bot_username", "")).post(text)
        except Exception:  # noqa: BLE001
            pass

    def _store_for_kv(self):
        store = self._store
        if store is not None and callable(getattr(store, "kv_get", None)) \
                and callable(getattr(store, "kv_set", None)):
            return store
        return None

    def _feature_store(self):
        """Unscoped store for platform-wide flags (clone-bot on/off).

        Clone wallets are namespaced ``<bot>:<key>``. The master switch is
        written by the main bot and must be readable on clones without a
        matching prefix.
        """
        if self._is_clone:
            plat = getattr(self.router, "platform_wallets", None)
            if plat is not None and callable(getattr(plat, "kv_get", None)):
                return plat
        return self._store_for_kv()

    @property
    def _is_clone(self) -> bool:
        return bool(getattr(self.router, "is_clone", False))

    def _ping_telegram(self, token: str, chat_id: str, text: str) -> bool:
        """Send ``text`` with an explicit bot token (cross-bot payout pings)."""
        if not token or not chat_id or not text:
            return False
        fn = getattr(self, "direct_send_fn", None)
        if callable(fn):
            try:
                return bool(fn(token, str(chat_id), text))
            except Exception:  # noqa: BLE001
                log.warning("direct_send_fn failed", exc_info=True)
                return False
        try:
            from .alerts import send_telegram_text
            return send_telegram_text(token, chat_id, text)
        except Exception:  # noqa: BLE001
            log.warning("telegram ping failed", exc_info=True)
            return False

    def _clone_token_for_payout(self, data: dict) -> str:
        """Token of the clone that opened this payout (so settle pings there)."""
        registry = getattr(self.router, "subbots", None)
        bot_id = str((data or {}).get("bot_id") or "")
        if registry is not None:
            if bot_id:
                try:
                    bot = registry.find(bot_id)
                except Exception:  # noqa: BLE001
                    bot = None
                tok = getattr(bot, "bot_token", "") if bot is not None else ""
                if tok:
                    return tok
            owner = str((data or {}).get("owner_id") or "")
            if owner:
                try:
                    bots = list(registry.for_owner(owner) or [])
                except Exception:  # noqa: BLE001
                    bots = []
                for b in bots:
                    tok = getattr(b, "bot_token", "") or ""
                    if tok:
                        return tok
        return getattr(self.router, "clone_bot_token", "") or ""

    def _fg_store(self):
        """Unscoped store for FamGateway order mappings.

        Clone wallets are namespaced ``<bot>:<uid>``. The webhook/sweep live
        on the platform store and look up ``fg_order:<id>`` without a prefix,
        so clone payments must write those keys unscoped and tag
        ``fg_scope:<id>`` with the clone bot id so credit lands on the clone
        wallet.
        """
        plat = getattr(self.router, "platform_wallets", None)
        if plat is not None and callable(getattr(plat, "kv_get", None)):
            return plat
        return self._store_for_kv()

    def _qr_file_id(self) -> Optional[str]:
        store = self._store
        if store is None:
            return None
        get = getattr(store, "kv_get", None)
        return get("pay_qr_file_id") if callable(get) else None

    def _edit_paid_message(self, store, order_id: str, money) -> None:
        """Edit a customer's QR message to a success note after a credit.

        Reached by the customer's own 'Check status' / 'I've paid' tap (the
        webhook/sweep path uses the same helper via alerts.pay_message). Routes
        through the router's PaymentNotifier if wired; the credit is already
        done, so a missing message or notifier simply skips the edit.
        """
        notifier = getattr(self.router, "payment_notifier", None)
        if notifier is None:
            return
        try:
            from .alerts import pay_message
            pay_message(self._fg_store() or store, notifier, order_id, money)
        except Exception:  # noqa: BLE001 - the credit already happened
            pass

    def _mark_fg_dead(self, order_id: str, reason: str = "expired") -> None:
        """Stop the background sweep from polling a terminal QR."""
        store = self._fg_store()
        set_ = getattr(store, "kv_set", None) if store is not None else None
        if not callable(set_) or not order_id:
            return
        try:
            set_(f"fg_dead:{order_id}", reason or "expired")
        except Exception:  # noqa: BLE001
            pass

    def remember_fg_message(self, order_id: str, chat_id, message_id) -> None:
        """Record where a FamGateway QR message was sent so the webhook/sweep
        can edit it in place the moment payment is confirmed.

        ``chat_id`` / ``message_id`` let the payment notifier edit the exact
        message the customer is looking at -- turning it into a success note
        rather than leaving them to tap a button. Stored in the wallet kv table
        (``fg_msg:<order>``) like the order/amount mappings, so it survives a
        redeploy; missing or unparseable values simply skip the edit.
        """
        store = self._fg_store()
        set_ = getattr(store, "kv_set", None) if store is not None else None
        if not callable(set_):
            return
        try:
            set_(f"fg_msg:{order_id}", f"{chat_id}:{message_id}")
            token = getattr(self.router, "clone_bot_token", "") or ""
            if token:
                set_(f"fg_token:{order_id}", token)
        except Exception:  # noqa: BLE001 - an edit is a nicety, never fatal
            log.warning("could not persist fg_msg for %s", order_id)

    @staticmethod
    def _fg_order_id(reply) -> Optional[str]:
        """The FamGateway order id carried on a reply's buttons, if any."""
        for row in getattr(reply, "rows", ()) or ():
            # A lone (label, data) pair is a 1-button row; otherwise a sequence
            # of pairs. Tolerate both so a shape quirk never drops fg_msg.
            items = (row,) if (
                isinstance(row, (tuple, list)) and len(row) == 2
                and all(isinstance(v, str) for v in row)
            ) else row
            for item in items:
                if not (isinstance(item, (tuple, list)) and len(item) == 2):
                    continue
                data = item[1]
                if isinstance(data, str) and data.startswith("fg:"):
                    parts = data.split(":")
                    if len(parts) == 3 and parts[1] in ("pay", "check"):
                        return parts[2]
        return None

    # -- text entry ------------------------------------------------------
    def text(self, user_id: str, body: str) -> Reply:
        """One funnel for typed messages.

        /start and /help open the menu; /createbot and the rest of the
        command surface keep working verbatim for power users; anything
        else is either an in-progress /createbot answer (handled by the
        router) or gets the menu. A customer should never parse prose to
        guess what to type next.
        """
        body = (body or "").strip()
        low = body.lower()
        already = self._consume_known_before(user_id)
        start_cmd = (low.split()[0].split("@", 1)[0] if low else "")
        # Bind BEFORE touch_user and BEFORE the force-sub wall: a first
        # ``/start r_*`` must attach even if they still have to join the
        # channel, and an account that already used the bot must not.
        if start_cmd == "/start":
            self._try_bind_referral(user_id, body, existing=already)
        self._touch_user(user_id)
        # Owner kill-switch: non-owners are shut out of everything (the router's
        # _authorised also gates typed commands, but give a friendly message).
        closed = self._bot_closed_reply(user_id)
        if closed is not None:
            return closed
        # Force-sub wall: owner is exempt; everyone else must be in the channel.
        # The owner's force-sub wizard must still accept the channel they type.
        wizard_now = self._wizard.get(user_id) or {}
        setting_fs = (wizard_now.get("flow") == "admin"
                      and wizard_now.get("action") == "fs")
        if not setting_fs:
            gated = self._force_sub_gate(user_id)
            if gated is not None:
                return gated
        # Persistent bottom-menu taps arrive as plain text ("🛒 Buy Number").
        # Route them straight to the same screen their inline-tap twin opens.
        # The reply keyboard reaches us lowercased, so match case-insensitively.
        if low in REPLY_MENU_LABELS_LOW:
            # Reuse the inline-tap dispatcher so a menu tap and an inline tap
            # can never diverge (same authorisation, same screen, same layout).
            self._wizard.pop(user_id, None)
            return self.button(user_id, REPLY_MENU_LABELS_LOW[low])
        if low in ("/admin", "/owner", "/panel", "⚙️ admin panel", "admin panel",
                   "⚙ owner panel", "owner panel"):
            self._wizard.pop(user_id, None)
            return self.admin_panel(user_id)
        if start_cmd in ("/start", "/help") or low in ("/start", "/help"):
            self._wizard.pop(user_id, None)
            return self.main_menu(user_id)
        if low in ("/boost", "/smm", "social boost"):
            self._wizard.pop(user_id, None)
            return self.button(user_id, "sm")
        # "My numbers" as a typed command or phrase must go to the SAME screen
        # as the 🧾 My numbers button, not fall through to search (which returns
        # the menu and looks like "not working").
        if low in ("/numbers", "/my", "/my numbers", "/mynumbers", "my numbers",
                   "mynumbers", "numbers", "/history", "/my-numbers"):
            self._wizard.pop(user_id, None)
            return self.history_card(user_id)
        flow = self.router._createbot_flow  # pending-token funnel lives there
        if flow is not None and flow.pending(user_id) and not body.startswith("/"):
            return self.router.handle(user_id, body)
        wizard = self._wizard.get(user_id)
        if wizard and wizard.get("flow") == "smm" and not body.startswith("/"):
            from .smm_ui import handle_text as _smm_text
            return _smm_text(self, user_id, body)
        if wizard and not body.startswith("/"):
            return self._wizard_text(user_id, body)
        if body.startswith("/"):
            self._wizard.pop(user_id, None)
            return self.router.handle(user_id, body)
        if len(body) >= 2:
            # Plain text outside any wizard is a search: "zomato" should find
            # Zomato without digging through fifty pages.
            found = self.search(user_id, body)
            if found is not None:
                return found
        return self.main_menu(user_id)

    # -- browsing ---------------------------------------------------------
    _PAGE = 16  # services per shop page (8 rows of 2)

    def search(self, user_id: str, query: str, page: int = 0) -> Optional[Reply]:
        """Use the same inventory and pagination as the catalogue."""
        query = query.strip().lower()
        if not query:
            return None
        if len(query.encode("utf-8")) > 54:
            return Reply("Try a shorter service name.", rows=((("🛒 Browse", "l"),),))
        return self.services_grid(user_id, page=page, query=query)

    # -- the menu tree ---------------------------------------------------
    def main_menu(self, user_id: str) -> Reply:
        balance = self.router.balance_of(user_id)
        fav_slug = self.favourites(user_id)
        rows = [
            (("🛒 Buy a number", "l"),),
        ]
        if self.smm_enabled():
            rows.append((("📣 Social boost", "sm"),))
        if self.referral_enabled():
            rows.append((("👥 Invite & earn", "rf"),))
        rows += [
            ((f"💰 Balance: {balance}", "w"), ("🧾 My numbers", "o")),
            ((f"⭐ Favourites ({len(fav_slug)})", "fav"), ("❓ How it works", "h")),
            (("🆘 Support", "support"),),
        ]
        if self._can_createbot():
            rows.append(((_CLONE_LABEL, "cb"),))
        if self.router._is_owner(user_id):
            rows.append((("📊 Owner: profit & health", "a"),))
        count = len(self.catalog)
        banner = (
            "🛠 Maintenance in progress — buying is paused, everything else is open.\n\n"
            if self.maintenance_on() and not self.router._is_owner(user_id)
            else ""
        )
        return Reply(
            f"{banner}"
            "✳️ YC OTP Numbers\n\n"
            f"⚡ {count:,} services · 🇮🇳 real SIMs · 🛟 auto-refund if no OTP\n"
            f"💰 Your balance: {balance}\n\n"
            "Tap 🛒 Buy a number below, or just type the service name "
            "(e.g. `zomato`) to search.",
            rows=tuple(rows),
            persistent_menu=True,
        )

    def services_grid(
        self, user_id: str, category: Optional[str] = None, page: int = 0,
        *, query: str = "", quoted_only: bool = False,
    ) -> Reply:
        """Paginated tap-grid, price printed on each button.

        Every callback carries its full context (category + page), so a
        stale button can never double-charge: the price is re-quoted at
        confirm time, not trusted from an old screen. With a 1000+ service
        catalogue, pagination and search are the only honest navigation.
        """
        all_services = [
            s for s in self.catalog.services()
            if (category is None or s.category == category)
            and (not quoted_only or self.catalog.has_live_price(s.slug))
            and (not query or query in s.slug.lower() or query in s.name.lower())
        ]
        if not all_services:
            if query:
                return self.main_menu(user_id)
            return Reply(
                f"No services in {category or 'the catalogue'} right now.",
                ok=False,
                rows=((("🛒 Browse", "l"),),),
            )
        # A published price is not a guarantee that the order API supports
        # that service. Separate estimates from the actionable options.
        serve = getattr(self.router.engine.provider, "can_serve", None)
        unavailable = {s.slug for s in all_services if callable(serve) and not serve(s.slug)}
        if query:
            all_services.sort(key=lambda s: (
                query not in (s.slug.lower(), s.name.lower()), s.slug in unavailable,
            ))
        pages = max(1, (len(all_services) + self._PAGE - 1) // self._PAGE)
        page = max(0, min(page, pages - 1))
        window = all_services[page * self._PAGE: (page + 1) * self._PAGE]
        rows: list[tuple[tuple[str, str], ...]] = []
        def label(s):
            if s.slug in unavailable:
                if self.catalog.has_live_price(s.slug):
                    return f"⏸ {s.name} · ~{self.pricer.price(s).gross_price}"
                return f"⏸ {s.name} · Unavailable"
            return f"{_emoji(s.slug)} {s.name} · {self.pricer.price(s).gross_price}"

        for i in range(0, len(window), 2):
            rows.append(tuple((label(s), f"s:{s.slug}") for s in window[i:i + 2]))

        def page_data(index: int) -> str:
            if quoted_only:
                return f"feed:{index}"
            if query:
                return f"q:{index}:{query}"
            return f"c:{category}:{index}" if category else f"l:{index}"

        nav: list[tuple[str, str]] = []
        if page > 0:
            nav.append(("◀️ Prev", page_data(page - 1)))
        nav.append((f"{page + 1}/{pages}", "nop"))
        if page < pages - 1:
            nav.append(("Next ▶️", page_data(page + 1)))
        if pages > 1:
            rows.append(tuple(nav))
        if not quoted_only and not query and category is None and page == 0:
            quoted = sum(self.catalog.has_live_price(s.slug) for s in all_services)
            if quoted:
                rows.append(((f"📋 Latest provider prices ({quoted})", "feed:0"),))
            cats = sorted({s.category for s in self.catalog.services()})
            for i in range(0, len(cats), 4):
                rows.append(tuple(
                    (f"{_CATEGORY_EMOJI.get(c, '📦')} {c}", f"c:{c}")
                    for c in cats[i:i + 4]
                ))
        if query or category or quoted_only:
            rows.append((("🛒 All services", "l"), ("🏠 Menu", "m")))
        else:
            rows.append((("🏠 Menu", "m"),))
        title = "📋 Latest provider prices" if quoted_only else "🛒 All services"
        if query:
            title = f"🔍 “{query}”"
        elif category:
            title = f"{_CATEGORY_EMOJI.get(category, '📦')} {category.title()}"
        summary = f"{title} ({len(all_services)})"
        if unavailable:
            summary += f" · {len(unavailable)} unavailable"
            summary += "\n⏸ Unavailable to order. ~ marks an estimated price."
        return Reply(
            f"{summary}\n\nType a name to search or tap a service for details.",
            rows=tuple(rows),
        )

    def service_card(self, user_id: str, slug: str, page: int = 0) -> Reply:
        """Service screen = the server picker.

        The provider stocks every service from several SIM-bank servers --
        same app, different price/stock/success-quality. Customers see all
        of them (cheapest first, provider-recommended starred) and buy from
        the one they tapped; the charge is computed on THAT server's price.
        """
        if not self.catalog.has(slug):
            return Reply(
                "That service just left the catalogue. Here is the current list:",
                ok=False,
                rows=((("🛒 Browse", "l"),),),
            )
        cost = self.catalog.get(slug)
        balance = self.router.balance_of(user_id)
        options = self.catalog.servers_for(slug)

        serve = getattr(self.router.engine.provider, "can_serve", None)
        if callable(serve) and not serve(slug):
            if self.catalog.has_live_price(slug):
                return Reply(
                    f"{cost.name} · Estimated price {self.pricer.price(cost).gross_price}\n"
                    "The supplier lists a price, but availability is unconfirmed. "
                    "Ordering is disabled for this service.",
                    ok=False,
                    rows=((("📋 Latest prices", "feed:0"), ("🛒 All services", "l")),),
                )
            return Reply(
                f"😔 {cost.name} numbers are temporarily unavailable from our "
                "supplier — this one isn't listed as buyable, so you never pay "
                "for a number that can't arrive.",
                ok=False,
                rows=((("🛒 Browse services", "l"), ("🏠 Menu", "m")),),
            )

        advice = self.pricer.price(cost)

        if not options:
            # Flat catalogue (tests/dev): single buy button as before.
            short = advice.gross_price - balance
            warn = (
                f"\n\n⚠️ Your balance is {balance} — you'll need {short} more."
                if balance.paise < advice.gross_price.paise
                else f"\n\n💰 Your balance covers it ({balance})."
            )
            fav_label = "★ Remove from favourites" if self.is_favourite(user_id, slug) \
                else "⭐ Save to favourites"
            rows = (
                ((f"✅ Buy now · {advice.gross_price}", f"y:{slug}"),),
                ((fav_label, f"fvt:{slug}"),),
                (("◀️ Back to services", "l"), ("🏠 Menu", "m")),
            )
            return Reply(
                f"{_emoji(slug)} {cost.name}\n\n"
                f"Price: {advice.gross_price} (all-in, no hidden fees)\n"
                f"Country: 🇮🇳 India · Number yours for {_VALIDITY}\n"
                f"🛟 No OTP in ~5 min = automatic full refund.{warn}",
                rows=rows,
            )

        live = [o for o in options if o.stock > 0] or list(options)
        per = 8
        pages = max(1, (len(live) + per - 1) // per)
        page = max(0, min(page, pages - 1))
        window = live[page * per: (page + 1) * per]
        rows: list[tuple[tuple[str, str], ...]] = []
        for opt in window:
            opt_price = self.pricer.price(
                cost.with_overrides(list_price=opt.price)
            ).gross_price
            star = "⭐ " if opt.is_best else ""
            stock_txt = f"{opt.stock:,} left" if opt.stock else "restocking"
            rows.append((
                (f"{star}Server {opt.server_id} · {opt_price}", f"y:{slug}:{opt.server_id}"),
                ("📦 " + stock_txt, "nop"),
            ))
        if pages > 1:
            nav: list[tuple[str, str]] = []
            if page > 0:
                nav.append(("◀️ Prev", f"s:{slug}:{page - 1}"))
            nav.append((f"{page + 1}/{pages}", "nop"))
            if page < pages - 1:
                nav.append(("Next ▶️", f"s:{slug}:{page + 1}"))
            rows.append(tuple(nav))
        fav_label = "★ Remove from favourites" if self.is_favourite(user_id, slug) \
            else "⭐ Save to favourites"
        rows.append(((fav_label, f"fvt:{slug}"),))
        rows.append((("◀️ Back to services", "l"), ("🏠 Menu", "m")))

        cheapest = live[0]
        cheapest_price = self.pricer.price(
            cost.with_overrides(list_price=cheapest.price)
        ).gross_price
        short = cheapest_price - balance
        warn = (
            f"⚠️ Balance {balance} — top up {short} to buy."
            if balance.paise < cheapest_price.paise
            else f"💰 Your balance: {balance} ✅"
        )
        return Reply(
            f"{_emoji(slug)} {cost.name}\n"
            f"🇮🇳 India · {len(live)} server(s) live · from {cheapest_price}\n\n"
            "Pick a server — price shown is your final price:\n"
            "⭐ = provider's best-rated · 📦 = numbers in stock\n\n"
            f"🛟 No OTP in ~5 min = automatic full refund.\n{warn}",
            rows=tuple(rows),
        )

    def wallet_card(self, user_id: str) -> Reply:
        balance = self.router.balance_of(user_id)
        # Deliberately NO "cheapest service" / "you need ₹X" hint here: it
        # revealed internal pricing to the customer and assumed an amount to
        # top up. The balance screen just states the balance and offers actions.
        return Reply(
            f"💰 Your balance: {balance}\n\n"
            "Every successful top-up is credited here and never expires.\n"
            "Refunds land here automatically.",
            rows=(
                (("➕ Add money", "t"), ("🧾 Transaction history", "tx")),
                (("🛒 Buy a number", "l"),),
                (("🏠 Menu", "m"),),
            ),
        )

    _TX_PAGE = 8
    _TX_KIND = {
        "deposit": "Credits",
        "credit": "Credits",
        "admin": "Owner adjust",
        "purchase": "Number",
        "refund": "Refund",
        "boost": "Social boost",
        "boost_refund": "Boost refund",
        "debit": "Debit",
        "referral": "Referral",
    }

    @staticmethod
    def _signed_money(delta) -> str:
        paise = int(getattr(delta, "paise", delta) or 0)
        from ..money import Money as _M
        if paise > 0:
            return f"+{_M(paise)}"
        if paise < 0:
            return f"−{_M(-paise)}"
        return str(_M(0))

    def wallet_history(self, user_id: str, page: int = 0) -> Reply:
        """🧾 Transaction history: signed ledger of every credit and debit.

        Prefers the wallet_tx log (deposits, owner adjust, number buy/refund,
        social boost / refund). If that log is empty (pre-ledger balances),
        reconstructs from top-ups, OTP orders and social-boost orders.
        Pending screenshot top-ups always show. IST timestamps. Paginated.
        """
        balance = self.router.balance_of(user_id)
        store = self._store
        page = max(0, int(page or 0))
        lines = [f"🧾 *Transaction history*\n\n💰 Balance: {balance}\n"]
        rows: list[tuple[tuple[str, str], ...]] = []

        live = self._active_numbers(user_id)
        if live:
            lines.append("📱 Active purchase:")
            for a in live:
                mins = self._display_minutes_left(a)
                try:
                    name = self.catalog.get(a.slug).name if self.catalog.has(a.slug) else a.slug
                except Exception:  # noqa: BLE001
                    name = a.slug
                lines.append(f"  {name} · {a.gross} · ~{mins} min left")
                lines.append(f"  📱 {a.phone}" + (f" · OTP {a.otp}" if a.has_otp else ""))
                mode = "💰 New OTP" if a.has_otp else "💰 Check OTP"
                rows.append(((f"{mode}", f"{'nx:' if a.has_otp else 'co:'}{a.token}"),
                             ("♻️ Cancel", f"cx:{a.token}")))
            lines.append("")

        txs: list = []
        total = 0
        lister = getattr(store, "list_wallet_tx", None)
        if callable(lister):
            try:
                txs, total = lister(
                    user_id, limit=self._TX_PAGE, offset=page * self._TX_PAGE)
            except Exception:  # noqa: BLE001 - display only
                txs, total = [], 0

        if total:
            for tx in txs:
                kind = self._TX_KIND.get(tx.kind, (tx.kind or "Move").title())
                note = f" · {tx.note}" if tx.note else ""
                emoji = "🟢" if tx.delta.paise >= 0 else "🔴"
                lines.append(
                    f"{emoji} {self._signed_money(tx.delta)}  {kind}{note}\n"
                    f"     {format_ts(tx.ts)} · bal {tx.balance_after}"
                )
            pages = max(1, (int(total) + self._TX_PAGE - 1) // self._TX_PAGE)
            nav: list[tuple[str, str]] = []
            if page > 0:
                nav.append(("◀️ Prev", f"tx:{page - 1}"))
            nav.append((f"{page + 1}/{pages}", "nop"))
            if page < pages - 1:
                nav.append(("Next ▶️", f"tx:{page + 1}"))
            if pages > 1:
                rows.append(tuple(nav))
        else:
            entries = self._reconstruct_history(user_id)
            if entries:
                lines.append("📜 Everything:")
                start = page * self._TX_PAGE
                window = entries[start: start + self._TX_PAGE]
                for _ts, block in window:
                    lines.append(block)
                pages = max(1, (len(entries) + self._TX_PAGE - 1) // self._TX_PAGE)
                nav = []
                if page > 0:
                    nav.append(("◀️ Prev", f"tx:{page - 1}"))
                if pages > 1:
                    nav.append((f"{page + 1}/{pages}", "nop"))
                if page < pages - 1:
                    nav.append(("Next ▶️", f"tx:{page + 1}"))
                if nav:
                    rows.append(tuple(nav))
            else:
                lines.append("No transactions yet. Add money, buy a number or "
                             "a social boost to see them here.")

        pending_bits = self._pending_topup_lines(user_id)
        if pending_bits:
            lines.append("")
            lines.append("⏳ Open top-ups:")
            lines.extend(pending_bits)

        if live:
            rows.append((("🧾 My numbers", "o"),))
        rows.append((("➕ Add money", "t"), ("🛒 Buy a number", "l"), ("🏠 Menu", "m")))
        return Reply("\n".join(lines), rows=tuple(rows))

    def _pending_topup_lines(self, user_id: str) -> list[str]:
        store = self._store
        get_tups = getattr(store, "user_topups", None)
        out: list[str] = []
        if not callable(get_tups):
            return out
        try:
            for t in list(get_tups(user_id)):
                if t.status not in ("pending", "declined"):
                    continue
                badge = "⏳ Pending" if t.status == "pending" else "🔴 Declined"
                out.append(
                    f"  {badge} {t.amount} · top-up #{t.id}\n"
                    f"      {format_ts(t.created_ts)}"
                )
        except Exception:  # noqa: BLE001
            return []
        return out

    def _reconstruct_history(self, user_id: str) -> list[tuple[float, str]]:
        """Fallback ledger from top-ups / OTP orders / social boosts."""
        store = self._store
        entries: list[tuple[float, str]] = []
        get_tups = getattr(store, "user_topups", None)
        if callable(get_tups):
            try:
                for t in list(get_tups(user_id)):
                    badge = {"approved": "🟢 Credits", "pending": "⏳ Pending",
                             "declined": "🔴 Declined"}.get(t.status, "•")
                    signed = self._signed_money(t.amount) if t.status == "approved" \
                        else str(t.amount)
                    entries.append((
                        float(t.created_ts or 0),
                        f"  {badge} {signed} · top-up #{t.id}\n"
                        f"      {format_ts(t.created_ts)}",
                    ))
            except Exception:  # noqa: BLE001
                pass
        for o in self._recent_orders(user_id):
            if not hasattr(o, "success"):
                continue
            try:
                name = self.catalog.get(o.slug).name if self.catalog.has(o.slug) else o.slug
            except Exception:  # noqa: BLE001
                name = o.slug
            status = o.status or ("delivered" if o.success else "refunded")
            debit = self._signed_money(Money(-o.gross.paise))
            block = (f"  🔴 {debit}  Number · {name}\n"
                     f"      {format_ts(o.ts)}")
            if status != "delivered" and o.refunded.paise > 0:
                label = {"refunded": "Refund", "cancelled": "Refund",
                         "failed": "Refund"}.get(status, "Refund")
                block += (f"\n  🟢 {self._signed_money(o.refunded)}  {label} · {name}\n"
                          f"      {format_ts(o.ts)}")
            entries.append((float(o.ts or 0), block))
        smm_fn = getattr(store, "user_smm_orders", None)
        if callable(smm_fn):
            try:
                for o in list(smm_fn(user_id, limit=40)):
                    name = o.service_name or f"#{o.service_id}"
                    ts = float(getattr(o, "ts", 0) or 0)
                    debit = self._signed_money(Money(-o.charge.paise))
                    block = (f"  🔴 {debit}  Social boost · {name}\n"
                             f"      {format_ts(ts)}")
                    if o.refunded.paise > 0:
                        uts = float(getattr(o, "updated_ts", 0) or ts)
                        block += (
                            f"\n  🟢 {self._signed_money(o.refunded)}  Boost refund · {name}\n"
                            f"      {format_ts(uts)}"
                        )
                    entries.append((ts, block))
            except Exception:  # noqa: BLE001
                pass
        entries.sort(key=lambda e: -e[0])
        return entries

    # -- top-ups ----------------------------------------------------------
    # Flow: 💰 → ➕ Add money → pay by UPI → ✅ I've paid → amount →
    # screenshot → owner gets a ping + the screenshot with approve/decline.
    def topup_card(self, user_id: str) -> Reply:
        if self._store is None:
            return Reply(
                "Top-ups are not enabled on this deployment yet.\n"
                f"Message {self.support_contact or 'the bot owner'} to add money.",
                ok=False, rows=((("🏠 Menu", "m"),),),
            )
        if self._is_clone and not self.fg_enabled:
            return Reply(
                "➕ Add money\n\n"
                "Payments on this bot go through the platform's UPI. "
                "That's not set up yet — message the owner, or try again later.\n\n"
                "You cannot pay a clone owner directly.",
                ok=False,
                rows=((("◀️ Back", "w"), ("🏠 Menu", "m")),),
            )
        if self.fg_enabled:
            # Automated UPI top-up: no screenshot, no manual approval. The money
            # is verified live by FamGateway and credited in seconds.
            return Reply(
                "➕ Add money\n\n"
                "Tap 💳 and enter the amount to add (min ₹10). I'll generate a "
                "UPI payment QR and credit your wallet automatically the moment "
                "the money lands — no screenshots, no waiting for a human.\n\n"
                "⚡ Credited automatically within seconds of payment.",
                rows=(
                    (("💳 Choose amount", "t:amount"),),
                    (("◀️ Back", "w"), ("🏠 Menu", "m")),
                ),
            )
        payee = (
            f"UPI: `{self.pay_upi_id}`" if self.pay_upi_id
            else "UPI ID: not configured yet — ask the owner"
        )
        qr = self._qr_file_id()
        note = "" if qr else "\n\n(Owner hasn't uploaded a QR yet — pay to the UPI ID.)"
        return Reply(
            "➕ Add money\n\n"
            f"1️⃣ Pay any amount (min ₹10) to:\n   {payee}{note}\n\n"
            "2️⃣ Tap ✅ I've paid below and follow the steps.\n\n"
            "⚡ Credited after a quick owner verification (usually minutes).\n"
            "❌ Sending fake screenshots gets your account blocked.",
            rows=(
                (("✅ I've paid", "t:paid"),),
                (("◀️ Back", "w"), ("🏠 Menu", "m")),
            ),
            photo=qr,
        )

    def topup_amount_prompt(self, user_id: str) -> Reply:
        self._wizard[user_id] = {"flow": "topup", "step": "amount"}
        intro = (
            "💳 Enter the amount to add\n\n"
            "Reply with just the amount in ₹ — e.g. 200\n"
            "(minimum ₹10)"
        )
        if self.fg_enabled:
            intro = (
                "💳 How much would you like to add?\n\n"
                "Reply with just the amount in ₹ — e.g. 200\n"
                "(minimum ₹10). I'll generate a payment QR for that exact amount."
            )
        return Reply(intro, rows=((("✖️ Cancel", "w"),),))

    def _admin_input_prompt(self, user_id: str, action: str) -> Reply:
        """Start the collect-input wizard for an owner action."""
        if not self.router._is_owner(user_id):
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        prompt = {
            "credit": ("➕ ADD BALANCE TO A CUSTOMER",
                       "Send the user's Telegram id and the amount, e.g.\n"
                       "`123456789 250`"),
            "debit": ("↩️ DEDUCT FROM A CUSTOMER",
                      "Send the user's Telegram id and the amount, e.g.\n"
                      "`123456789 50`"),
            "ban": ("🚫 BAN / UNBAN A CUSTOMER",
                    "Send the user's Telegram id to toggle their access, e.g.\n"
                    "`123456789`"),
            "broadcast": ("📢 BROADCAST TO ALL CUSTOMERS",
                          "Send your announcement text, e.g.\n"
                          "`Big sale today on all numbers!`"),
            "finduser": ("🔍 FIND USER",
                         "Send the customer's Telegram user id, e.g.\n"
                         "`1234567890`\n\n"
                         "Opens their profile so you can tap 👤 Open Telegram."),
            "support": ("🆘 EDIT SUPPORT USERNAME",
                        "Send the support username customers see on the 🆘 "
                        "Support screen, e.g.\n`@your_support`\n"
                        f"(current: `{self.support_contact or 'not set'}`)"),
            "upi": ("💳 EDIT UPI ID",
                    "Send the UPI VPA customers pay into on the ➕ Add Money "
                    "screen, e.g.\n`yourname@okaxis`\n"
                    f"(current: `{self.pay_upi_id or 'not set'}`)"),
            "fg": ("💳 FAMGATEWAY API KEY",
                   "Send your FamGateway API key to turn on automatic UPI "
                   "top-ups. With a key set, ➕ Add Money creates a live QR "
                   "and credits the wallet automatically — no screenshots, "
                   "no manual approval.\n\n"
                   "Send `off` to disable and revert to the UPI + screenshot "
                   "flow.\n"
                   f"(current: {'set ✅' if self.famgateway_api_key else 'not set ❌'})"),
            "smmkey": ("📣 SOCIAL BOOST API KEY",
                       "Send the Casper SMM / PerfectPanel v2 API key. "
                       "This only wires Social boost — OTP, wallets, clones "
                       "and FamGateway stay as they are.\n\n"
                       "Send `off` to clear the override (an env key still "
                       "applies after restart).\n"
                       f"(current: {'set ✅' if self.smm_api_key else 'not set ❌'})"),
            "fs": ("📢 FORCE SUBSCRIBE CHANNEL",
                   "Send the channel customers must join:\n"
                   "• `@username` for a public channel\n"
                   "• or forward a post from the channel (best for private)\n"
                   "• or the numeric id `-100…`\n\n"
                   "Add THIS bot as an administrator in that channel first "
                   "so membership can be checked.\n\n"
                   "Send `off` to disable.\n"
                   f"(current: {self.force_sub_label()})"),
            "uc": ("📣 UPDATES CHANNEL",
                   "Send the channel where successful deposits, purchases "
                   "and withdrawals are posted:\n"
                   "• `@username` for a public channel\n"
                   "• or forward a post from the channel (best for private)\n"
                   "• or the numeric id `-100…`\n\n"
                   "Add THIS bot as an administrator with Post messages.\n\n"
                   "Send `off` to disable.\n"
                   f"(current: {self.updates_channel_label()})"),
            "refrate": ("👥 REFERRAL PERCENT",
                        "Send the percent of a friend's net spend the "
                        "referrer earns, e.g. `5` or `5%`.\n"
                        "Allowed: 1% to 10%. Default is 5%.\n"
                        f"(current: {self.referral_rate():.0%})"),
        }[action]
        self._wizard[user_id] = {"flow": "admin", "action": action, "step": "input"}
        return Reply(f"{prompt[0]}\n\n{prompt[1]}\n\nTap ✖️ Cancel to abort.",
                     rows=((("✖️ Cancel", "a"),),))

    def _wizard_text(self, user_id: str, body: str) -> Reply:
        wizard = self._wizard.get(user_id) or {}
        flow = wizard.get("flow")
        if flow == "admin" and wizard.get("step") == "input":
            action = wizard.get("action", "")
            if action == "credit":
                args = self._split_uid_amount(body)
                if args is None:
                    return Reply("Format: <user id> <amount> — e.g. `123456789 250`.",
                                 ok=False, rows=((("✖️ Cancel", "a"),),))
                return self.router.handle(user_id, f"/credit {args}")
            if action == "debit":
                args = self._split_uid_amount(body)
                if args is None:
                    return Reply("Format: <user id> <amount> — e.g. `123456789 50`.",
                                 ok=False, rows=((("✖️ Cancel", "a"),),))
                return self.router.handle(user_id, f"/debit {args}")
            if action == "ban":
                uid = body.strip().split()[0] if body.strip() else ""
                if not uid:
                    return Reply("Please send just the user's Telegram id.",
                                 ok=False, rows=((("✖️ Cancel", "a"),),))
                return self.router.handle(user_id, f"/ban {uid}")
            if action == "broadcast":
                text = body.strip()
                if not text:
                    return Reply("Please send the announcement text.",
                                 ok=False, rows=((("✖️ Cancel", "a"),),))
                return self.router.handle(user_id, f"/broadcast {text}")
            if action == "finduser":
                uid = (body.strip().split() or [""])[0].lstrip("@")
                if not uid or not uid.lstrip("-").isdigit():
                    return Reply(
                        "Send just the Telegram user id (digits), e.g. `1234567890`.",
                        ok=False, rows=((("✖️ Cancel", "a"),),),
                    )
                self._wizard.pop(user_id, None)
                return self.user_profile(user_id, uid)
            if action == "support":
                val = (body.strip() or "").lstrip("@")
                if not val:
                    return Reply("Please send the support username, e.g. `@your_support`.",
                                 ok=False, rows=((("✖️ Cancel", "a"),),))
                self._set_support_contact(val)
                return Reply(
                    f"✅ Support username set to @{val}.\n\n"
                    f"It's now shown on the 🆘 Support screen.",
                    ok=True, rows=((("🆘 Preview Support", "support"),),
                                   (("📊 Admin Panel", "a"),)),
                )
            if action == "upi":
                val = (body.strip() or "")
                if "@" not in val:
                    return Reply("Please send a valid UPI VPA, e.g. `yourname@okaxis`.",
                                 ok=False, rows=((("✖️ Cancel", "a"),),))
                self._set_pay_upi_id(val)
                return Reply(
                    f"✅ UPI ID set to `{val}`.\n\n"
                    f"It's now shown on the ➕ Add Money screen.",
                    ok=True, rows=((("💰 Preview Add Money", "t"),),
                                   (("📊 Admin Panel", "a"),)),
                )
            if action == "fg":
                val = (body.strip() or "")
                if val.lower() in ("off", "disable", "none", "clear", "-"):
                    self._set_famgateway_api_key("")
                    return Reply(
                        "✅ FamGateway disabled — ➕ Add Money now uses the "
                        "UPI + screenshot flow.",
                        ok=True, rows=((("📊 Admin Panel", "a"),),),
                    )
                if len(val) < 6:
                    return Reply(
                        "That doesn't look like a FamGateway API key "
                        "(keys are much longer). Send it again, or `off` to "
                        "disable — ✖️ Cancel to abort.",
                        ok=False, rows=((("✖️ Cancel", "a"),),),
                    )
                self._set_famgateway_api_key(val)
                return Reply(
                    "✅ FamGateway API key saved.\n\n"
                    "➕ Add Money now generates a live UPI QR and credits "
                    "automatically. Test it: Preview Add Money → 💳 Choose "
                    "amount.",
                    ok=True, rows=((("💰 Preview Add Money", "t"),),
                                   (("📊 Admin Panel", "a"),)),
                )
            if action == "smmkey":
                val = (body.strip() or "")
                if val.lower() in ("off", "disable", "none", "clear", "-"):
                    self._set_smm_api_key("")
                    return Reply(
                        "✅ Social boost API key override cleared. "
                        "OTP, wallets and FamGateway are unchanged.",
                        ok=True, rows=((("📊 Admin Panel", "a"),),),
                    )
                if len(val) < 8:
                    return Reply(
                        "That doesn't look like a panel API key "
                        "(keys are much longer). Send it again, or `off` to "
                        "clear — ✖️ Cancel to abort.",
                        ok=False, rows=((("✖️ Cancel", "a"),),),
                    )
                self._set_smm_api_key(val)
                wired = getattr(self.router, "smm_shop", None) is not None
                extra = (
                    " The shop is live. Turn 📣 Social boost on/off from "
                    "the owner panel when you want customers to see it."
                    if wired else
                    " Saved. If the shop didn't start this session, it will "
                    "on the next restart — OTP is unaffected."
                )
                return Reply(
                    "✅ Social boost API key saved." + extra,
                    ok=True, rows=((("📊 Admin Panel", "a"),),),
                )
            if action == "fs":
                return self._apply_force_sub_input(user_id, body)
            if action == "uc":
                return self._apply_updates_channel_input(user_id, body)
            if action == "refrate":
                from ..referral import parse_rate
                rate = parse_rate(body)
                if rate is None:
                    return Reply(
                        "Send a percent between 1 and 10, e.g. `5` or `5%`.",
                        ok=False, rows=((("✖️ Cancel", "a"),),),
                    )
                self._set_referral_rate(rate)
                self._wizard.pop(user_id, None)
                return Reply(
                    f"✅ Referral is now {rate:.0%} of net spend.",
                    rows=((("👥 Referral", "a:ref"),), (("◀️ Owner panel", "a"),)),
                )
            if action == "withdraw":
                return self._apply_withdraw(user_id, body)
            if action == "wdupi":
                return self._apply_payout_upi(user_id, body)
            if action == "wdamt":
                return self._apply_withdraw(user_id, body)
            self._wizard.pop(user_id, None)
            return self.main_menu(user_id)

        if wizard.get("flow") != "topup" or wizard.get("step") != "amount":
            self._wizard.pop(user_id, None)
            return self.main_menu(user_id)
        amount = self._parse_amount(body)
        if amount is None:
            return Reply(
                "That doesn't look like an amount. Numbers only — e.g. 200 "
                "(₹10 minimum, ₹1,00,000 maximum).\n\nTry again or tap ✖️ Cancel.",
                ok=False, rows=((("✖️ Cancel", "w"),),),
            )
        if self.fg_enabled:
            # Automated flow: create a live FamGateway order, then show the QR
            # and poll. No screenshot, no owner approval.
            return self._begin_fg_topup(user_id, amount)
        if self._is_clone:
            self._wizard.pop(user_id, None)
            return Reply(
                "Clone bots don't take screenshots. Payments go through "
                "the platform UPI, which isn't available right now.",
                ok=False, rows=((("🏠 Menu", "m"),),),
            )
        self._wizard[user_id] = {"flow": "topup", "step": "screenshot", "amount": amount.paise}
        return Reply(
            f"Amount noted: {amount}\n\n"
            "📸 Now send the payment screenshot as a photo — "
            "it goes straight to the owner with approve/decline buttons.",
            rows=((("✖️ Cancel", "w"),),),
        )

    def _begin_fg_topup(self, user_id: str, amount: Money) -> Reply:
        """Create a FamGateway order for ``amount`` and return the QR screen.

        The order is created lazily when the customer confirms, so a bad API
        key surfaces immediately ("check your FamGateway setting") rather than
        after they've paid into nothing. The actual order id is captured in the
        deferred job so polling can credit the wallet on success.
        """
        amount_dec = Decimal(amount.paise) / Decimal(100)

        def job(uid: str) -> Reply:
            client = self.fg_client
            if client is None:
                return Reply(
                    "FamGateway isn't configured right now. Try again shortly.",
                    ok=False, rows=((("🏠 Menu", "m"),),),
                )
            # Per-order webhook: FamGateway pushes the payment callback straight
            # to this bot so the wallet is credited automatically -- no dashboard
            # setup, no reliance on the customer tapping 🔄 Check status.
            webhook_url = ""
            if self.public_url:
                webhook_url = f"{self.public_url}/webhooks/famgateway"
            try:
                order = client.create_order(amount_dec, webhook_url=webhook_url)
            except Exception as exc:  # noqa: BLE001 - surface to the customer
                log.error("FamGateway create_order failed: %s", exc)
                return Reply(
                    "⚠️ Could not create your payment. Please try again in a "
                    "moment, or contact the owner.",
                    ok=False, rows=((("🏠 Menu", "m"),),),
                )
            if not order.order_id:
                return Reply(
                    "⚠️ The payment service returned no order. Please try again.",
                    ok=False, rows=((("🏠 Menu", "m"),),),
                )
            # Remember the order for this session so polling/taps can credit it.
            self._fg_orders[order.order_id] = (
                uid, amount_dec, order.payable_amount, self._now())
            # Also persist order->user+amount in the kv store so the async
            # FamGateway webhook can credit the right wallet even if the
            # process restarts between order creation and payment.
            store = self._fg_store()
            set_ = getattr(store, "kv_set", None) if store is not None else None
            if callable(set_):
                try:
                    set_(f"fg_order:{order.order_id}", uid)
                    set_(f"fg_amt:{order.order_id}", str(amount_dec))
                    scope = getattr(self.router, "clone_bot_id", "") or ""
                    if scope:
                        set_(f"fg_scope:{order.order_id}", scope)
                    token = getattr(self.router, "clone_bot_token", "") or ""
                    if token:
                        set_(f"fg_token:{order.order_id}", token)
                except Exception:  # noqa: BLE001 - webhook then does not credit
                    log.warning("could not persist FamGateway order %s", order.order_id)
            qr_hint = (
                f"💳 Add **{amount}** to your balance\n\n"
                f"Pay exactly **₹{order.payable_amount}** via any UPI app.\n\n"
                "📱 Scan the QR below with GPay / PhonePe / Paytm — or tap "
                "‘✅ I've paid’ after paying.\n\n"
                "⏳ Your balance updates automatically within seconds (usually "
                "under a minute) once the money lands.\n\n"
                f"🧾 Order: {order.order_id}"
            )
            return Reply(
                qr_hint,
                rows=((("✅ I've paid", f"fg:pay:{order.order_id}"),),
                      (("🔄 Check status", f"fg:check:{order.order_id}"),),
                      (("🏠 Menu", "m"),)),
                photo_url=order.qr_url,
            )

        self._wizard.pop(user_id, None)
        return Reply(
            "⏳ Creating your payment…\n\n"
            "One moment while I set up a payment QR for that amount.",
            deferred=job,
        )

    def _check_fg_topup(self, user_id: str, order_id: str) -> Reply:
        """Poll FamGateway for ``order_id`` and credit the wallet when paid.

        Runs off the event loop (deferred) so a few seconds of polling never
        blocks other customers. Idempotent: crediting uses the wallet's atomic
        ``adjust`` and records the order as credited so a double-check or a
        duplicate webhook can never add money twice.
        """
        # Resolve the order's user + amount. Prefer the persisted kv mapping
        # (survives a redeploy); the in-memory map is a fast path when present.
        store = self._fg_store() or self._store
        get_ = getattr(store, "kv_get", None) if store is not None else None
        stored = self._fg_orders.get(order_id)
        uid = amount_dec = None
        if stored is not None:
            uid, amount_dec, _payable, _created = stored
        elif callable(get_):
            kv_uid = get_(f"fg_order:{order_id}")
            kv_amt = get_(f"fg_amt:{order_id}")
            if kv_uid and kv_amt:
                try:
                    uid = kv_uid
                    amount_dec = Decimal(kv_amt)
                except Exception:  # noqa: BLE001
                    uid = None
        if uid is None or amount_dec is None:
            # Unknown order. If it was already credited say so rather than
            # telling them to pay again.
            if callable(get_) and get_(f"fg_credited:{order_id}"):
                return Reply(
                    "✅ That payment was already credited — no double charge.",
                    ok=True,
                    rows=((("💰 Balance", "w"),), (("🏠 Menu", "m"),)),
                )
            return Reply(
                "That payment isn't in this session (maybe the bot restarted). "
                "Please add money again to generate a fresh QR.",
                ok=False, rows=((("➕ Add money", "t"),),),
            )

        def job(caller: str) -> Reply:
            client = self.fg_client
            if client is None:
                return Reply(
                    "⚠️ FamGateway isn't configured right now.",
                    ok=False, rows=((("🏠 Menu", "m"),),),
                )
            if not self.router._is_owner(caller) and caller != uid:
                return Reply("That's not your payment.", ok=False)
            try:
                status = client.verify(order_id)
            except Exception as exc:  # noqa: BLE001
                log.error("FamGateway verify failed for %s: %s", order_id, exc)
                return Reply(
                    "⏳ Still checking… the most recent check didn't reach the "
                    "payment service. Tap 🔄 Check status again shortly.",
                    ok=False, rows=((("🔄 Check status", f"fg:check:{order_id}"),),
                                    (("🏠 Menu", "m"),)),
                )
            if not status.is_paid:
                prompt = (
                    "⏳ Payment not received yet.\n\n"
                    f"We also check automatically as soon as it lands — you can "
                    "just wait, or confirm again below. Order: "
                    f"`{order_id}`"
                )
                rows = ((("🔄 Check status", f"fg:check:{order_id}"),), (("🏠 Menu", "m"),))
                if status.state in {"expired", "not_found"}:
                    self._mark_fg_dead(order_id, status.state)
                    prompt = (
                        "⌛️ That payment QR expired.\n\n"
                        "If you already paid, message the owner with the UTR. "
                        "Otherwise tap ➕ Add money for a fresh QR."
                    )
                    rows = ((("➕ Add money", "t"),), (("🏠 Menu", "m"),))
                return Reply(prompt, ok=False, rows=rows)
            return self._credit_fg_order(uid, order_id, amount_dec)

        return Reply(
            "⏳ Checking your payment…", deferred=lambda uid_: job(uid),
        )

    def _credit_fg_order(self, uid: str, order_id: str, amount: Decimal) -> Reply:
        """Idempotently credit an order. Returns a success/failure Reply.

        Claims ``fg_credited:<order>`` *before* money moves, same lock as the
        webhook and sweep, so Check status cannot double-pay a live webhook.
        """
        store = self._fg_store() or self._store
        if store is None:
            return Reply("Wallet is offline right now.", ok=False)
        from ..wallets import claim_kv
        key = f"fg_credited:{order_id}"
        if not claim_kv(store, key):
            return Reply(
                "✅ Already credited — no double charge. Your balance is "
                f"{self.router.balance_of(uid)}.",
                ok=True, rows=((("💰 Balance", "w"), (("🏠 Menu", "m"),)),),
            )
        try:
            money = Money(int(amount * Decimal(100)))
            try:
                self.router.credit(uid, money, kind="deposit", note="FamPay")
            except TypeError:
                self.router.credit(uid, money)
            self._touch_user(uid)
            self._fg_orders.pop(order_id, None)
            # Edit the QR message the customer was looking at to a success note
            # so they SEE the credit instantly (same as the webhook/sweep path).
            self._edit_paid_message(store, order_id, money)
            try:
                from .alerts import deposit_update
                self._post_update(deposit_update(
                    money, method="FamPay Automatic",
                    bot=getattr(self.router, "platform_bot_username", "")))
            except Exception:  # noqa: BLE001
                pass
            return Reply(
                f"✅ Payment received! {money} added to your balance\n"
                f"({self.router.balance_of(uid)} now).\n\n"
                "Tap 🛒 and buy away.",
                ok=True,
                rows=((("🛒 Buy a number", "l"),), (("🏠 Menu", "m"),)),
            )
        except Exception as exc:  # noqa: BLE001
            log.error("FamGateway credit failed for %s: %s", order_id, exc)
            return Reply(
                "⚠️ We confirmed your payment but couldn't credit it yet. "
                "Please contact the owner — nothing was double-charged.",
                ok=False, rows=((("🏠 Menu", "m"),),),
            )

    @staticmethod
    def _split_uid_amount(text: str) -> Optional[str]:
        """\"123456789 250\" -> the two args for /credit|/debit, else None."""
        tokens = (text or "").strip().split()
        if len(tokens) == 2 and tokens[0].strip().lstrip("-").isdigit():
            return f"{tokens[0].strip()} {tokens[1].strip()}"
        return None

    @staticmethod
    def _parse_amount(text: str) -> Optional[Money]:
        raw = text.lower().replace("₹", "").replace("rs.", "").replace("rs", "")
        raw = raw.replace("inr", "").replace(",", "").strip()
        raw = raw.rstrip(".").strip()
        digits = raw.split(".", 1)[0]
        paise = ""
        if not digits.isdigit():
            return None
        rupees = int(digits)
        if "." in raw:
            frac = raw.split(".", 1)[1]
            if not (frac.isdigit() and len(frac) <= 2):
                return None
            paise = frac.ljust(2, "0")
        if not (10 <= rupees <= 100_000):
            return None
        return Money(rupees * 100 + (int(paise) if paise else 0))

    def photo(self, user_id: str, file_id: str) -> Reply:
        """A photo message arrives: payment screenshot, QR, or confusion."""
        self._consume_known_before(user_id)
        self._touch_user(user_id)
        closed = self._bot_closed_reply(user_id)
        if closed is not None:
            return closed
        gated = self._force_sub_gate(user_id)
        if gated is not None:
            return gated
        wizard = self._wizard.get(user_id) or {}
        flow, step = wizard.get("flow"), wizard.get("step")
        if flow == "topup" and step == "screenshot":
            if self._is_clone:
                self._wizard.pop(user_id, None)
                return Reply(
                    "Clone bots don't accept payment screenshots. "
                    "Use ➕ Add money for the platform UPI QR.",
                    ok=False, rows=((("💰 Balance", "w"), ("🏠 Menu", "m")),),
                )
            store = self._store
            if store is None:
                self._wizard.pop(user_id, None)
                return Reply("Top-ups are offline right now. Try later.", ok=False)
            amount = Money(int(wizard["amount"]))
            topup_id = store.create_topup(user_id, amount, photo_file_id=file_id)
            self._wizard.pop(user_id, None)
            owner = self.router.owner_id
            return Reply(
                f"✅ Payment of {amount} submitted (no. {topup_id}).\n\n"
                "The owner is verifying it — your balance updates automatically "
                "when approved. You'll get a message here either way.",
                rows=((("💰 My balance", "w"), ("🏠 Menu", "m")),),
                notify=((owner,
                         f"💳 New top-up #{topup_id}: {amount} from user {user_id}.\n"
                         "Screenshot follows. Review: 📊 panel → 🧾 Top-ups."),)
                if owner else (),
                forward_photo=bool(owner),
            )
        if flow == "qr" and self.router._is_owner(user_id):
            if self._store is not None:
                self._store.kv_set("pay_qr_file_id", file_id)
            self._wizard.pop(user_id, None)
            return Reply(
                "🖼 Payment QR saved — customers now see it on the Add Money screen.",
                rows=((("📊 Owner panel", "a"),),),
            )
        return Reply(
            "I got a photo, but no payment is in progress.\n"
            "If that was a payment screenshot: 💰 Balance → ➕ Add money first, "
            "then send it when asked.",
            ok=False, rows=((("💰 Balance", "w"), ("🏠 Menu", "m")),),
        )

    def history_card(self, user_id: str) -> Reply:
        """🧾 My numbers.

        A button-only list: every number / order is ONE status-tagged button
        (🟢 Active / ✅ Completed / 🔵 Cancelled / 🔵 Refunded) with no body
        text. Tapping a live number opens its detail (phone, OTP, Check OTP /
        Resend / Cancel); tapping a past order opens the full receipt.
        """
        rows: list[tuple[tuple[str, str], ...]] = []
        live = self._active_numbers(user_id)
        for a in live:
            try:
                name = self.catalog.get(a.slug).name if self.catalog.has(a.slug) else a.slug
            except Exception:  # noqa: BLE001 - never blank the whole screen
                name = a.slug
            mins = self._display_minutes_left(a)
            rows.append(((f"🟢 Active · {name} · {mins} min", f"oact:{a.token}"),))

        entries = self._recent_orders(user_id)
        if entries:
            for o in entries[:12]:
                if hasattr(o, "success"):  # persisted OrderRow
                    try:
                        name = self.catalog.get(o.slug).name if self.catalog.has(o.slug) else o.slug
                    except Exception:  # noqa: BLE001
                        name = o.slug
                    if o.status == "cancelled":
                        tag = "🔵 Cancelled"
                    elif o.status or o.success:
                        tag = "✅ Completed"
                    else:
                        tag = "🔵 Refunded"
                    rows.append(((f"{tag} · {name}", f"h:{o.id}"),))
                else:  # session-dict fallback (no wallet store)
                    ts, slug, ok, summary = o
                    try:
                        name = self.catalog.get(slug).name if self.catalog.has(slug) else slug
                    except Exception:  # noqa: BLE001
                        name = slug
                    tag = "✅ Completed" if ok else "🔵 Refunded"
                    oid = getattr(o, "id", None)
                    callback = f"osum:{slug}:{int(ts)}" if oid is None else f"h:{oid}"
                    rows.append(((f"{tag} · {name}", callback),))

        if not live and not entries:
            return Reply(
                "No numbers yet.\n\nTap 🛒 above to buy one and it appears here "
                "with its live status.",
                rows=((("🛒 Buy a number", "l"), ("🏠 Menu", "m")),),
            )

        rows.append((("🛒 Buy a number", "l"), ("🏠 Menu", "m")))
        return Reply("🧾 Your numbers:", rows=tuple(rows))

    def _active_detail(self, user_id: str, token: str) -> Reply:
        """One live number's detail: phone, OTP, time left, and its actions."""
        store = self._store
        get_active = getattr(store, "get_active", None)
        a = get_active(token) if callable(get_active) else None
        if a is None or str(getattr(a, "user_id", "")) != user_id:
            return self._badtap()
        try:
            name = self.catalog.get(a.slug).name if self.catalog.has(a.slug) else a.slug
        except Exception:  # noqa: BLE001
            name = a.slug
        mins = self._display_minutes_left(a)
        lines = [
            f"🟢 {name} — active",
            f"\n📱 {a.phone} · {a.gross} · {mins} min left",
        ]
        if a.has_otp:
            lines.append(f"\n🔑 OTP: `{a.otp}`")
        mode = ("💰 New OTP", f"nx:{a.token}") if a.has_otp \
            else ("💰 Check OTP", f"co:{a.token}")
        return Reply(
            "\n".join(lines),
            rows=((mode, ("🔁 Resend", f"rs:{a.token}"), ("♻️ Cancel", f"cx:{a.token}")),
                  (("🧾 My numbers", "o"), ("🏠 Menu", "m"))),
        )

    def _session_order_detail(self, user_id: str, slug: str) -> Reply:
        """Summary for an in-memory history entry (no wallet store available)."""
        for o in self._recent_orders(user_id):
            if (isinstance(o, tuple) and len(o) >= 3
                    and str(o[1]) == slug and o[0] is not None):
                ts, s, ok, summary = o[0], o[1], o[2], (o[3] if len(o) > 3 else "")
                return Reply(
                    f"{('✅ Completed' if ok else '🔵 Refunded')} · {s}\n\n"
                    f"🕒 {self._iso(ts)}\n\n{summary or 'No further detail.'}",
                    rows=((("🧾 My numbers", "o"), ("🏠 Menu", "m")),),
                )
        return self._badtap()

    def history_detail(self, user_id: str, order_id_s: str) -> Reply:
        """Full receipt for one past order (👁 Details)."""
        store = self._store
        get_one = getattr(store, "get_order", None)
        if not callable(get_one):
            return Reply("History detail is offline on this deployment.", ok=False,
                         rows=((("🧾 My numbers", "o"),),))
        try:
            oid = int(order_id_s)
        except ValueError:
            return self._badtap()
        o = get_one(oid, user_id=user_id)
        if o is None:
            return Reply("That order isn't visible to this account.", ok=False,
                         rows=((("🧾 My numbers", "o"),),))
        name = self.catalog.get(o.slug).name if self.catalog.has(o.slug) else o.slug
        status = o.status or ("delivered" if o.success else "refunded")
        when = self._iso(o.ts)
        lines = [
            f"🧾 {name} — receipt #{o.id}",
            f"\n🕒 {when}",
            f"\n📊 Status: {status}",
            f"\n📱 Number: {o.phone or '—'}",
        ]
        if o.otp:
            lines.append(f"🔑 OTP: `{o.otp}`")
        lines.append(f"\n💵 Charged: {o.gross}")
        if o.refunded.paise > 0:
            lines.append(f"↩️ Refunded: {o.refunded}")
            lines.append(f"     net paid: {o.gross - o.refunded}")
        if o.spent.paise > 0:
            lines.append(f"🧾 Provider cost: {o.spent}")
        lines.append(f"💰 Balance after: {o.balance_after}")
        if o.reason:
            lines.append(f"\nℹ️ {o.reason}")
        return Reply("\n".join(lines),
                     rows=((("🛒 Buy again", "l"), ("🧾 My numbers", "o")),
                           (("🏠 Menu", "m"),)))

    def _recent_orders(self, user_id: str):
        store = self._store
        get_orders = getattr(store, "recent_orders", None)
        if callable(get_orders):
            try:
                return list(get_orders(user_id=user_id, limit=12))
            except Exception:  # noqa: BLE001
                return []
        return self._history.get(user_id, [])

    @staticmethod
    def _iso(ts: float) -> str:
        """Render a timestamp as IST (Asia/Kolkata), the bot's timezone."""
        return format_ts(ts)

    def _active_numbers(self, user_id: str) -> list:
        store = self._store
        fn = getattr(store, "active_numbers", None)
        if not callable(fn):
            return []
        try:
            return list(fn(user_id=user_id))
        except Exception:  # noqa: BLE001 - display only
            return []

    def _display_minutes_left(self, active) -> int:
        """Whole minutes remaining, clamped to the platform validity window.

        ``active.seconds_left`` derives from a persisted ``valid_until``. A
        stale or provider-skewed row (e.g. ``valid_until`` written ~100 minutes
        out) would otherwise make "My numbers" claim the customer owns the
        number far longer than reality. Clamp to the platform window so the UI
        never over-promises; the number is nonetheless expired correctly if the
        provider lets it live longer.
        """
        try:
            seconds = max(0.0, min(float(active.seconds_left), _VALIDITY_SECONDS))
        except Exception:  # noqa: BLE001 - display only
            seconds = 0.0
        return max(1, int(round(seconds / 60)))

    def admin_panel(self, user_id: str) -> Reply:
        if not self.router._is_owner(user_id):
            # Cached Telegram keyboards stick until a NEW ReplyKeyboardMarkup
            # is sent. Returning the public main menu (persistent_menu=True)
            # replaces the leftover "⚙️ Admin Panel" key for this customer.
            menu = self.main_menu(user_id)
            return replace(menu, text="Owner only.\n\n" + menu.text, ok=False)
        if self._is_clone:
            return self._clone_admin_panel(user_id)
        status = self.router.engine.status()
        pnl = status["pnl"]
        fg_state = (
            "ON ✅ (auto-credited)"
            if self.fg_enabled else
            "OFF — using UPI+screenshot"
        )
        fs = self._float_stats()
        users = int(fs["users"]) if fs and fs.get("users") is not None else 0
        float_held = fs["float"] if fs and fs.get("float") is not None else Money.zero()
        cbt = self.createbot_enabled()
        cbt_line = (
            f"🤖 Clone-bot ({'on' if cbt else 'off'})"
            if self.router.subbots is not None else
            "🤖 Clone-bot (not enabled here)"
        )
        from ..reseller import pending_withdrawals
        wd_store = self._fg_store()
        n_wd = len(pending_withdrawals(wd_store)) if wd_store is not None else 0
        n_clones = n_live = 0
        if self.router.subbots is not None:
            try:
                n_clones = int(self.router.subbots.count())
            except Exception:  # noqa: BLE001
                n_clones = 0
            mgr = getattr(self.router, "subbot_manager", None)
            if mgr is not None:
                try:
                    n_live = len(set(mgr.running() or []))
                except Exception:  # noqa: BLE001
                    n_live = 0
        clones_line = (
            f"🤖 Clones: {n_live} live / {n_clones} total\n"
            if self.router.subbots is not None else ""
        )
        payouts_row = ((f"💸 Clone payouts ({n_wd})", "a:wd"),)
        if self.router.subbots is not None:
            payouts_row = (
                (f"💸 Clone payouts ({n_wd})", "a:wd"),
                (f"🤖 Clone bots ({n_clones})", "a:cl"),
            )
        smm_usd = ""
        smm_shop = getattr(self.router, "smm_shop", None)
        if smm_shop is not None:
            usd = getattr(smm_shop, "last_usd", None)
            if usd is not None:
                smm_usd = f"📣 Social boost USD: ${usd}\n"
        if smm_shop is not None:
            smm_line = f"📣 Social boost: {'on' if self.smm_enabled() else 'off'}"
        else:
            smm_line = "📣 Social boost: not configured"
        smm_row = ((("🔑 SMM API key", "ax:smmkey"),),)
        if smm_shop is not None:
            smm_row = ((("📣 Social boost on/off", "a:smm"),
                        ("🔑 SMM API key", "ax:smmkey")),)
        return Reply(
            "📊 Owner panel\n\n"
            f"🏦 Provider wallet: {status['provider_wallet']}\n"
            f"{smm_usd}"
            f"📒 Ledger wallet:    {status['ledger_wallet']}\n"
            f"💹 Revenue: {pnl['revenue']} · Costs: {pnl['cogs']}\n"
            f"📈 Net profit: {pnl['net_profit']}\n"
            f"👥 Total users: {users}\n"
            f"💰 Customer float held: {float_held}\n"
            f"💸 Clone payouts waiting: {n_wd}\n"
            f"{clones_line}"
            f"📒 Top-up mode: {fg_state}\n"
            f"🛠 Maintenance: {'🟢 ON — buying paused for customers' if self.maintenance_on() else '⚪ off'}\n"
            f"🔓 Users may use bot: {'on' if self.bot_enabled() else 'off'}\n"
            f"📢 Force sub: {self.force_sub_label()}\n"
            f"📣 Updates channel: {self.updates_channel_label()}\n"
            f"📣 Auto-post: {'on' if self.updates_auto_on() else 'off'}\n"
            f"👥 Referral: {self.referral_label()}\n"
            f"{cbt_line}\n"
            f"{smm_line}\n\n"
            "Full P&L: /report · Health: /status",
            rows=(
                ((f"👥 All users ({users})", "ax:users"), ("🔍 Find user", "ax:finduser")),
                (("🚫 Ban/Unban", "ax:ban"),),
                (("🔓 Users may use bot", "a:on"), ("🤖 Clone-bot on/off", "a:cb")),
                *smm_row,
                (("📢 Force sub", "a:fs"), ("📣 Updates channel", "a:uc")),
                ((f"📣 Auto-post {'on' if self.updates_auto_on() else 'off'}", "a:upost"),),
                ((f"👥 Referral {'on' if self.referral_enabled() else 'off'}", "a:ref"),),
                (("📊 Metrics", "ax:metrics"),),
                payouts_row,
                (("📦 Orders & per-order profit", "a:o"),),
                (("💳 Add balance", "ax:credit"), ("↩️ Deduct", "ax:debit")),
                (("📢 Broadcast", "ax:broadcast"),),
                (("🛠 Toggle maintenance", "a:mm"),),
                (("🕳 Sunk cost", "ax:sunkcost"), ("🏦 Provider", "ax:provider")),
                (("🆘 Support username", "ax:support"), ("💳 FamGateway", "ax:fg")),
                (("🏠 Menu", "m"),),
            ),
        )

    _CLONES_PAGE = 6

    def clones_screen(self, user_id: str, page: int = 0) -> Reply:
        """Platform owner: every clone with owner, extra %, live stats."""
        if not self.router._is_owner(user_id) or self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        registry = getattr(self.router, "subbots", None)
        if registry is None:
            return Reply(
                "Clone-bots aren't enabled on this deployment.",
                ok=False, rows=((("◀️ Owner panel", "a"),),),
            )
        try:
            from ..whitelabel import prune_router_clones
            prune_router_clones(self.router)
        except Exception:  # noqa: BLE001 - listing still works
            pass
        lister = getattr(registry, "all_bots", None) or getattr(registry, "all_active", None)
        try:
            bots = list(lister()) if callable(lister) else []
        except Exception:  # noqa: BLE001
            bots = []
        if not bots:
            return Reply(
                "🤖 Clone bots\n\nNone yet. When a customer creates one from "
                "🤖 Run your own bot, it shows up here with owner and live stats.",
                rows=((("◀️ Owner panel", "a"),),),
            )
        running: set[str] = set()
        errors: dict[str, str] = {}
        manager = getattr(self.router, "subbot_manager", None)
        if manager is not None:
            try:
                running = set(getattr(manager, "running", lambda: [])())
                errors = dict(getattr(manager, "errors", lambda: {})())
            except Exception:  # noqa: BLE001
                running, errors = set(), {}
        per = self._CLONES_PAGE
        pages = max(1, (len(bots) + per - 1) // per)
        page = max(0, min(int(page or 0), pages - 1))
        window = bots[page * per: (page + 1) * per]
        lines = [f"🤖 Clone bots ({len(bots)}) · page {page + 1}/{pages}\n"]
        rows: list[tuple[tuple[str, str], ...]] = []
        store = self._fg_store() or self._store
        from ..reseller import earnings_balance
        for b in window:
            extra = getattr(b, "reseller_rate", 0) or 0
            extra_s = f"{(extra * 100):.0f}%"
            if b.active and b.id in running:
                mark, state = "🟢", "live"
            elif b.active:
                mark, state = "🔴", "not polling"
            else:
                mark, state = "⚪", "stopped"
            err = errors.get(b.id)
            # A live poller may still carry a stale crash string from the
            # last restart (NameError while we fixed the import). Don't show
            # it as if the clone is broken.
            if err and b.id not in running:
                state += f" — {err}"
            users_n = None
            float_held = None
            fn = getattr(store, "float_stats", None) if store is not None else None
            if callable(fn):
                try:
                    st = fn(scope=b.id)
                    users_n = int(st.get("users") or 0)
                    float_held = st.get("float")
                except TypeError:
                    pass
                except Exception:  # noqa: BLE001
                    pass
            earn = (
                earnings_balance(store, b.owner_id)
                if store is not None else Money.zero()
            )
            created = (getattr(b, "created_at", None) or "")[:10]
            user_bit = f"{users_n} users" if users_n is not None else "users n/a"
            float_bit = f" · float {float_held}" if float_held is not None else ""
            handle = self._ensure_clone_username(b)
            shown = f"@{handle}" if handle else f"`{b.id}`"
            lines.append(
                f"{mark} {shown} · extra {extra_s}\n"
                f"   owner `{b.owner_id}` · {user_bit}{float_bit}\n"
                f"   {state} · {created} · earnings {earn}"
            )
            row: list[tuple[str, str]] = [
                (f"👁 {handle or b.id[:8]}", f"a:cld:{b.id}"),
                ("🗑 Delete", f"a:clx:{b.id}"),
            ]
            open_bot = self._tg_profile_url("", handle)
            if open_bot:
                row.append(("🤖 Open", open_bot))
            rows.append(tuple(row))
        nav: list[tuple[str, str]] = []
        if page > 0:
            nav.append(("◀️ Prev", f"a:cl:{page - 1}"))
        if page < pages - 1:
            nav.append(("Next ▶️", f"a:cl:{page + 1}"))
        if nav:
            rows.append(tuple(nav))
        rows.append((("◀️ Owner panel", "a"),))
        return Reply("\n".join(lines), rows=tuple(rows))

    def clone_detail(self, user_id: str, bot_id: str) -> Reply:
        """One clone's full card for the platform owner."""
        if not self.router._is_owner(user_id) or self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        registry = getattr(self.router, "subbots", None)
        bot = registry.find(bot_id) if registry is not None else None
        if bot is None:
            return Reply(
                "No clone with that id.",
                ok=False, rows=((("◀️ Clone bots", "a:cl"),),),
            )
        running: set[str] = set()
        errors: dict[str, str] = {}
        manager = getattr(self.router, "subbot_manager", None)
        if manager is not None:
            try:
                running = set(getattr(manager, "running", lambda: [])())
                errors = dict(getattr(manager, "errors", lambda: {})())
            except Exception:  # noqa: BLE001
                running, errors = set(), {}
        extra = getattr(bot, "reseller_rate", 0) or 0
        extra_s = f"{(extra * 100):.0f}%"
        if bot.active and bot.id in running:
            mark, state = "🟢", "live & polling"
        elif bot.active:
            mark, state = "🔴", "saved but not polling"
        else:
            mark, state = "⚪", "stopped"
        err = errors.get(bot.id)
        if err and bot.id not in running:
            state += f" — {err}"
        store = self._fg_store() or self._store
        from ..reseller import earnings_balance
        users_n, float_held = "n/a", "n/a"
        fn = getattr(store, "float_stats", None) if store is not None else None
        if callable(fn):
            try:
                st = fn(scope=bot.id)
                users_n = str(int(st.get("users") or 0))
                float_held = str(st.get("float") or Money.zero())
            except Exception:  # noqa: BLE001
                pass
        earn = (
            earnings_balance(store, bot.owner_id)
            if store is not None else Money.zero()
        )
        mode = (
            "platform numbers"
            if getattr(bot.mode, "value", "") == "platform_api"
            else "own API"
        )
        crows: list[tuple[tuple[str, str], ...]] = []
        handle = self._ensure_clone_username(bot)
        open_bot = self._tg_profile_url("", handle)
        if open_bot:
            crows.append((("🤖 Open clone", open_bot),))
        owner_url = self._tg_profile_url(bot.owner_id)
        if owner_url:
            crows.append((("👤 Open owner", owner_url),))
        crows.append((
            ("🔄 Restart", f"a:clr:{bot.id}"),
            ("🗑 Delete", f"a:clx:{bot.id}"),
        ))
        crows.append((("◀️ Clone bots", "a:cl"), ("◀️ Owner panel", "a")))
        title = f"@{handle}" if handle else f"`{bot.id}`"
        handle_line = f"Bot: @{handle}\n" if handle else ""
        return Reply(
            f"🤖 Clone {title}\n"
            f"`{bot.id}`\n\n"
            f"{handle_line}"
            f"Owner: `{bot.owner_id}`\n"
            f"Extra: {extra_s} (we keep 5% of that extra)\n"
            f"Status: {mark} {state}\n"
            f"Customers: {users_n} · float {float_held}\n"
            f"Owner earnings: {earn}\n"
            f"Created: {bot.created_at}\n"
            f"Mode: {mode}",
            rows=tuple(crows),
        )

    def clone_restart(self, user_id: str, bot_id: str) -> Reply:
        """Platform owner: restart a clone poller."""
        if not self.router._is_owner(user_id) or self._is_clone:
            return Reply("Owner only.", ok=False)
        registry = getattr(self.router, "subbots", None)
        bot = registry.find(bot_id) if registry is not None else None
        if bot is None:
            return Reply(
                "No clone with that id.",
                ok=False, rows=((("◀️ Clone bots", "a:cl"),),),
            )
        mgr = getattr(self.router, "subbot_manager", None)
        ok = False
        if mgr is not None:
            restart = getattr(mgr, "restart", None)
            start = getattr(mgr, "start", None)
            try:
                if callable(restart):
                    try:
                        ok = bool(restart(bot.id, timeout=2.0))
                    except TypeError:
                        ok = bool(restart(bot.id))
                elif callable(start):
                    ok = bool(start(bot.id))
            except Exception:  # noqa: BLE001
                log.exception("owner restart clone %s", bot.id)
                ok = False
            try:
                if bot.id in set(getattr(mgr, "running", lambda: [])()):
                    ok = True
            except Exception:  # noqa: BLE001
                pass
        detail = self.clone_detail(user_id, bot.id)
        if mgr is None:
            head = (
                f"Saved `{bot.id}`. On the live bot, Restart starts it "
                "immediately.\n\n"
            )
            return Reply(head + detail.text, rows=detail.rows)
        if ok:
            head = f"🟢 Restarted `{bot.id}`.\n\n"
        else:
            err = ""
            try:
                err = (mgr.errors() or {}).get(bot.id, "")
            except Exception:  # noqa: BLE001
                err = ""
            head = (
                f"🔴 Could not start `{bot.id}`"
                + (f" — {err}" if err else "")
                + ".\n\n"
            )
        return Reply(head + detail.text, ok=ok, rows=detail.rows)

    def clone_confirm_delete(self, user_id: str, bot_id: str) -> Reply:
        """Platform owner: confirm deleting a clone."""
        if not self.router._is_owner(user_id) or self._is_clone:
            return Reply("Owner only.", ok=False)
        registry = getattr(self.router, "subbots", None)
        bot = registry.find(bot_id) if registry is not None else None
        if bot is None:
            return Reply(
                "No clone with that id.",
                ok=False, rows=((("◀️ Clone bots", "a:cl"),),),
            )
        handle = self._ensure_clone_username(bot)
        shown = f"@{handle}" if handle else f"`{bot.id}`"
        return Reply(
            f"Delete clone {shown}?\n"
            f"`{bot.id}` · owner `{bot.owner_id}`\n\n"
            "It will stop immediately and leave the Clone bots list. "
            "This cannot be undone.",
            rows=(
                (("🗑 Yes, delete", f"a:clok:{bot.id}"),
                 ("✖️ Back", f"a:cld:{bot.id}")),
            ),
        )

    def clone_delete(self, user_id: str, bot_id: str) -> Reply:
        """Platform owner: stop a clone poller and drop it from the registry."""
        if not self.router._is_owner(user_id) or self._is_clone:
            return Reply("Owner only.", ok=False)
        registry = getattr(self.router, "subbots", None)
        bot = registry.find(bot_id) if registry is not None else None
        if bot is None:
            return Reply(
                "No clone with that id.",
                ok=False, rows=((("◀️ Clone bots", "a:cl"),),),
            )
        handle = self._ensure_clone_username(bot)
        shown = f"@{handle}" if handle else f"`{bot.id}`"
        mgr = getattr(self.router, "subbot_manager", None)
        if mgr is not None:
            stop = getattr(mgr, "stop", None)
            if callable(stop):
                try:
                    try:
                        stop(bot.id, timeout=2.0)
                    except TypeError:
                        stop(bot.id)
                except Exception:  # noqa: BLE001
                    log.exception("stop clone %s", bot.id)
        try:
            registry.delete(bot.id)
        except Exception as exc:  # noqa: BLE001
            return Reply(
                f"Could not delete {shown}: {exc}",
                ok=False, rows=((("◀️ Clone bots", "a:cl"),),),
            )
        listing = self.clones_screen(user_id, 0)
        return Reply(
            f"🗑 Deleted clone {shown}.\n\n" + listing.text,
            rows=listing.rows,
        )

    def _clone_admin_panel(self, user_id: str) -> Reply:
        """Clone-owner admin: no money rails, no clone on/off, no FamGateway."""
        from ..reseller import earnings_balance, payout_upi
        extra = getattr(self.router, "reseller_rate", 0) or 0
        extra_pct = f"{(extra * 100):.0f}%"
        store = getattr(self.router, "platform_wallets", None) or self._store
        earn = earnings_balance(store, user_id) if store is not None else Money.zero()
        upi = payout_upi(store, user_id) if store is not None else ""
        upi_line = (
            f"🏦 Payout UPI: `{upi}`\n"
            if upi else
            "🏦 Payout UPI: not set — add it on 💸 Withdraw\n"
        )
        fs = self._float_stats()
        users = int(fs["users"]) if fs and fs.get("users") is not None else 0
        return Reply(
            "📊 Your clone panel\n\n"
            f"📈 Extra on our prices: {extra_pct} (locked)\n"
            f"💸 Withdrawable earnings: {earn}\n"
            f"{upi_line}"
            "We keep 5% of your extra; you keep 95% — credited when a "
            "customer gets their OTP.\n"
            "Customers pay through our UPI. You cannot add a QR, UPI id, "
            "or your own YC OTP API.\n\n"
            f"👥 Your customers: {users}\n"
            f"🛠 Maintenance: {'🟢 ON' if self.maintenance_on() else '⚪ off'}\n"
            f"📢 Force sub: {self.force_sub_label()}",
            rows=(
                ((f"💸 Withdraw ({earn})", "ax:withdraw"),),
                ((f"👥 All users ({users})", "ax:users"), ("🔍 Find user", "ax:finduser")),
                (("🚫 Ban/Unban", "ax:ban"),),
                (("📢 Force sub", "a:fs"),),
                (("📦 Orders", "a:o"), ("📢 Broadcast", "ax:broadcast")),
                (("🛠 Toggle maintenance", "a:mm"), ("🆘 Support username", "ax:support")),
                (("🏠 Menu", "m"),),
            ),
        )

    def withdraw_prompt(self, user_id: str) -> Reply:
        """Clone owner: payout hub — saved UPI + one-tap withdraw."""
        if not self.router._is_owner(user_id) or not self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        from ..reseller import earnings_balance, payout_upi, withdrawals_for
        store = getattr(self.router, "platform_wallets", None) or self._store
        earn = earnings_balance(store, user_id) if store is not None else Money.zero()
        upi = payout_upi(store, user_id) if store is not None else ""
        # Typed `500 name@okaxis` still works from this screen.
        self._wizard[user_id] = {"flow": "admin", "action": "withdraw", "step": "input"}
        history = withdrawals_for(store, user_id, limit=4) if store is not None else []
        hist_lines = []
        for w in history:
            amt = Money(int(w.get("amount_paise") or 0))
            st = str(w.get("status") or "pending")
            badge = {"pending": "⏳", "paid": "✅", "declined": "❌"}.get(st, "•")
            hist_lines.append(f"{badge} {amt} · {st} · `{w.get('upi')}`")
        hist = ("\n\nRecent requests:\n" + "\n".join(hist_lines)) if hist_lines else ""
        rows: list[tuple[tuple[str, str], ...]] = []
        if not upi:
            text = (
                f"💸 Withdraw earnings\n\n"
                f"Available: {earn}\n"
                "Payout UPI: not set\n\n"
                "Add your UPI id once. After that, tap Withdraw and the "
                "request is submitted instantly — we'll message you here "
                "when it's paid."
                f"{hist}"
            )
            rows.append((("🏦 Add UPI ID", "ax:wdupi"),))
        else:
            text = (
                f"💸 Withdraw earnings\n\n"
                f"Available: {earn}\n"
                f"Payout UPI: `{upi}`\n\n"
                "Tap Withdraw now to submit a request instantly. "
                "We'll pay this UPI and message you here when it's done."
                f"{hist}"
            )
            if earn.paise > 0:
                rows.append(((f"💸 Withdraw {earn} now", "ax:wdall"),))
                rows.append((("✏️ Different amount", "ax:wdamt"),))
            rows.append((("🏦 Change UPI ID", "ax:wdupi"),))
        rows.append((("◀️ Clone panel", "a"),))
        return Reply(text, rows=tuple(rows))

    def payout_upi_prompt(self, user_id: str) -> Reply:
        """Clone owner: save / change the payout UPI id."""
        if not self.router._is_owner(user_id) or not self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        from ..reseller import payout_upi
        store = getattr(self.router, "platform_wallets", None) or self._store
        current = payout_upi(store, user_id) if store is not None else ""
        self._wizard[user_id] = {"flow": "admin", "action": "wdupi", "step": "input"}
        cur = f"`{current}`" if current else "not set"
        return Reply(
            "🏦 Payout UPI ID\n\n"
            f"Current: {cur}\n\n"
            "Send your UPI id, e.g.\n"
            "`name@okaxis`  or  `9876543210@ybl`\n\n"
            "We'll pay withdrawals to this id. You can change it any time.",
            rows=((("✖️ Cancel", "ax:withdraw"),),),
        )

    def withdraw_amount_prompt(self, user_id: str) -> Reply:
        """Clone owner: type an amount; saved UPI is used."""
        if not self.router._is_owner(user_id) or not self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        from ..reseller import earnings_balance, payout_upi
        store = getattr(self.router, "platform_wallets", None) or self._store
        earn = earnings_balance(store, user_id) if store is not None else Money.zero()
        upi = payout_upi(store, user_id) if store is not None else ""
        if not upi:
            return self.payout_upi_prompt(user_id)
        self._wizard[user_id] = {"flow": "admin", "action": "wdamt", "step": "input"}
        return Reply(
            f"💸 Withdraw amount\n\n"
            f"Available: {earn}\n"
            f"Pays to: `{upi}`\n\n"
            "Send just the amount in ₹ — e.g. `500`",
            rows=((("✖️ Cancel", "ax:withdraw"),),),
        )

    def _withdraw_all_now(self, user_id: str) -> Reply:
        """One tap: freeze the full earnings balance and confirm instantly."""
        if not self.router._is_owner(user_id) or not self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        from ..reseller import earnings_balance, payout_upi
        store = getattr(self.router, "platform_wallets", None) or self._store
        if store is None:
            return Reply("Earnings store is offline.", ok=False,
                         rows=((("◀️ Back", "a"),),))
        upi = payout_upi(store, user_id)
        if not upi:
            return self.payout_upi_prompt(user_id)
        earn = earnings_balance(store, user_id)
        if earn.paise <= 0:
            return Reply(
                "Nothing to withdraw yet. Earnings land here when a "
                "customer gets their OTP.",
                ok=False, rows=((("◀️ Withdraw", "ax:withdraw"),),),
            )
        return self._submit_withdraw(user_id, earn, upi)

    def _apply_payout_upi(self, user_id: str, body: str) -> Reply:
        from ..reseller import set_payout_upi, valid_upi
        store = getattr(self.router, "platform_wallets", None) or self._store
        if store is None:
            return Reply("Earnings store is offline.", ok=False,
                         rows=((("◀️ Back", "a"),),))
        raw = (body or "").strip().split()[0] if (body or "").strip() else ""
        if not valid_upi(raw):
            return Reply(
                "That doesn't look like a UPI id. Send e.g. `name@okaxis`.",
                ok=False, rows=((("✖️ Cancel", "ax:withdraw"),),),
            )
        try:
            upi = set_payout_upi(store, user_id, raw)
        except ValueError as exc:
            return Reply(str(exc), ok=False, rows=((("✖️ Cancel", "ax:withdraw"),),))
        self._wizard.pop(user_id, None)
        hub = self.withdraw_prompt(user_id)
        return Reply(
            f"✅ UPI saved: `{upi}`\n\n" + hub.text,
            rows=hub.rows,
        )

    def _parse_withdraw_amount(self, raw: str):
        """Parse a rupee amount for payouts (₹0.01+). None if unusable."""
        amount = self._parse_amount(raw)
        if amount is not None:
            return amount
        cleaned = (raw or "").replace("₹", "").replace(",", "").strip()
        try:
            from decimal import Decimal as _D
            rupees = _D(cleaned)
            if rupees <= 0:
                return None
            return Money(int(rupees * 100))
        except Exception:  # noqa: BLE001
            return None

    def _apply_withdraw(self, user_id: str, body: str) -> Reply:
        from ..reseller import payout_upi, set_payout_upi, valid_upi
        store = getattr(self.router, "platform_wallets", None) or self._store
        if store is None:
            return Reply("Earnings store is offline.", ok=False,
                         rows=((("◀️ Back", "a"),),))
        tokens = (body or "").strip().split()
        if not tokens:
            return Reply(
                "Send an amount, e.g. `500`. Or `500 name@okaxis`.",
                ok=False, rows=((("✖️ Cancel", "ax:withdraw"),),),
            )
        # A lone UPI on this screen saves it (same as Add UPI).
        if len(tokens) == 1 and valid_upi(tokens[0]):
            return self._apply_payout_upi(user_id, tokens[0])
        amount = self._parse_withdraw_amount(tokens[0])
        if amount is None:
            return Reply(
                "That doesn't look like an amount. Send e.g. `500` "
                "or `500 name@okaxis`.",
                ok=False, rows=((("✖️ Cancel", "ax:withdraw"),),),
            )
        upi = tokens[1] if len(tokens) >= 2 else payout_upi(store, user_id)
        if not valid_upi(upi):
            return Reply(
                "Add a UPI id first — tap 🏦 Add UPI ID, or send "
                "`500 name@okaxis`.",
                ok=False, rows=((("🏦 Add UPI ID", "ax:wdupi"),
                                 ("✖️ Cancel", "ax:withdraw")),),
            )
        if valid_upi(upi):
            try:
                set_payout_upi(store, user_id, upi)
            except ValueError:
                pass
        return self._submit_withdraw(user_id, amount, upi)

    def _submit_withdraw(self, user_id: str, amount: Money, upi: str) -> Reply:
        """Freeze earnings, ping the platform owner, confirm instantly."""
        from ..reseller import request_withdraw
        store = getattr(self.router, "platform_wallets", None) or self._store
        if store is None:
            return Reply("Earnings store is offline.", ok=False,
                         rows=((("◀️ Back", "a"),),))
        try:
            wd_id = request_withdraw(
                store, user_id, amount, upi,
                bot_id=getattr(self.router, "clone_bot_id", "") or "",
            )
        except ValueError as exc:
            return Reply(str(exc), ok=False, rows=((("✖️ Cancel", "ax:withdraw"),),))
        self._wizard.pop(user_id, None)
        plat = getattr(self.router, "platform_owner_id", "") or ""
        plat_tok = getattr(self.router, "platform_bot_token", "") or ""
        if plat:
            ping = (
                f"💸 Clone payout request #{wd_id}: {amount} to `{upi}` "
                f"from clone owner `{user_id}`."
            )
            if not self._ping_telegram(plat_tok, plat, ping):
                log.warning(
                    "clone payout request ping to platform owner %s failed", plat)
        return Reply(
            "✅ Withdrawal request submitted\n\n"
            f"Amount: {amount}\n"
            f"Paid to: `{upi}`\n"
            "Status: Pending\n"
            f"Ref: `{wd_id}`\n\n"
            "We'll send this to your UPI and message you here when it's paid. "
            "Usually the same day.",
            rows=((("◀️ Clone panel", "a"),),),
        )

    def payouts_screen(self, user_id: str) -> Reply:
        """Platform owner: pending clone-owner withdrawals."""
        if not self.router._is_owner(user_id) or self._is_clone:
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        from ..reseller import pending_withdrawals
        store = self._fg_store()
        pending = pending_withdrawals(store) if store is not None else []
        if not pending:
            return Reply(
                "💸 Clone payouts\n\nNothing waiting.",
                rows=((("◀️ Owner panel", "a"),),),
            )
        lines = ["💸 Clone payouts waiting:"]
        rows: list[tuple[tuple[str, str], ...]] = []
        for w in pending[:15]:
            amt = Money(int(w.get("amount_paise") or 0))
            lines.append(
                f"\n#{w.get('id')} · {amt} · `{w.get('upi')}` · owner `{w.get('owner_id')}`"
            )
            rows.append((
                (f"✅ Paid #{w.get('id')}", f"apw:{w.get('id')}"),
                (f"❌ Decline #{w.get('id')}", f"adw:{w.get('id')}"),
            ))
        rows.append((("◀️ Owner panel", "a"),))
        return Reply("\n".join(lines), rows=tuple(rows))

    def settle_payout(self, user_id: str, wd_id: str, *, paid: bool) -> Reply:
        if not self.router._is_owner(user_id) or self._is_clone:
            return Reply("Owner only.", ok=False)
        from ..reseller import settle_withdraw
        store = self._fg_store()
        data = settle_withdraw(store, wd_id, paid=paid) if store is not None else None
        if data is None:
            return Reply("That request isn't pending.", ok=False,
                         rows=((("💸 Payouts", "a:wd"),),))
        amt = Money(int(data.get("amount_paise") or 0))
        owner = str(data.get("owner_id") or "")
        if paid:
            note = f"✅ Marked paid — {amt} to `{data.get('upi')}`."
            ping = f"🎉 Payout of {amt} sent to `{data.get('upi')}`."
            try:
                from .alerts import withdraw_update
                self._post_update(withdraw_update(
                    amt, bot=getattr(self.router, "platform_bot_username", "")))
            except Exception:  # noqa: BLE001
                pass
        else:
            note = f"❌ Declined — {amt} returned to the clone owner's earnings."
            ping = f"⚠️ Payout of {amt} was declined. The amount is back in your earnings."
        if owner:
            token = self._clone_token_for_payout(data)
            if not self._ping_telegram(token, owner, ping):
                log.warning("clone payout settle ping to %s failed", owner)
        fresh = self.payouts_screen(user_id)
        return Reply(
            f"{note}\n\n{fresh.text}",
            rows=fresh.rows,
        )

    def _float_stats(self):
        store = self._store
        fn = getattr(store, "float_stats", None)
        return fn() if callable(fn) else None

    def users_screen(self, user_id: str, page: int = 0) -> Reply:
        """Owner All users: one row per customer with Open Telegram."""
        if not self.router._is_owner(user_id):
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        store = self._store
        lister = getattr(store, "list_users", None)
        per = self._USERS_BTN_PAGE
        page = max(0, int(page or 0))
        page_rows: list = []
        total = 0
        if callable(lister):
            try:
                page_rows, total = lister(limit=per, offset=page * per)
            except Exception as exc:  # noqa: BLE001
                return Reply(
                    f"Could not read users: {exc}",
                    ok=False, rows=((("◀️ Owner panel", "a"),),),
                )
        else:
            ufn = getattr(store, "user_ids", None) if store is not None else None
            if callable(ufn):
                try:
                    uids = list(ufn())
                except Exception as exc:  # noqa: BLE001
                    return Reply(
                        f"Could not read users: {exc}",
                        ok=False, rows=((("◀️ Owner panel", "a"),),),
                    )
            else:
                bals = getattr(self.router, "balances", None) or {}
                uids = [str(u) for u in bals.keys()]
            total = len(uids)
            uids = sorted(
                uids,
                key=lambda u: (self.router.balance_of(u).paise, str(u)),
                reverse=True,
            )
            page_rows = [(u, 0.0) for u in uids[page * per: (page + 1) * per]]
        if total == 0:
            return Reply(
                "👥 All users\n\nNobody has used this bot yet.",
                rows=((("◀️ Owner panel", "a"),),),
            )
        pages = max(1, (int(total) + per - 1) // per)
        if page >= pages:
            page = pages - 1
            if callable(lister):
                try:
                    page_rows, total = lister(limit=per, offset=page * per)
                except Exception:  # noqa: BLE001
                    pass
        names: dict[str, str] = {}
        nfn = getattr(store, "usernames", None)
        if callable(nfn):
            try:
                names = dict(nfn() or {})
            except Exception:  # noqa: BLE001
                names = {}
        lines = [
            f"👥 All users ({total}) · page {page + 1}/{pages}",
            "",
            "Tap a customer for their profile, or 👤 to open Telegram.",
        ]
        rows: list[tuple[tuple[str, str], ...]] = []
        for uid, seen in page_rows:
            uid = str(uid)
            bal = self.router.balance_of(uid)
            handle = names.get(uid) or ""
            tag = f" @{handle}" if handle else ""
            when = f" · {format_ts(seen, sep=' ', time_fmt='%H:%M')}" if seen else ""
            lines.append(f"\n`{uid}`{tag} · {bal}{when}")
            label = f"{uid} · {bal}"
            if len(label) > 30:
                label = f"{uid[:14]} · {bal}"
            row = [(label, f"ax:up:{uid}")]
            open_url = self._tg_profile_url(uid, handle)
            if open_url:
                row.append(("👤 Open", open_url))
            rows.append(tuple(row))
        nav: list[tuple[str, str]] = []
        if page > 0:
            nav.append(("◀️ Prev", f"ax:users:{page - 1}"))
        if pages > 1:
            nav.append((f"{page + 1}/{pages}", "nop"))
        if page < pages - 1:
            nav.append(("Next ▶️", f"ax:users:{page + 1}"))
        if nav:
            rows.append(tuple(nav))
        rows.append((("🔍 Find user", "ax:finduser"),))
        rows.append((("◀️ Owner panel", "a"),))
        return Reply("\n".join(lines), rows=tuple(rows))

    def user_profile(self, owner_id: str, uid: str) -> Reply:
        """One customer: balance + Open Telegram (and money tools on main)."""
        if not self.router._is_owner(owner_id):
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        uid = (uid or "").strip()
        if not uid:
            return self.users_screen(owner_id)
        handle = self._username_of(uid)
        bal = self.router.balance_of(uid)
        at = f"@{handle}" if handle else "(no @username — Telegram blocks profile links)"
        text = (
            f"👤 User `{uid}`\n"
            f"Telegram: {at}\n"
            f"💰 Balance: {bal}"
        )
        rows: list[tuple[tuple[str, str], ...]] = []
        open_url = self._tg_profile_url(uid, handle)
        if open_url:
            rows.append((("👤 Open Telegram", open_url),))
        if not self._is_clone:
            rows.append((("💳 Add balance", "ax:credit"), ("↩️ Deduct", "ax:debit")))
        rows.append((("🚫 Ban/Unban", "ax:ban"),))
        rows.append((("◀️ All users", "ax:users"), ("◀️ Owner panel", "a")))
        return Reply(text, rows=tuple(rows))

    def orders_screen(self, user_id: str, page: int = 0) -> Reply:
        """Owner's per-order P&L: OTP numbers and Social boost."""
        if not self.router._is_owner(user_id):
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        store = self._store
        otp_fn = getattr(store, "recent_orders", None)
        smm_fn = getattr(store, "recent_smm_orders", None)
        otp = list(otp_fn(limit=40)) if callable(otp_fn) else []
        smm = []
        if callable(smm_fn):
            try:
                smm = list(smm_fn(limit=40))
            except Exception:  # noqa: BLE001
                smm = []
        items: list[tuple[float, str]] = []
        tot_g = tot_p = n = 0
        for o in otp:
            when = format_ts(o.ts, sep=" · ", time_fmt="%H:%M")
            if o.success:
                ratio = o.profit_ratio
                pct = f" ({ratio:.0%})" if ratio is not None else ""
                line = f"\n✅ {when} · {o.slug} · {o.gross} → profit {o.profit}{pct}"
                tot_g += o.gross.paise
                tot_p += o.profit.paise
                n += 1
            else:
                line = f"\n♻️ {when} · {o.slug} · refunded"
            items.append((float(o.ts or 0), line))
        for o in smm:
            when = format_ts(o.ts, sep=" · ", time_fmt="%H:%M")
            name = o.service_name or f"#{o.service_id}"
            profit = Money(o.charge.paise - o.cost.paise - o.refunded.paise)
            if o.refunded.paise >= o.charge.paise and o.charge.paise:
                line = f"\n♻️ {when} · 📣 {name} · refunded"
            else:
                line = (
                    f"\n📣 {when} · {name} · {o.charge} → profit {profit}"
                    f" · {o.status}"
                )
                tot_g += max(0, o.charge.paise - o.refunded.paise)
                tot_p += profit.paise
                n += 1
            items.append((float(o.ts or 0), line))
        if not items:
            return Reply("📦 No orders yet.", rows=((("◀️ Owner panel", "a"),),))
        items.sort(key=lambda e: -e[0])
        per = 10
        pages = max(1, (len(items) + per - 1) // per)
        page = max(0, min(int(page or 0), pages - 1))
        window = items[page * per: (page + 1) * per]
        lines = [
            f"📦 Recent orders (OTP + Social boost) · page {page + 1}/{pages}"
        ]
        lines.extend(line for _ts, line in window)
        if n and tot_g:
            lines.append(f"\n—— shown sales margin: {tot_p / tot_g:.0%}")
        rows: list[tuple[tuple[str, str], ...]] = []
        nav: list[tuple[str, str]] = []
        if page > 0:
            nav.append(("◀️ Prev", f"a:o:{page - 1}"))
        if page < pages - 1:
            nav.append(("Next ▶️", f"a:o:{page + 1}"))
        if nav:
            rows.append(tuple(nav))
        rows.append((("◀️ Owner panel", "a"),))
        return Reply("\n".join(lines), rows=tuple(rows))

    def _pending_topups(self) -> list:
        store = self._store
        if store is None or not callable(getattr(store, "pending_topups", None)):
            return []
        return list(store.pending_topups())

    def topups_screen(self, user_id: str) -> Reply:
        if not self.router._is_owner(user_id):
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        pending = self._pending_topups()[:10]
        if not pending:
            return Reply(
                "💳 Payments\n\n✨ Nothing waiting. New top-ups ping you here "
                "automatically (with the customer's screenshot).",
                rows=((("◀️ Owner panel", "a"),),),
            )
        lines = ["💳 Waiting for your review (newest first):"]
        rows: list[tuple[tuple[str, str], ...]] = []
        for t in pending:
            when = format_ts(t.created_ts, sep=" · ", time_fmt="%H:%M")
            lines.append(f"\n#{t.id} · {t.amount} · user `{t.user_id}` · {when}")
            rows.append((
                (f"✅ Credit {t.amount} (#{t.id})", f"ap:{t.id}"),
                (f"❌ Decline (#{t.id})", f"ad:{t.id}"),
            ))
        rows.append((("🔄 Refresh", "a:t"), ("◀️ Owner panel", "a")))
        return Reply("\n".join(lines), rows=tuple(rows))

    def decide_topup(self, user_id: str, topup_id_s: str, approve: bool) -> Reply:
        """Owner tapped approve/decline on a payment."""
        if not self.router._is_owner(user_id):
            return Reply("Owner only.", ok=False)
        store = self._store
        if store is None:
            return Reply("Payments are offline on this deployment.", ok=False)
        try:
            topup_id = int(topup_id_s)
        except ValueError:
            return Reply("Bad payment id.", ok=False)
        topup = store.get_topup(topup_id)
        if topup is None:
            return Reply(f"No payment #{topup_id} here.", ok=False)
        if topup.status != "pending":
            return Reply(f"#{topup_id} was already {topup.status}.", ok=False,
                         rows=((("🧾 Top-ups", "a:t"),),))
        if not store.decide_topup(topup_id, "approved" if approve else "declined",
                                  decided_by=user_id):
            return Reply(f"#{topup_id} was already processed.", ok=False)
        if approve:
            self.router.credit(topup.user_id, topup.amount)
            try:
                from .alerts import deposit_update
                self._post_update(deposit_update(
                    topup.amount, method="UPI (manual)",
                    bot=getattr(self.router, "platform_bot_username", "")))
            except Exception:  # noqa: BLE001
                pass
            fresh = self.topups_screen(user_id)
            return Reply(
                f"✅ #{topup_id} approved — {topup.amount} credited to "
                f"user `{topup.user_id}`.\n\n{fresh.text}",
                rows=fresh.rows,
                notify=((topup.user_id,
                         f"🎉 Payment approved! {topup.amount} added to your "
                         f"balance ({self.router.balance_of(topup.user_id)} now). "
                         "Tap /start and buy away 🛒"),),
            )
        fresh = self.topups_screen(user_id)
        return Reply(
            f"❌ #{topup_id} declined — no money moved.\n\n{fresh.text}",
            rows=fresh.rows,
            notify=((topup.user_id,
                     f"⚠️ Your payment of {topup.amount} (no. {topup_id}) could not "
                     "be verified, so no balance was added. Paid by mistake? "
                     "Contact the owner with the correct proof."),),
        )

    def qr_screen(self, user_id: str) -> Reply:
        if not self.router._is_owner(user_id):
            return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
        state = "a QR is live ✅" if self._qr_file_id() else "no QR uploaded yet ❌"
        self._wizard[user_id] = {"flow": "qr", "step": "photo"}
        return Reply(
            f"🖼 Payment QR — {state}\n\n"
            "Send the QR image to THIS chat as a photo and it becomes what "
            "customers see on ➕ Add money. (Your UPI ID text comes from the "
            "PAY_UPI_ID setting.)",
            rows=((("✖️ Cancel", "a"),),),
        )

    # -- buttons ---------------------------------------------------------
    def button(self, user_id: str, data: str) -> Reply:
        """Dispatch one tap. Unknown/stale presses fall back to the menu:
        a wrong guess here can never spend money, because spending requires
        the confirm step, which re-quotes the price live.
        """
        self._touch_user(user_id)
        closed = self._bot_closed_reply(user_id)
        if closed is not None:
            return closed
        if not self.router._authorised(user_id):
            return Reply("You are not authorised to use this bot.", ok=False)
        if not data:
            return Reply("Hmm, that button said nothing. Fresh menu:", ok=False,
                         rows=((("🏠 Menu", "m"),),))
        parts = data.split(":")
        kind = parts[0]
        # Join-wall: only the ✅ I've joined recheck (and the owner) pass.
        gated = self._force_sub_gate(user_id, allow_check=(kind == "fs"))
        if gated is not None:
            return gated
        if self._is_clone and self._clone_admin_blocked(kind, parts):
            return Reply(
                "That tool isn't on clone bots. Customers pay through our UPI; "
                "you withdraw your extra from 💸 Withdraw.",
                ok=False, rows=((("◀️ Clone panel", "a"),),),
            )
        # Navigating away silently cancels any half-done top-up wizard; the
        # payment itself only exists once the screenshot lands, so nothing is lost.
        if kind not in {"t", "ap", "ad", "fg", "sm"} and user_id in self._wizard:
            self._wizard.pop(user_id, None)
        if kind == "sm":
            from .smm_ui import handle as _smm_handle
            return _smm_handle(self, user_id, parts)
        if kind == "m":
            return self.main_menu(user_id)
        if kind == "t":
            if len(parts) == 2 and parts[1] == "paid":
                return self.topup_amount_prompt(user_id)
            if len(parts) == 2 and parts[1] == "amount":
                return self.topup_amount_prompt(user_id)
            return self.topup_card(user_id) if len(parts) == 1 else self._badtap()
        if kind == "ap" and len(parts) == 2:
            return self.decide_topup(user_id, parts[1], approve=True)
        if kind == "ad" and len(parts) == 2:
            return self.decide_topup(user_id, parts[1], approve=False)
        # Clone payouts: ✅ Paid / ❌ Decline. These used to fall through as
        # unknown taps, so a request the owner already "accepted" stayed on
        # the waiting list forever.
        if kind == "apw" and len(parts) == 2:
            return self.settle_payout(user_id, parts[1], paid=True)
        if kind == "adw" and len(parts) == 2:
            return self.settle_payout(user_id, parts[1], paid=False)
        if kind == "fg" and len(parts) == 3:
            # FamGateway payment buttons: fg:pay:<order> / fg:check:<order>.
            if parts[1] == "pay" or parts[1] == "check":
                return self._check_fg_topup(user_id, parts[2])
            return self._badtap()
        if kind == "a" and len(parts) == 2:
            if parts[1] == "t":
                return self.topups_screen(user_id)
            if parts[1] == "wd":
                return self.payouts_screen(user_id)
            if parts[1] == "qr":
                return self.qr_screen(user_id)
            if parts[1] == "o":
                return self.orders_screen(user_id, 0)
            if parts[1] == "mm":
                if not self.router._is_owner(user_id):
                    return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
                on = self._toggle_maintenance()
                text = (
                    "🛠 Maintenance ON — customers see the paused banner and "
                    "can't buy. You (owner) still can, to test."
                    if on else
                    "✅ Maintenance OFF — buying is live again."
                )
                return Reply(text, rows=((("◀️ Owner panel", "a"),),))
            if parts[1] == "on":
                # 🔓 Allow users to use this bot (master kill-switch). Owner-gated.
                if not self.router._is_owner(user_id):
                    return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
                on = self._toggle_bot_enabled()
                text = (
                    "✅ Bot is **ON** — customers can use the bot again."
                    if on else
                    "🔒 Bot is **OFF** — customers are switched out of the bot "
                    "until you re-enable it. Owner access is unaffected."
                )
                return Reply(text, rows=((("◀️ Owner panel", "a"),),))
            if parts[1] == "smm":
                if not self.router._is_owner(user_id) or self._is_clone:
                    return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
                if getattr(self.router, "smm_shop", None) is None:
                    return Reply(
                        "Social boost isn't configured on this deployment.",
                        ok=False, rows=((("◀️ Owner panel", "a"),),),
                    )
                on = self._toggle_smm()
                text = (
                    "✅ Social boost is **ON** — customers see 📣 Social boost "
                    "on the menu."
                    if on else
                    "📣 Social boost is **OFF** — hidden from the menu. "
                    "Open orders still settle. Turn it back on here to sell again."
                )
                return Reply(text, rows=((("◀️ Owner panel", "a"),),))
            if parts[1] == "cb":
                # 🤖 Allow users to clone the bot ('Run your own bot'). Owner-gated.
                if not self.router._is_owner(user_id):
                    return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
                if getattr(self.router, "subbots", None) is None:
                    return Reply(
                        "Clone-bots aren't enabled on this deployment.",
                        ok=False, rows=((("◀️ Owner panel", "a"),),),
                    )
                on = self._toggle_createbot()
                text = (
                    "✅ 'Create my own clone' is **ON** — owners can create clones "
                    "from the main menu / /createbot."
                    if on else
                    "🤖 'Create my own clone' is **OFF** — nobody can create a new "
                    "clone right now. Existing clones keep working. Turn it back "
                    "on here to allow more."
                )
                return Reply(text, rows=((("◀️ Owner panel", "a"),),))
            if parts[1] == "cl":
                return self.clones_screen(user_id, 0)
            if parts[1] == "fs":
                return self.force_sub_admin(user_id)
            if parts[1] == "uc":
                return self.updates_channel_admin(user_id)
            if parts[1] == "ucoff":
                if not self.router._is_owner(user_id) or self._is_clone:
                    return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
                self._set_updates_channel(None)
                return Reply(
                    "✅ Updates channel is OFF. No more public posts.",
                    rows=((("📣 Updates channel", "a:uc"),), (("◀️ Owner panel", "a"),)),
                )
            if parts[1] == "upost":
                if not self.router._is_owner(user_id) or self._is_clone:
                    return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
                if not self.updates_channel_config() and not self.updates_auto_on():
                    # Turning ON with no destination: send them to set the channel.
                    return Reply(
                        "📣 Auto-post needs a channel first.\n\n"
                        "Set the YC OTP updates channel, then this bot will post "
                        "random live-looking activity there (deposits, numbers "
                        "ordered, OTP delivered, social boosts). Turn it off "
                        "any time to stop the fake feed.",
                        rows=((("📣 Set updates channel", "a:uc"),),
                              (("◀️ Owner panel", "a"),)),
                    )
                on = self._toggle_updates_auto()
                text = (
                    "✅ Auto-post is ON — the updates channel will get random "
                    "live-looking posts (deposits, numbers ordered, OTP "
                    "delivered, social boosts). They are not real orders. "
                    "Turn this off to stop them."
                    if on else
                    "📣 Auto-post is OFF — no fake updates will be posted. "
                    "Real customer deposits and orders still go to the "
                    "channel if it is connected."
                )
                return Reply(text, rows=((("◀️ Owner panel", "a"),),))
            if parts[1] == "ref":
                return self.referral_admin(user_id)
            if parts[1] == "reftog":
                if not self.router._is_owner(user_id) or self._is_clone:
                    return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
                on = self._toggle_referral()
                text = (
                    "✅ Referral is ON — customers see 👥 Invite & earn and "
                    f"get {self.referral_rate():.0%} of a friend's net spend."
                    if on else
                    "👥 Referral is OFF — existing binds stay, but no new "
                    "rewards until you turn it back on."
                )
                return Reply(text, rows=((("👥 Referral", "a:ref"),),
                                         (("◀️ Owner panel", "a"),)))
            if parts[1] == "fsoff":
                if not self.router._is_owner(user_id):
                    return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
                self._set_force_sub(None)
                return Reply(
                    "✅ Force subscribe is OFF. Anyone can use the bot again.",
                    rows=((("📢 Force sub", "a:fs"),), (("◀️ Owner panel", "a"),)),
                )
            return self._badtap()
        if kind == "a" and len(parts) == 3:
            if parts[1] == "o":
                return self.orders_screen(user_id, _int(parts[2], 0))
            if parts[1] == "cl":
                return self.clones_screen(user_id, _int(parts[2], 0))
            if parts[1] == "cld":
                return self.clone_detail(user_id, parts[2])
            if parts[1] == "clr":
                return self.clone_restart(user_id, parts[2])
            if parts[1] == "clx":
                return self.clone_confirm_delete(user_id, parts[2])
            if parts[1] == "clok":
                return self.clone_delete(user_id, parts[2])
        if kind == "ax":
            # Admin-panel action button. Display-only actions run the owner
            # command and render its reply; input actions (credit/debit/ban/
            # broadcast) start a short prompt that collects the details on the
            # next message. Owner-gated; blocked for anyone else.
            if not self.router._is_owner(user_id) or len(parts) < 2:
                return Reply("Owner only.", ok=False, rows=((("🏠 Menu", "m"),),))
            action = parts[1]
            if action == "users":
                page = _int(parts[2], 0) if len(parts) >= 3 else 0
                return self.users_screen(user_id, page)
            if action == "ulist":
                page = _int(parts[2], 0) if len(parts) >= 3 else 0
                return self._with_back(self.router.handle(user_id, f"/users {page}"))
            if action == "up" and len(parts) >= 3:
                return self.user_profile(user_id, parts[2])
            if action in {"orders", "metrics", "provider", "sunkcost"}:
                # Command replies render fine but carry no navigation; wrap
                # them so the owner never gets stuck (Fix: back button everywhere).
                return self._with_back(self.router.handle(user_id, f"/{action}"))
            if action in {"credit", "debit", "ban", "broadcast", "finduser"}:
                return self._admin_input_prompt(user_id, action)
            if action == "support":
                # ✏️ Edit the support username customers see on 🆘 Support.
                return self._admin_input_prompt(user_id, "support")
            if action == "upi":
                # 💳 Edit the UPI VPA customers pay into (Add Money screen).
                return self._admin_input_prompt(user_id, "upi")
            if action == "fg":
                # 💳 Edit the FamGateway API key (auto-credit top-ups).
                return self._admin_input_prompt(user_id, "fg")
            if action == "smmkey":
                return self._admin_input_prompt(user_id, "smmkey")
            if action == "fs":
                return self._admin_input_prompt(user_id, "fs")
            if action == "uc":
                return self._admin_input_prompt(user_id, "uc")
            if action == "refrate":
                return self._admin_input_prompt(user_id, "refrate")
            if action == "withdraw":
                return self.withdraw_prompt(user_id)
            if action == "wdupi":
                return self.payout_upi_prompt(user_id)
            if action == "wdall":
                return self._withdraw_all_now(user_id)
            if action == "wdamt":
                return self.withdraw_amount_prompt(user_id)
            return self._badtap()
        if kind == "fs":
            if len(parts) == 2 and parts[1] == "ok":
                return self._force_sub_recheck(user_id)
            return self._force_sub_prompt()
        if kind == "rf":
            return self.invite_card(user_id)
        if kind == "fav":
            return self.favourites_card(user_id)
        if kind == "support":
            return self.support_card(user_id)
        if kind == "fvt" and len(parts) == 2:
            # Star/unstar a service; return to its screen.
            fav = self.toggle_favourite(user_id, parts[1])
            name = self.catalog.get(parts[1]).name if self.catalog.has(parts[1]) else parts[1]
            tiny = "added to" if fav else "removed from"
            return self._with_back(
                Reply(f"⭐ {name} {tiny} your favourites.", rows=((("⭐ Favourites", "fav"),),)),
                back_data="fav", back_label="⭐ Favourites",
            )
        if kind == "feed" and len(parts) == 2:
            return self.services_grid(user_id, page=_int(parts[1], 0), quoted_only=True)
        if kind == "q" and len(parts) >= 3:
            return self.search(user_id, ":".join(parts[2:]), _int(parts[1], 0)) or self._badtap()
        if kind == "l":
            return self.services_grid(user_id, page=_int(parts[1], 0) if len(parts) == 2 else 0)
        if kind == "c":
            cat_page = _int(parts[2], 0) if len(parts) == 3 else 0
            return self.services_grid(user_id, parts[1], cat_page) if len(parts) >= 2 else self._badtap()
        if kind == "s" and len(parts) >= 2:
            return self.service_card(user_id, parts[1],
                                     _int(parts[2], 0) if len(parts) == 3 else 0)
        if kind == "w":
            return self.wallet_card(user_id)
        if kind == "tx":
            page = _int(parts[1], 0) if len(parts) >= 2 else 0
            return self.wallet_history(user_id, page=page)
        if kind == "o":
            return self.history_card(user_id)
        if kind == "oact" and len(parts) == 2:
            return self._active_detail(user_id, parts[1])
        if kind == "osum" and len(parts) == 3:
            # In-memory (no wallet store) history fallback: show the summary.
            return self._session_order_detail(user_id, parts[1])
        if kind == "h" and len(parts) == 2:
            if parts[1] == "all":
                # Full transaction history (top-ups + purchases + refunds + active).
                return self.wallet_history(user_id)
            return self.history_detail(user_id, parts[1])
        if kind == "h":
            return Reply(_HELP, rows=((("🛒 Buy a number", "l"), ("🏠 Menu", "m")),))
        if kind == "a":
            return self.admin_panel(user_id)
        if kind == "cb":
            if not self._can_createbot():
                return Reply("White-label bots are not enabled on this bot.",
                             ok=False, rows=((("🏠 Menu", "m"),),))
            # Hub buttons (cb:hub:add / cb:hub:mine) go through the router
            # callback path so they work without a pending create session.
            if len(parts) >= 2:
                return self.router.handle_callback(user_id, data)
            return self.router.handle(user_id, "/createbot")
        if kind == "nop":
            return Reply("Already handled.", rows=((("🏠 Menu", "m"),),))
        if kind == "y" and len(parts) >= 2:
            server = parts[2] if len(parts) == 3 else ""
            return self._begin_purchase(user_id, parts[1], server)
        if kind == "ry" and len(parts) >= 2:
            # 🔄 Retry on a refunded no-stock / operator failure. Bypasses the
            # per-user buy throttle (the customer's first attempt already spent
            # a slot and was refunded) and re-runs the same money path.
            server = parts[2] if len(parts) == 3 else ""
            return self._begin_purchase(user_id, parts[1], server, retry=True)
        if kind in ("co", "rs", "cx", "nx") and len(parts) == 2:
            token = parts[1]
            owner = self.router.active_owner(token)
            if owner is None or owner != user_id:
                return Reply("That's not your order.", ok=False,
                             rows=((("🏠 Menu", "m"),),))
            if kind == "co":
                return self._check_waiting(user_id, token)
            if kind == "nx":
                # 💰 New OTP on an already-delivered number (multi-OTP window).
                return self.router.poll_new_otp(token)
            if kind == "rs":
                return self.router.resend_sms(token)
            reply = self.router.cancel_wait(token)
            self._record(user_id, self._slug_for_token(token), reply)
            return reply
        # Unknown: menus advance; they never rotate an old menu back.
        return Reply("That menu moved on. Fresh one:", ok=False,
                     rows=((("🏠 Menu", "m"),),))

    # -- purchase --------------------------------------------------------
    def _begin_purchase(self, user_id: str, slug: str, server: str = "",
                        retry: bool = False) -> Reply:
        """Answer the ✅ Buy tap instantly; the real work runs deferred.

        ``deferred`` is the transport's contract: edit the placeholder,
        run this callable off the event loop, edit the message again with
        its Reply. Spending happens inside ``router.purchase`` -- the one
        and only money path -- never re-implemented here.

        ``retry=True`` is the 🔄 Retry press on a refunded no-stock/operator
        failure; it re-runs the same flow without the per-user buy throttle.
        """
        if not self.catalog.has(slug):
            return Reply("That service just left the catalogue. Refreshed list:",
                         ok=False, rows=((("🛒 Browse", "l"),),))
        if self.maintenance_on() and not self.router._is_owner(user_id):
            # Gate the tap itself: no placeholder, no debit, no confusion.
            return Reply(
                "🛠 Maintenance in progress — purchases are paused for a few "
                "minutes. Nothing was charged; please try again shortly.",
                ok=False,
                rows=((("🏠 Menu", "m"),),),
            )
        opt = self.catalog.server_option(slug, server) if server else None
        if server and opt is None:
            return Reply("That server just sold out. Refreshed list:",
                         ok=False, rows=((("◀️ Back", f"s:{slug}"),),))
        cost = self.catalog.get(slug)
        price = self.pricer.price(
            cost.with_overrides(list_price=opt.price) if opt else cost
        ).gross_price

        def job(uid: str) -> Reply:
            reply = self.router.alloc_and_wait(uid, slug, server=server, retry=retry)
            self._record(uid, slug, reply)
            # Number-first: alloc_and_wait already returns the number (or a
            # clean refund). For the success case we keep its Check OTP buttons;
            # for a failure we wrap it like the old outcome so tests stay valid.
            if reply.ok:
                return reply
            return self._outcome(slug, reply, server)

        return Reply(
            f"⏳ Reserving a {cost.name} number for {price}…\n\n"
            "You'll get your number in a moment, then tap 💰 Check OTP once "
            "you've requested the code. Auto-refund if nothing arrives.",
            deferred=job,
        )

    def _check_waiting(self, user_id: str, token: str) -> Reply:
        """💰 Check OTP tap: wait (off the event loop) for the code to land.

        The transport runs ``deferred`` in a worker thread, so a bounded wait
        is fine. We wait the remaining OTP window on this tap; if it comes, we
        deliver it; if not, we tell the customer to try again shortly.
        """
        def job(uid: str) -> Reply:
            reply = self.router.check_otp(token)
            self._record(uid, self._slug_for_token(token), reply)
            return reply

        return Reply(
            "⏳ Waiting for the OTP…\n\n"
            "If you haven't already, enter your number on the service to "
            "request the code. This waits a while, so do not tap repeatedly.",
            deferred=job,
        )

    def _slug_for_token(self, token: str) -> str:
        entry = getattr(self.router, "_awaiting", {}).get(token)
        return entry[1] if entry else ""

    def _record(self, user_id: str, slug: str, reply: Reply) -> None:
        first = reply.text.splitlines()[0] if reply.text else "(no detail)"
        entries = self._history.setdefault(user_id, [])
        entries.insert(0, (self._now(), slug, reply.ok, first[:120]))
        del entries[self._history_size:]

    def _outcome(self, slug: str, reply: Reply, server: str = "") -> Reply:
        # A short wallet is not a failed buy: send them to ➕ Add money,
        # never 🔁 Another (they cannot buy again until they top up).
        if "Top up" in (reply.text or ""):
            return replace(reply, rows=CommandRouter._topup_rows())
        # A refunded no-stock / operator failure gets a one-tap 🔄 Retry that
        # re-runs the same money path without the per-user buy throttle.
        if CommandRouter._retryable(reply.text):
            rows = (
                (("🔄 Retry", f"ry:{slug}:{server}"), ("🧾 My numbers", "o")),
                (("🏠 Menu", "m"),),
            )
        else:
            rows = (
                ((f"🔁 Another {_emoji(slug)}", f"s:{slug}"), ("🧾 My numbers", "o")),
                (("🏠 Menu", "m"),),
            )
        return replace(reply, rows=rows)

    @staticmethod
    def _clone_admin_blocked(kind: str, parts: list[str]) -> bool:
        """True for platform-only admin tools that clone owners must not use."""
        if kind in {"ap", "ad", "apw", "adw"}:
            return True
        if kind == "a" and len(parts) >= 2 and parts[1] in {"t", "qr", "cb", "wd", "on", "cl", "cld", "clr", "clx", "clok", "uc", "ucoff", "smm", "ref", "reftog", "upost"}:
            return True
        if kind == "ax" and len(parts) >= 2 and parts[1] in {
            "credit", "debit", "fg", "upi", "sunkcost", "provider", "metrics",
            "uc", "smmkey", "refrate",
        }:
            return True
        return False

    def _can_createbot(self) -> bool:
        return getattr(self.router, "subbots", None) is not None \
            and self.createbot_enabled()

    @staticmethod
    def _with_back(reply: Reply, *, back_data: str = "a",
                   back_label: str = "◀️ Owner panel") -> Reply:
        """Guarantee a Back button on a screen that came from the owner panel.

        Command replies (``/metrics``, ``/orders``, ...) can be long and useful
        but carry no navigation, so an owner tapping one from the panel could
        get stuck without typing. Appends a Back row unless one already exists.
        """
        rows = getattr(reply, "rows", ()) or ()
        if rows:
            for row in rows:
                if any(data == back_data for _label, data in row):
                    return reply  # already navigable
            return replace(reply, rows=rows + ((back_label, back_data),))
        return replace(reply, buttons=((back_label, back_data),))

    @staticmethod
    def _badtap() -> Reply:
        return Reply("That button went stale. Fresh menu:", ok=False,
                     rows=((("🏠 Menu", "m"),),))
