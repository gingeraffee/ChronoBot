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


def test_pro_gate_free_server_gets_ephemeral_offer():
    _sale_live()
    inter = FakeInteraction(7)
    gate = chromie.discord.Embed(title="❌ Chromie Pro Required")
    _with_state(7, FREE, lambda: asyncio.run(chromie.send_pro_gate(inter, embed=gate)))
    sent = inter.response.sent
    assert sent["ephemeral"] is True
    titles = _titles(sent)
    assert titles[0] == "❌ Chromie Pro Required"
    assert any("$1.99/month" in t for t in titles[1:])
    assert sent["view"].children[0].url.endswith(f"/store/{SALE_SKU}")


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


def test_gate_view_falls_back_to_regular_sku_after_deadline():
    _configure(ends=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    view = chromie.build_pro_subscribe_view(FREE)
    assert view is not None
    assert getattr(view.children[0], "sku_id", None) == REG_SKU


def test_channel_gate_payload_for_pro_server_has_no_offer():
    _sale_live()
    gate = chromie.discord.Embed(title="gate")
    payload = chromie.pro_gate_payload(PRO, gate)
    assert [e.title for e in payload["embeds"]] == ["gate"]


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
