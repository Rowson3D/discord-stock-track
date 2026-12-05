"""US only: other stores' data stays out of the screens, and US needs no label."""

from __future__ import annotations

from types import SimpleNamespace

from tests.test_screens import OWNER, bot, controls, press, variant_id, viewer  # noqa: F401
from tracker.bot import screens
from tracker.bot.embeds import place_name, unreadable
from tracker.bot.render import value_embed
from tracker.permissions import Role
from tracker.settings import MarketSettings


def test_only_other_stores_get_a_region_label() -> None:
    assert place_name("unifi", "us") == "Ubiquiti Store"
    assert place_name("unifi", "ca") == "Ubiquiti Store CA"


def test_a_page_that_cant_be_read_says_so() -> None:
    blocked = SimpleNamespace(source="bestbuy", consecutive_unknowns=691)
    assert "Best Buy API key" in (unreadable(blocked) or "")
    amazon = SimpleNamespace(source="amazon", consecutive_unknowns=263)
    assert unreadable(amazon) == "⚠️ Can't read the store page (263 tries)"
    assert unreadable(SimpleNamespace(source="amazon", consecutive_unknowns=2)) is None


async def test_us_only_hides_other_stores(bot) -> None:  # noqa: F811
    bot.ctx.settings.unifi.regions = ["us"]
    v = await viewer(bot, OWNER, Role.OWNER)
    product = await screens.product_screen(v, f"p|{await variant_id(bot)}|home")
    assert [f.name for f in product.embed.fields if "Recent" not in f.name] == ["Ubiquiti Store"]

    radar = await screens.radar_screen(v)
    assert "Region…" not in radar.labels()
    shows = next(c for c in controls(radar.view()) if c.placeholder == "What to show…")
    assert [o.label for o in shows.options][:2] == ["Important changes", "Everything"]
    assert radar.embed.title == "Radar · Important changes"

    watches = await screens.watches_screen(v)
    # One region: "ping me for everything" is a single on/off button, not a menu.
    assert any(label.startswith("🔕 Ping me for everything") for label in watches.labels())
    assert not any(
        getattr(c, "placeholder", "").startswith("Ping me") for c in controls(watches.view())
    )

    health = await screens.health_screen(v)
    assert not any(f.name.startswith("CA") for f in health.embed.fields)


async def test_two_regions_still_offer_the_region_menu(bot) -> None:  # noqa: F811
    v = await viewer(bot, OWNER, Role.OWNER)
    radar = await screens.radar_screen(v)
    assert "Region…" in radar.labels()


def test_profit_shows_the_estimate_flips_ranks_by() -> None:
    valuation = SimpleNamespace(
        basis=None,
        flip_basis="scarcity",
        retail_cents=399900,
        available=True,
        scarcity_resale_cents=599999,
        scarcity_days=2,
        flip_net_cents=117259,
        flip_roi=0.29,
        flip_confidence="low",
    )
    variant = SimpleNamespace(sku="ECS-48S-PoE")
    embed = value_embed(variant, None, valuation, [], MarketSettings(_env_file=None))  # type: ignore[arg-type,call-arg]
    text = embed.description or ""
    assert "$1,172.59" in text
    assert "sold out 2d" in text
    assert "Not enough comps" not in text


async def test_snatch_watches_the_us_store_and_has_a_limit(bot) -> None:  # noqa: F811
    from sqlalchemy import select

    from tracker.db.models import Listing, Watch

    vid = await variant_id(bot)
    state = f"p|{vid}|home"
    pressed = await press(bot, "snatch", state, user_id=OWNER)
    assert "snatch list" in pressed.shown["content"]
    labels = [getattr(c, "label", None) for c in controls(pressed.shown["view"])]
    assert "⚡ Stop snatching" in labels  # says what pressing it does
    async with bot.ctx.sessions() as session:
        listings = list(await session.scalars(select(Listing).where(Listing.variant_id == vid)))
        watched = set(await session.scalars(select(Watch.listing_id)))
    us = [x for x in listings if x.region == "us"]
    assert all(x.snatch for x in us)
    assert not any(x.snatch for x in listings if x.region != "us")
    assert {x.id for x in us} <= watched  # pinged without having to watch it first

    member = await press(bot, "snatch", state)
    assert "Only the bot owner" in member.response.sent[0]["content"]

    async with bot.ctx.sessions() as session, session.begin():
        for listing in await session.scalars(select(Listing)):
            listing.snatch = True  # pretend the list is full (several products)
    from tracker.services import fastlane

    original = fastlane.SNATCH_LIMIT
    try:
        import tracker.bot.screens as screens_module

        screens_module.SNATCH_LIMIT = 1
        other = await variant_id(bot, "UDM-SE")
        async with bot.ctx.sessions() as session, session.begin():
            for listing in await session.scalars(
                select(Listing).where(Listing.variant_id == other)
            ):
                listing.snatch = False
        full = await press(bot, "snatch", f"p|{other}|home", user_id=OWNER)
        assert "Take one off first" in full.response.sent[0]["content"]
    finally:
        screens_module.SNATCH_LIMIT = original


async def test_the_sales_screen_shows_profit(bot) -> None:  # noqa: F811
    from tracker.db.models import Sale

    v = await viewer(bot, OWNER, Role.OWNER)
    empty = await screens.sales_screen(v)
    assert "No sales yet" in (empty.embed.description or "")
    async with bot.ctx.sessions() as session, session.begin():
        session.add(
            Sale(
                variant_id=await variant_id(bot),
                sold_at=screens.datetime.now(screens.UTC),
                units=3,
                sale_cents=112500,
                fees_cents=16679,
                cost_cents=64672,
                label_cents=0,
            )
        )
    shown = await screens.sales_screen(v)
    text = " ".join(str(f.value) for f in shown.embed.fields)
    assert "$311.49" in text  # 1125.00 - 166.79 - 646.72
    assert "Remove a sale recorded by mistake…" in shown.labels()


def test_zero_is_an_answer_in_the_sale_form() -> None:
    from tracker.bot.screens import _optional_money

    assert _optional_money("0", "Label") == 0
    assert _optional_money("$0.00", "Label") == 0
    assert _optional_money("", "Label") is None
    assert _optional_money("12.50", "Label") == 1250


async def test_today_lists_every_snatched_product(bot) -> None:  # noqa: F811
    from sqlalchemy import select

    from tracker.db.models import Listing

    async with bot.ctx.sessions() as session, session.begin():
        listing = await session.scalar(select(Listing).where(Listing.region == "us"))
        listing.snatch = True  # on the list, but not watched by anyone
    today = await screens.home_screen(await viewer(bot, OWNER, Role.OWNER))
    assert "**⚡ Snatch list** (1/" in (today.embed.description or "")


async def test_picking_a_product_to_sell_offers_a_button(bot) -> None:  # noqa: F811
    v = await viewer(bot, OWNER, Role.OWNER)
    vid = await variant_id(bot)
    from sqlalchemy import select

    from tracker.db.models import Listing, Watch

    async with bot.ctx.sessions() as session, session.begin():
        listing_id = await session.scalar(
            select(Listing.id).where(Listing.variant_id == vid, Listing.region == "us")
        )
        session.add(Watch(discord_user_id=OWNER, listing_id=listing_id))
    shown = await screens.sales_screen(v, f"sales|{vid}")
    assert any(lbl.startswith("Record a sale: ") for lbl in shown.labels())
