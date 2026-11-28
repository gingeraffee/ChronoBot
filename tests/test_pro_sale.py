"""Tests for the limited-time Pro sale offer (e.g. Black Friday).

Covers: both SKUs grant Pro via the entitlement check, a Pro server never sees the
offer, a free server sees it (ephemerally) during the sale, and it disappears at
the deadline. No Discord connection needed.

Run from repo root:  python tests/test_pro_sale.py
"""

import os
import sys
import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ.setdefault("CHROMIE_DATA_PATH", os.path.join(tempfile.gettempdir(), "chromie_pro_sale_test.json"))

import chromie  # noqa: E402

SALE_SKU = 1576260086773579948
REG_SKU = 1111111111111111111
DEADLINE_RAW = "2026-12-01T23:59"          # naive -> US Central
DEADLINE = datetime(2026, 12, 1, 23, 59, tzinfo=chromie.SALE_TZ)
DURING = DEADLINE - timedelta(days=3)


def _configure(interval="month", sku=str(SALE_SKU), ends=DEADLINE_RAW, url=""):
    chromie.PRO_SKU_ID = str(REG_SKU)
    chromie.PRO_SALE_SKU_ID = sku
    chromie.PRO_SALE_PRICE = "$1.99"
    chromie.PRO_SALE_INTERVAL = interval
    chromie.PRO_SALE_ENDS_AT = ends
    chromie.PRO_SALE_URL = url


FREE = {"pro": {}}
PRO = {"pro": {"discord_subscription": True}}


# ---------- config + access ----------

def test_both_skus_grant_pro():
    _configure()
    assert chromie.pro_sku_ids() == [REG_SKU, SALE_SKU]


def test_entitlement_check_queries_both_skus():
    _configure()
    seen = {}

    async def fake_get_entitlements(**kw):
        seen.update(kw)
        return [{"sku_id": str(SALE_SKU)}]   # a sale buyer

    orig_app = getattr(chromie.bot, "_application", None)
    orig_get = chromie.bot.http.get_entitlements
    chromie.bot._application = SimpleNamespace(id=42)
    chromie.bot.http.get_entitlements = fake_get_entitlements
    try:
        assert asyncio.run(chromie.check_discord_entitlements(123)) is True
    finally:
        chromie.bot._application = orig_app
        chromie.bot.http.get_entitlements = orig_get
    assert seen["sku_ids"] == [REG_SKU, SALE_SKU]


def test_missing_interval_hides_offer():
    _configure(interval="")
    assert chromie.pro_sale_offer(FREE, now=DURING) is None


def test_missing_sku_hides_offer():
    _configure(sku="")
    assert chromie.pro_sale_offer(FREE, now=DURING) is None


# ---------- who sees it, and when ----------

def test_pro_server_never_sees_offer():
    _configure()
    assert chromie.pro_sale_offer(PRO, now=DURING) is None
    assert chromie.pro_sale_offer(PRO, now=DEADLINE - timedelta(seconds=1)) is None


def test_free_server_sees_offer_during_sale():
    _configure()
    offer = chromie.pro_sale_offer(FREE, now=DURING)
    assert offer is not None
    assert offer["price_text"] == "$1.99/month"
    assert offer["deadline_text"] == "Tuesday, December 1, 2026 at 11:59 PM CST"


def test_offer_disappears_at_deadline():
    _configure()
    assert chromie.pro_sale_offer(FREE, now=DEADLINE - timedelta(seconds=1)) is not None
    assert chromie.pro_sale_offer(FREE, now=DEADLINE) is None
    assert chromie.pro_sale_offer(FREE, now=DEADLINE + timedelta(days=1)) is None


def test_no_deadline_offer_runs_open_ended():
    _configure(ends="")
    far_future = datetime(2030, 1, 1, tzinfo=timezone.utc)
    for when in (DURING, far_future):
        offer = chromie.pro_sale_offer(FREE, now=when)
        assert offer is not None
        assert offer["deadline_text"] is None
    embed = chromie.build_pro_sale_embed(chromie.pro_sale_offer(FREE, now=far_future))
    assert "Limited-time offer" in embed.description
    assert "Sign up by" not in embed.description
    assert "$1.99/month" in embed.title


def test_no_deadline_pro_server_never_sees_offer():
    _configure(ends="")
    assert chromie.pro_sale_offer(PRO, now=DURING) is None


def test_invalid_deadline_hides_offer():
    _configure(ends="next tuesday")
    assert chromie.pro_sale_offer(FREE, now=DURING) is None


def test_offer_without_now_uses_utc_clock():
    _configure(ends=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    assert chromie.pro_sale_offer(FREE) is None
    _configure(ends=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    assert chromie.pro_sale_offer(FREE) is not None


# ---------- what it looks like ----------

def test_embed_and_checkout_link():
    _configure(url="https://discord.com/application-directory/42/store/%d" % SALE_SKU)
    offer = chromie.pro_sale_offer(FREE, now=DURING)
    embed = chromie.build_pro_sale_embed(offer)
    text = embed.title + embed.description
    assert "$1.99/month" in text
    assert "per month" in text
    assert "December 1, 2026 at 11:59 PM CST" in text
    view = chromie.build_pro_sale_view(offer)
    btn = view.children[0]
    assert btn.url.endswith(f"/store/{SALE_SKU}")
    assert "$1.99/month" in btn.label


def test_default_checkout_link_uses_app_id_and_sale_sku():
    _configure()
    orig = chromie.bot._connection.application_id
    chromie.bot._connection.application_id = 42
    try:
        assert chromie.pro_sale_checkout_url(SALE_SKU) == \
            f"https://discord.com/application-directory/42/store/{SALE_SKU}"
    finally:
        chromie.bot._connection.application_id = orig


# ---------- the upgrade flow itself ----------

class FakeResponse:
    def __init__(self):
        self.sent = None
        self.deferred = None

    def is_done(self):
        return self.sent is not None or self.deferred is not None

    async def send_message(self, **kw):
        self.sent = kw

    async def defer(self, **kw):
        self.deferred = kw


class FakeInteraction:
    def __init__(self, guild_id):
        self.guild_id = guild_id
        self.user = SimpleNamespace(id=42)
        self.response = FakeResponse()
        self.edited = None

    async def edit_original_response(self, **kw):
        self.edited = kw


def _with_state(gid, guild_state, fn):
    orig_get = chromie.get_guild_state
    chromie.get_guild_state = lambda g: guild_state if int(g) == gid else {}
    try:
        return fn()
    finally:
        chromie.get_guild_state = orig_get


def _sale_live():
    # deadline well in the future relative to the real clock
    _configure(ends=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
               url=f"https://discord.com/application-directory/42/store/{SALE_SKU}")


def _titles(kw):
    embeds = kw.get("embeds") or ([kw["embed"]] if kw.get("embed") else [])
    return [e.title for e in embeds]


def test_event_pro_option_gate_shows_ephemeral_offer():
    # /event -> Repeat / Duplicate call send_pro_gate(..., sale=True)
    _sale_live()
    inter = FakeInteraction(7)
    _with_state(7, FREE, lambda: asyncio.run(chromie.send_pro_gate(
        inter, content="💎 Recurring reminders are a Pro feature.", sale=True)))
    sent = inter.response.sent
    assert sent["ephemeral"] is True
    assert any("$1.99/month" in t for t in _titles(sent))
    assert sent["view"].children[0].url.endswith(f"/store/{SALE_SKU}")


def test_other_pro_gates_do_not_show_offer():
    # Every other Pro gate (themes, digest, channels, streaks...) stays as before.
    _sale_live()
    inter = FakeInteraction(7)
    gate = chromie.discord.Embed(title="❌ Chromie Pro Required")
    _with_state(7, FREE, lambda: asyncio.run(chromie.send_pro_gate(inter, embed=gate)))
    sent = inter.response.sent
    assert _titles(sent) == ["❌ Chromie Pro Required"]
    assert getattr(sent["view"].children[0], "sku_id", None) == REG_SKU


def test_event_pro_option_gate_pro_server_has_no_offer():
    _sale_live()
    inter = FakeInteraction(7)
    _with_state(7, PRO, lambda: asyncio.run(chromie.send_pro_gate(inter, content="x", sale=True)))
    assert _titles(inter.response.sent) == []


def test_event_add_modal_limit_shows_offer():
    # /event -> Add event, refused for the event limit -> offer attached
    _sale_live()
    limit_msg = chromie.EventLimitMessage("❌ **Event limit reached!**")

    async def fake_add(*a, **k):
        return limit_msg, False

    orig = (chromie.add_event_core, chromie.get_channel_state)
    chromie.add_event_core = fake_add
    chromie.get_channel_state = lambda g, c: {"events": []}
    try:
        modal = chromie.EventAddModal(11, 99, FakeInteraction(11))
        inter = FakeInteraction(11)
        _with_state(11, FREE, lambda: asyncio.run(modal.on_submit(inter)))
    finally:
        chromie.add_event_core, chromie.get_channel_state = orig
    assert inter.response.deferred == {"ephemeral": True}
    assert inter.edited["content"] == limit_msg
    assert "$1.99/month" in inter.edited["embed"].title
    assert inter.edited["view"].children[0].url.endswith(f"/store/{SALE_SKU}")


def test_event_add_modal_success_has_no_offer():
    _sale_live()

    async def fake_add(*a, **k):
        return "✅ Added event **x**", False

    orig = (chromie.add_event_core, chromie.get_channel_state)
    chromie.add_event_core = fake_add
    chromie.get_channel_state = lambda g, c: {"events": []}
    try:
        modal = chromie.EventAddModal(12, 99, FakeInteraction(12))
        inter = FakeInteraction(12)
        _with_state(12, FREE, lambda: asyncio.run(modal.on_submit(inter)))
    finally:
        chromie.add_event_core, chromie.get_channel_state = orig
    assert set(inter.edited) == {"content"}


def test_offer_embed_has_clickable_subscribe_link():
    _sale_live()
    offer = chromie.pro_sale_offer(FREE)
    embed = chromie.build_pro_sale_embed(offer)
    link = f"https://discord.com/application-directory/42/store/{SALE_SKU}"
    assert embed.url == link
    assert f"Subscribe to Chromie Pro for $1.99/month]({link})" in embed.description


def test_pro_status_pro_server_sees_usual_status():
    _sale_live()
    inter = FakeInteraction(8)
    _with_state(8, PRO, lambda: asyncio.run(chromie.pro_status.callback(inter)))
    assert inter.response.deferred == {"ephemeral": True}
    titles = _titles(inter.edited)
    assert titles == ["✅ PRO ACTIVE"]
    assert "view" not in inter.edited


def test_pro_status_free_server_sees_offer_during_sale():
    _sale_live()
    inter = FakeInteraction(9)
    _with_state(9, FREE, lambda: asyncio.run(chromie.pro_status.callback(inter)))
    assert inter.response.deferred == {"ephemeral": True}
    titles = _titles(inter.edited)
    assert titles[0] == "❌ NOT PRO"
    assert any("$1.99/month" in t for t in titles)


def test_pro_status_free_server_after_deadline_has_no_offer():
    _configure(ends=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    inter = FakeInteraction(10)
    _with_state(10, FREE, lambda: asyncio.run(chromie.pro_status.callback(inter)))
    assert _titles(inter.edited) == ["❌ NOT PRO"]


def test_event_gate_falls_back_to_regular_sku_after_deadline():
    _configure(ends=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    inter = FakeInteraction(7)
    _with_state(7, FREE, lambda: asyncio.run(chromie.send_pro_gate(inter, content="x", sale=True)))
    assert _titles(inter.response.sent) == []
    assert getattr(inter.response.sent["view"].children[0], "sku_id", None) == REG_SKU


def test_sale_extras_empty_for_pro_server():
    _sale_live()
    assert chromie.pro_sale_extras(PRO) == {}
    assert chromie.pro_sale_extras(None) == {}


# ---------- /announce_sale broadcaster ----------

class FakeChannel:
    def __init__(self, cid, log, fail=False):
        self.id, self.log, self.fail = cid, log, fail

    async def send(self, *, content=None, embed=None, view=None, allowed_mentions=None):
        if self.fail:
            raise RuntimeError("Missing Access")
        self.contents.append(content)
        self.log.append((self.id, embed.title, allowed_mentions))

    contents = []


def _broadcast_world(entitled=()):
    """Servers: 1 free (2 channels), 2 Pro, 3 free + no live countdown, 4 left,
    5 free whose first channel fails, 6 free-in-state but actually subscribed."""
    live = {"pinned_message_id": 1}
    chromie.state = {"guilds": {
        "1": {"pro": {}, "channels": {"101": dict(live), "102": dict(live)}},
        "2": {"pro": {"discord_subscription": True}, "channels": {"201": dict(live)}},
        "3": {"pro": {}, "channels": {"301": {}}},
        "4": {"pro": {}, "channels": {"401": dict(live)}},
        "5": {"pro": {}, "channels": {"501": dict(live), "502": dict(live)}},
        "6": {"pro": {}, "channels": {"601": dict(live)}},
    }}
    log = []

    async def fake_channel(cid):
        return FakeChannel(int(cid), log, fail=(int(cid) == 501))

    async def fake_entitled(gid):
        return gid in entitled

    async def fake_sync(gid):
        return True

    patches = {
        "get_text_channel": fake_channel,
        "check_discord_entitlements": fake_entitled,
        "sync_discord_subscription": fake_sync,
        "save_state": lambda: None,
    }
    orig = {k: getattr(chromie, k) for k in patches}
    orig_get_guild = chromie.bot.get_guild
    for k, v in patches.items():
        setattr(chromie, k, v)
    chromie.bot.get_guild = lambda gid: None if gid == 4 else SimpleNamespace(id=gid)

    def restore():
        for k, v in orig.items():
            setattr(chromie, k, v)
        chromie.bot.get_guild = orig_get_guild
    return log, restore


def test_announce_sale_dry_run_counts_only():
    _sale_live()
    log, restore = _broadcast_world(entitled={6})
    try:
        offer = chromie.pro_sale_offer(None)
        r = asyncio.run(chromie._broadcast_pro_sale(offer, confirm=False, throttle=0))
    finally:
        restore()
    assert log == []
    assert r["would_send"] == 3          # 1, 5, 6 (6 is re-checked only on confirm)
    assert r["pro"] == 1 and r["no_channel"] == 1 and r["left"] == 1


def test_announce_sale_sends_once_per_free_server_and_skips_pro():
    _sale_live()
    log, restore = _broadcast_world(entitled={6})
    try:
        offer = chromie.pro_sale_offer(None)
        r = asyncio.run(chromie._broadcast_pro_sale(offer, confirm=True, throttle=0))
        sent_channels = [cid for cid, _, _ in log]
        # one post per server: guild 1 -> its first channel only; guild 5 falls through to 502
        assert sent_channels == [101, 502], sent_channels
        assert all("$1.99/month" in title for _, title, _ in log)
        intro = "💜 Thanks for counting down with Chromie! A one-time heads-up about our Black Friday deal:"
        assert FakeChannel.contents[-2:] == [intro, intro], FakeChannel.contents
        assert all(am is not None and am.everyone is False for _, _, am in log)  # no pings
        assert r["sent"] == 2 and r["pro"] == 2   # guild 2 + live-entitled guild 6
        # re-running never double-posts
        r2 = asyncio.run(chromie._broadcast_pro_sale(offer, confirm=True, throttle=0))
        assert [cid for cid, _, _ in log] == [101, 502]
        assert r2["sent"] == 0 and r2["already"] == 2
    finally:
        restore()


def test_announce_sale_is_owner_only_command():
    assert "announce_sale" in chromie.OWNER_ONLY_COMMANDS


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
