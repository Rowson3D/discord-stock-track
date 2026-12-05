"""The bot's private, in-place navigation.

``/flipscout`` and ``/stock`` open one private message. Every button and menu in it changes that
same message (Home, Watches, Flips, Radar, a product, server settings), so nothing piles up in
the channel and there is always a way back. Each component's custom ID carries the screen it
belongs to (``fs:<verb>:<state>``), so the buttons keep working after a restart and never time
out.

States are short strings: ``home``, ``watches``, ``flips|<buyable 0/1>|<min profit $>|<category>``,
``radar|<kind>|<region>``, ``p|<variant id>|<state to go back to>`` (a product) and
``pp|<variant id>|<back>`` (its profit breakdown), plus the about and settings screens.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord
from sqlalchemy import func, select

from tracker.alerts import AlertPlan
from tracker.audit import audit, describe, recent_audit
from tracker.bot.cleanup import cleanup_messages
from tracker.bot.embeds import (
    KIND_STYLE,
    alert_content,
    alert_embed,
    category_name,
    item_name,
    place_name,
    status_text,
    unreadable,
)
from tracker.bot.embeds import style as event_style
from tracker.bot.render import (
    history_lines,
    opportunity_line,
    paginate,
    scan_embed,
    ts,
    value_embed,
)
from tracker.bot.views import everything_text, watch_test_embed, watches_embed
from tracker.db.models import Listing, Product, StockObservation, Valuation, Variant, Watch
from tracker.domain import EventKind, SourceKey, StockStatus, format_cents, region_tag
from tracker.guilds import ADMIN_FIELDS, GuildConfig, GuildStatus, config_for, list_guilds
from tracker.guilds import update_config as save_config
from tracker.history import ebay_trend, stock_history
from tracker.ledger import (
    Totals,
    estimate_cost,
    recent_sales,
    remove_sale,
    sales_since,
    this_month,
    totals,
)
from tracker.market.service import retail_listing
from tracker.outbox import RadarEvent, load_events
from tracker.permissions import Role, resolve_role
from tracker.queries import (
    ListingRow,
    add_watches,
    forget_user,
    opportunities,
    recent_observations,
    remove_watches,
    set_subscribed,
    set_subscription_regions,
    subscription_for,
    tracker_stats,
    upcoming_restocks,
    variant_comps,
    variant_listings,
)
from tracker.services.fastlane import FAST_SECONDS, SLOW_SECONDS, SNATCH_LIMIT
from tracker.services.unifi import slug_from_url
from tracker.sources.web import parse_money
from tracker.updates import UpdateError
from tracker.watching import Resolved, mute_watches, parse_regions, resolve_listings
from tracker.watching import user_watch_rows as watch_rows
from tracker.watchtest import SampleAlertError, plan_watch_test

if TYPE_CHECKING:
    from tracker.bot.client import TrackerBot
    from tracker.context import TrackerContext

logger = logging.getLogger(__name__)

PREFIX = "fs"
MUTE_HOURS = 24
UPCOMING = "upcoming"  # radar kind: announced restock dates
HOME = "home"
WATCHES = "watches"
FLIPS = "flips|0|0|"
RADAR = "radar||"
SETTINGS = "settings"
BLUE = 0x5865F2
GOLD = 0xF1C40F
GREY = 0x99AAB5
_OPTIONS = 25  # Discord's limit for a select menu
_ROLE_RE = re.compile(r"<@&(\d+)>")
FLIP_FILTERS = (
    ("0|0", "All flips"),
    ("1|0", "Buyable now"),
    ("1|25", "Buyable now, $25+ profit"),
    ("0|25", "$25+ profit"),
    ("0|50", "$50+ profit"),
    ("0|100", "$100+ profit"),
)
CONDITIONS = {"new": "new", "open box": "open_box", "open_box": "open_box", "used": "used"}


class Denied(Exception):
    """Shown to the person as-is (a permission or input problem, not a bug)."""


# ── who is looking ─────────────────────────────────────────────────────────


async def access(
    bot: TrackerBot, interaction: discord.Interaction[Any]
) -> tuple[Role, GuildConfig | None]:
    """The person's role here and this server's settings (None outside an approved server)."""
    config: GuildConfig | None = None
    if interaction.guild_id is not None:
        async with bot.ctx.sessions() as session:
            config = await config_for(session, bot.ctx.settings.discord, interaction.guild_id)
    permissions = getattr(interaction.user, "guild_permissions", None)
    role = resolve_role(
        interaction.user.id,
        owner_ids=bot.owner_ids,
        global_admin_ids=bot.ctx.settings.discord.admin_user_ids,
        manage_guild=bool(permissions and permissions.manage_guild),
        role_ids=[r.id for r in getattr(interaction.user, "roles", [])],
        guild=config,
    )
    return role, config


@dataclass
class Viewer:
    """The person using a screen, and the interaction to answer."""

    interaction: discord.Interaction[Any]
    bot: TrackerBot
    role: Role
    guild: GuildConfig
    verb: str = ""  # which kind of button or menu was used

    @property
    def ctx(self) -> TrackerContext:
        return self.bot.ctx

    @property
    def user_id(self) -> str:
        return str(self.interaction.user.id)

    @property
    def guild_id(self) -> str:
        return self.guild.guild_id

    @property
    def admin(self) -> bool:
        return self.role >= Role.SERVER_ADMIN

    @property
    def owner(self) -> bool:
        return self.role >= Role.OWNER

    @property
    def valuations(self) -> bool:
        return self.owner or self.guild.show_valuations

    def need(self, role: Role) -> None:
        if self.role < role:
            who = "the bot owner" if role is Role.OWNER else "server admins"
            raise Denied(f"Only {who} can do that.")

    def need_valuations(self) -> None:
        if not self.valuations:
            raise Denied("Resale valuations aren't enabled in this server.")

    async def show(self, screen: Screen, content: str | None = None) -> None:
        """Replace this message with a screen."""
        kwargs: dict[str, Any] = {
            "content": content if content is not None else screen.content,
            "embed": screen.embed,
            "view": screen.view(),
        }
        if self.interaction.response.is_done():
            await self.interaction.edit_original_response(**kwargs)
        else:
            await self.interaction.response.edit_message(**kwargs)

    async def open(self, screen: Screen) -> None:
        """Send a screen as a new private message (from a slash command or a public alert)."""
        kwargs: dict[str, Any] = {
            "embed": screen.embed,
            "view": screen.view(),
            "ephemeral": True,
        }
        if screen.content:
            kwargs["content"] = screen.content
        if self.interaction.response.is_done():
            await self.interaction.followup.send(**kwargs)
        else:
            await self.interaction.response.send_message(**kwargs)

    async def say(self, text: str) -> None:
        if self.interaction.response.is_done():
            await self.interaction.followup.send(text, ephemeral=True)
        else:
            await self.interaction.response.send_message(text, ephemeral=True)

    async def defer(self) -> None:
        """Acknowledge a slow change; the screen is replaced when it's done."""
        if not self.interaction.response.is_done():
            await self.interaction.response.defer()

    async def audit(self, action: str, target: str | None = None, **details: Any) -> None:
        async with self.ctx.sessions() as session, session.begin():
            await audit(
                session,
                action,
                actor_id=self.interaction.user.id,
                actor_name=str(self.interaction.user),
                guild_id=self.interaction.guild_id,
                target=target,
                details=details or None,
            )


async def viewer_for(interaction: discord.Interaction[Any]) -> Viewer | None:
    """The viewer behind a button press, or None (after saying why) outside approved servers."""
    bot: TrackerBot = interaction.client  # type: ignore[assignment]
    role, config = await access(bot, interaction)
    if config is None or not config.approved:
        await interaction.response.send_message(
            "This server isn't approved to use the tracker.", ephemeral=True
        )
        return None
    return Viewer(interaction, bot, role, config)


# ── components ─────────────────────────────────────────────────────────────


def cid(verb: str, state: str = "") -> str:
    custom_id = f"{PREFIX}:{verb}:{state}"
    if len(custom_id) > 100:
        raise ValueError(f"custom ID too long: {custom_id}")
    return custom_id


class Nav(
    discord.ui.DynamicItem[discord.ui.Item[Any]],
    template=r"fs:(?P<verb>[a-z]+):(?P<state>.*)",
):
    """Any button or menu on a screen. The custom ID says what it does and where it is."""

    def __init__(self, item: discord.ui.Item[Any], *, row: int | None = None) -> None:
        super().__init__(item, row=row)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction[Any],
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> Nav:
        return cls(item)

    async def callback(self, interaction: discord.Interaction[Any]) -> None:
        _, verb, state = str(self.custom_id).split(":", 2)
        await dispatch(interaction, verb, state, list(getattr(self.item, "values", []) or []))


def button(
    label: str,
    verb: str,
    state: str = "",
    *,
    row: int,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    disabled: bool = False,
) -> Nav:
    return Nav(
        discord.ui.Button(label=label, style=style, custom_id=cid(verb, state), disabled=disabled),
        row=row,
    )


def menu(
    placeholder: str,
    verb: str,
    state: str,
    options: list[discord.SelectOption],
    *,
    row: int,
    min_values: int = 1,
    max_values: int = 1,
) -> Nav:
    return Nav(
        discord.ui.Select(
            custom_id=cid(verb, state),
            placeholder=placeholder[:150],
            options=options[:_OPTIONS],
            min_values=min_values,
            max_values=min(max_values, len(options[:_OPTIONS])),
        ),
        row=row,
    )


def option(label: str, value: str, description: str | None = None, *, default: bool = False):
    return discord.SelectOption(
        label=label[:100] or "?",
        value=value[:100],
        description=(description or "")[:100] or None,
        default=default,
    )


@dataclass
class Screen:
    embed: discord.Embed
    items: list[discord.ui.Item[Any]]
    content: str | None = None

    def view(self) -> discord.ui.View:
        view = discord.ui.View(timeout=None)
        for item in self.items:
            view.add_item(item)
        return view

    def labels(self) -> list[str]:
        """Every button label and menu placeholder (for tests and docs)."""
        found = []
        for item in self.items:
            inner = getattr(item, "item", item)
            found.append(getattr(inner, "label", None) or getattr(inner, "placeholder", ""))
        return found


TABS = (
    ("Today", HOME),
    ("Watching", WATCHES),
    ("Money", FLIPS),
    ("Radar", RADAR),
    ("⚙", SETTINGS),
)


def parts(state: str, count: int, maxsplit: int = -1) -> list[str]:
    """A state's '|'-separated fields, padded with empty strings."""
    fields = state.split("|", maxsplit)
    return [*fields, *[""] * count][:count]


def tab_of(state: str) -> str:
    return state.split("|", 1)[0]


def nav_row(
    v: Viewer, section: str | None, back: str | None = None, *, current: str | None = None
) -> list[discord.ui.Item[Any]]:
    """The bottom row: the five sections, the one you're in highlighted.

    Inside a section (a product opened from Watching, Health under ⚙), that section's button is
    the way back and says so: "◀ Watching". On a section's own screen it's disabled.
    """
    items: list[discord.ui.Item[Any]] = []
    for label, state in TABS:
        if state == FLIPS and not v.valuations:
            continue
        inside = section is not None and tab_of(state) == section
        primary = discord.ButtonStyle.primary
        if inside and back and back != current:
            items.append(button(f"◀ {label}", "back", back, row=4, style=primary))
            continue
        items.append(
            button(
                label,
                "go",
                state,
                row=4,
                style=primary if inside else discord.ButtonStyle.secondary,
                disabled=state == current,
            )
        )
    return items


def product_state(variant_id: int, back: str) -> str:
    """A product screen remembering where it was opened from (Home if that's too long)."""
    state = f"p|{variant_id}|{back}"
    longest = f"{PREFIX}:unmute:{state}"  # the longest verb used on a product screen
    return state if len(longest) <= 100 else f"p|{variant_id}|{HOME}"


def split_product(state: str) -> tuple[int, str]:
    _, variant, back = parts(state, 3, maxsplit=2)
    if not variant.isdigit():
        raise Denied("That product link is broken. Open it again.")
    return int(variant), back or HOME


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _muted(watch: Watch, now: datetime) -> bool:
    return watch.muted_until is not None and _aware(watch.muted_until) > now


def shown_regions(v: Viewer) -> list[str]:
    return v.ctx.settings.unifi.shown_regions


# What Home and Radar show by default: changes you'd act on (not ETA shuffles or flapping).
IMPORTANT_KINDS = (
    EventKind.BACK_IN_STOCK.value,
    EventKind.EARLY_ACCESS.value,
    EventKind.NEW_LISTING.value,
    EventKind.RELISTED.value,
    EventKind.PRICE_CHANGE.value,
)
EVERYTHING = "all"  # radar kind: every change


def _place(listing: Listing) -> str:
    return place_name(listing.source, listing.region)


def _name(row: Any) -> str:
    """A row's product as a list shows it (see item_name)."""
    return item_name(row.variant.sku, row.product.name)


_STATUS_ORDER = {
    StockStatus.IN_STOCK: 0,
    StockStatus.LOW_STOCK: 0,
    StockStatus.COMING_SOON: 1,
    StockStatus.OUT_OF_STOCK: 2,
    StockStatus.UNKNOWN: 3,
}


def by_status(rows: list[Any]) -> list[Any]:
    """In stock first, then coming soon, sold out, and unknown; by name within each."""
    return sorted(
        rows, key=lambda r: (_STATUS_ORDER.get(StockStatus(r.listing.status), 3), _name(r).lower())
    )


def _status_emoji(status: str) -> str:
    return status_text(StockStatus(status)).split(" ")[0]


# ── shared lookups ─────────────────────────────────────────────────────────


async def resolve(ctx: TrackerContext, text: str, region: str | None) -> Resolved:
    """A SKU, product name, or store URL → listings (fetching unknown URLs on demand)."""
    return await resolve_listings(
        ctx.sessions,
        text,
        region,
        poll_unifi=ctx.unifi.poll_product,
        add_retail_url=ctx.retail.add_url if ctx.retail is not None else None,
    )


async def stock_embed(ctx: TrackerContext, rows: list[ListingRow]) -> discord.Embed:
    first = rows[0]
    embed = discord.Embed(title=first.product.name[:256], url=first.listing.url, color=BLUE)
    now = datetime.now(UTC)
    async with ctx.sessions() as session:
        histories = {r.listing.id: await stock_history(session, r.listing.id) for r in rows[:20]}
        history = await recent_observations(session, first.listing.id, limit=30)
        ranges = await price_ranges(session, [r.listing.id for r in rows[:20]], now)
    for row in rows[:20]:
        listing = row.listing
        problem = unreadable(listing)
        lines = [
            problem
            or status_text(StockStatus(listing.status))
            + f" · {format_cents(listing.price_cents, listing.currency)}"
        ]
        if note := price_note(listing, ranges.get(listing.id)):
            lines.append(note)
        lines.extend(history_lines(listing, histories[listing.id], now))
        if listing.restock_eta and listing.status != StockStatus.IN_STOCK:
            lines.append(f"Restock ETA {listing.restock_eta.isoformat()}")
        if listing.is_early_access:
            lines.append("⚡ Early Access")
        seen = (
            f"In stock {ts(listing.last_in_stock_at)}"
            if listing.last_in_stock_at
            else "Never seen in stock"
        )
        lines.append(f"{seen} · checked {ts(listing.last_checked_at)}")
        embed.add_field(
            name=_place(listing)[:256],
            value="\n".join(lines),
            inline=False,
        )
    # Oldest first, keeping a row only when what it shows changed (quantity or ETA changes look
    # identical here), so each line is when that state began.
    changes: list[str] = []
    previous = None
    for o in reversed(history):
        price = format_cents(o.price_cents, first.listing.currency)
        shown = f"{status_text(StockStatus(o.status))} · {price}"
        if shown != previous:
            changes.append(f"{ts(o.observed_at)} {shown}")
        previous = shown
    if changes:
        embed.add_field(
            name=f"Recent changes · {_place(first.listing)}",
            value="\n".join(reversed(changes[-6:])),
            inline=False,
        )
    product = first.product
    embed.set_footer(
        text=f"{first.variant.sku} · {category_name(product.category)} · {product.brand}"
    )
    return embed


PRICE_DAYS = 90


async def price_ranges(
    session: Any, listing_ids: list[int], now: datetime
) -> dict[int, tuple[int, int]]:
    """Lowest and highest recorded price per listing over the last PRICE_DAYS days."""
    if not listing_ids:
        return {}
    rows = await session.execute(
        select(
            StockObservation.listing_id,
            func.min(StockObservation.price_cents),
            func.max(StockObservation.price_cents),
        )
        .where(
            StockObservation.listing_id.in_(listing_ids),
            StockObservation.observed_at >= now - timedelta(days=PRICE_DAYS),
            StockObservation.price_cents.is_not(None),
        )
        .group_by(StockObservation.listing_id)
    )
    return {listing_id: (low, high) for listing_id, low, high in rows.all()}


def price_note(listing: Listing, price_range: tuple[int, int] | None) -> str | None:
    """'Lowest in 90 days' when it's a real low, or what the low was when it isn't."""
    price = listing.price_cents
    if price is None or price_range is None:
        return None
    low, high = price_range
    if price <= low and high > price:
        return f"📉 Lowest price in {PRICE_DAYS} days"
    if low < price:
        return f"Was {format_cents(low, listing.currency)} at its lowest ({PRICE_DAYS} days)"
    return None


async def profit_embed(ctx: TrackerContext, variant_id: int, *, refresh: bool) -> discord.Embed:
    live = None
    if refresh and ctx.market.collecting:
        live = (await ctx.market.collect(variant_id)).items
    async with ctx.sessions() as session:
        variant = await session.get(Variant, variant_id)
        valuation = await session.get(Valuation, variant_id)
        comps = await variant_comps(session, variant_id, limit=8)
        product = await session.get(Product, variant.product_id) if variant else None
        trend = await ebay_trend(session, variant_id)
    if variant is None:
        raise Denied("That product is gone.")
    return value_embed(
        variant, product, valuation, comps, ctx.settings.market, live=live, trend=trend
    )


async def check_now(ctx: TrackerContext, rows: list[ListingRow]) -> None:
    """Poll these listings right away and deliver any alerts."""
    pages = {
        (r.listing.region, slug)
        for r in rows
        if r.listing.source == SourceKey.UNIFI and (slug := slug_from_url(r.listing.url))
    }
    for region, slug in pages:
        await ctx.unifi.poll_product(region, slug)
    for row in rows:
        if row.listing.source != SourceKey.UNIFI and ctx.retail is not None:
            await ctx.retail.poll(row.listing.id, row.listing.url, SourceKey(row.listing.source))
    await ctx.dispatcher.dispatch()


def event_line(event: RadarEvent, repeats: int = 1) -> str:
    emoji, label, _ = event_style(event)
    title = item_name(event.sku, event.product_name)
    name = f"[{title}]({event.url})" if event.url else title
    where = f" {tag}" if (tag := region_tag(event.region)) else ""
    change = (
        f" · {event.old_value or '—'} → {event.new_value or '—'}"
        if event.kind in (EventKind.PRICE_CHANGE, EventKind.RESTOCK_ETA)
        else ""
    )
    more = f" · {repeats} changes" if repeats > 1 else ""
    return f"{ts(event.occurred_at)} {emoji} {label} · {name}{where}{change}{more}"


_IN_AND_OUT = frozenset({EventKind.BACK_IN_STOCK, EventKind.SOLD_OUT, EventKind.STATUS_CHANGE})


def collapse(events: list[RadarEvent]) -> list[tuple[RadarEvent, int]]:
    """Newest first, one line per listing for in/out flapping and for repeats of one change."""
    lines: list[tuple[RadarEvent, int]] = []
    index: dict[tuple[Any, ...], int] = {}
    for event in events:
        family = (
            ("stock",)
            if event.kind in _IN_AND_OUT
            else (event.kind, event.old_value, event.new_value)
        )
        key = (event.listing_id if event.listing_id is not None else -event.id, *family)
        if key in index:
            first, count = lines[index[key]]
            lines[index[key]] = (first, count + 1)
        else:
            index[key] = len(lines)
            lines.append((event, 1))
    return lines


async def _variant_ids(ctx: TrackerContext, listing_ids: set[int]) -> dict[int, int]:
    if not listing_ids:
        return {}
    async with ctx.sessions() as session:
        pairs = await session.execute(
            select(Listing.id, Listing.variant_id).where(Listing.id.in_(listing_ids))
        )
    return dict(pairs.all())


def open_menu(
    placeholder: str, back: str, products: list[tuple[int, str, str | None]], *, row: int
) -> list[discord.ui.Item[Any]]:
    """'Open …' menu: (variant id, label, description), first mention of each product wins."""
    seen: set[int] = set()
    options = []
    for variant_id, label, description in products:
        if variant_id in seen:
            continue
        seen.add(variant_id)
        options.append(option(label, str(variant_id), description))
    return [menu(placeholder, "open", back, options, row=row)] if options else []


# ── member screens ─────────────────────────────────────────────────────────


async def home_screen(v: Viewer, state: str = HOME) -> Screen:
    now = datetime.now(UTC)
    month_start, month_name = this_month(now, v.ctx.settings.app.timezone)
    async with v.ctx.sessions() as session:
        rows = await watch_rows(session, v.user_id, regions=shown_regions(v))
        loaded = await load_events(
            session,
            pending_only=False,
            limit=60,
            kinds=IMPORTANT_KINDS,
            regions=shown_regions(v),
        )
        events = collapse(loaded)[:5]
        upcoming = await upcoming_restocks(
            session,
            now.date(),
            30,
            regions=shown_regions(v),
            variant_ids={r.variant.id for r in rows},
        )
        month = totals(await sales_since(session, month_start)) if v.owner else None
        # The drop detector's own list (watched or not), so this matches what it checks.
        snatched = (
            list(
                dict.fromkeys(
                    item_name(sku, name)
                    for sku, name in await session.execute(
                        select(Variant.sku, Product.name)
                        .join(Listing, Listing.variant_id == Variant.id)
                        .join(Product, Variant.product_id == Product.id)
                        .where(Listing.snatch.is_(True))
                        .order_by(Variant.sku)
                    )
                )
            )
            if v.owner
            else []
        )
    blind = [r for r in rows if unreadable(r.listing)]
    buyable = [r for r in rows if StockStatus(r.listing.status).is_available and r not in blind]
    lines = ["**In stock now**"]
    if buyable:
        lines += [
            f"{_status_emoji(r.listing.status)} **{_name(r)}** · "
            f"{format_cents(r.listing.price_cents, r.listing.currency)}"
            for r in buyable[:5]
        ]
    elif rows:
        lines.append(f"Nothing you watch is in stock ({len(rows)} watched).")
    else:
        lines.append("You're not watching anything yet. **Find a product** to start.")
    if blind:
        lines.append(f"⚠️ {len(blind)} store page(s) can't be read (see Watching)")
    if v.owner:
        lines += ["", f"**⚡ Snatch list** ({len(snatched)}/{SNATCH_LIMIT})"]
        if snatched:
            note = await snatch_note(v)
            lines.append(", ".join(snatched) + (f"\n{note.split(':** ', 1)[-1]}" if note else ""))
        else:
            lines.append("Empty. Press **⚡ Snatch** on a product to check it every few seconds.")
    if upcoming:
        lines += ["", "**Next restocks** (announced by the store)"]
        lines += [f"`{r.listing.restock_eta:%b %d}` **{_name(r)}**" for r in upcoming[:5]]
    if month is not None:
        lines += ["", f"**{month_name}**"]
        lines.append(
            f"{format_cents(month.profit_cents)} profit from {month.sales} sale"
            f"{'s' if month.sales != 1 else ''}"
            if month.sales
            else "No sales recorded yet (Money → Sales and profit)."
        )
    if events:
        lines += ["", "**Latest**", *(event_line(e, n) for e, n in events[:3])]
    embed = discord.Embed(title="Today", description="\n".join(lines)[:4000], color=BLUE)
    embed.set_footer(text=f"Only you can see this · {now:%H:%M} UTC")
    items: list[discord.ui.Item[Any]] = [
        button("🔍 Find a product", "find", HOME, row=0, style=discord.ButtonStyle.primary),
    ]
    items += open_menu(
        "Open a watch that's in stock…",
        HOME,
        [(r.variant.id, f"{_name(r)} · {_place(r.listing)}", r.product.name) for r in buyable],
        row=1,
    )
    return Screen(embed, items + nav_row(v, HOME, current=HOME))


def everything_menu(subscription: Watch | None, regions: list[str]) -> Nav:
    current = "off"
    if subscription is not None:
        chosen = parse_regions(subscription.regions)
        current = "all" if chosen is None else ",".join(sorted(chosen))
    if len(regions) == 1:
        current = "off" if current == "off" else "all"
        choices = [("off", "Off"), ("all", "On")]
    else:
        choices = [("off", "Off"), ("all", "Every region")]
        choices += [(r, f"{r.upper()} stores only") for r in regions]
    return menu(
        f"Ping me for every important alert: {everything_text(subscription, regions)}",
        "every",
        WATCHES,
        [
            option(f"Every important alert: {label}", value, default=value == current)
            for value, label in choices
        ],
        row=0,
    )


async def watches_screen(v: Viewer, state: str = WATCHES) -> Screen:
    now = datetime.now(UTC)
    async with v.ctx.sessions() as session:
        rows = by_status(await watch_rows(session, v.user_id, regions=shown_regions(v)))
        subscription = await subscription_for(session, v.user_id, v.guild_id)
    embed = watches_embed(rows, now, subscription, shown_regions(v))
    regions = shown_regions(v)
    items: list[discord.ui.Item[Any]] = (
        [everything_menu(subscription, regions)] if len(regions) > 1 else []
    )
    items += open_menu(
        "Open a watch to change it…",
        WATCHES,
        [
            (
                r.variant.id,
                f"{_name(r)} · {_place(r.listing)}",
                f"{status_text(StockStatus(r.listing.status))} · {r.product.name}",
            )
            for r in rows
        ],
        row=1,
    )
    if len(regions) == 1:
        on = subscription is not None
        items.append(
            button(
                "🔔 Ping me for everything: on" if on else "🔕 Ping me for everything: off",
                "evtog",
                WATCHES,
                row=2,
                style=discord.ButtonStyle.success if on else discord.ButtonStyle.secondary,
            )
        )
    if any(not _muted(r.watch, now) for r in rows):
        items.append(button(f"Mute all {MUTE_HOURS}h", "muteall", WATCHES, row=2))
    if any(_muted(r.watch, now) for r in rows):
        items.append(button("Unmute all", "unmuteall", WATCHES, row=2))
    return Screen(embed, items + nav_row(v, WATCHES, current=WATCHES))


def split_flips(state: str) -> tuple[bool, int, str]:
    _, buyable, minimum, category = parts(state, 4)
    return buyable == "1", int(minimum) if minimum.isdigit() else 0, category


def flips_state(buyable: bool, minimum: int, category: str) -> str:
    return f"flips|{int(buyable)}|{minimum}|{category}"


async def flips_screen(v: Viewer, state: str = FLIPS) -> Screen:
    v.need_valuations()
    buyable, minimum, category = split_flips(state)
    async with v.ctx.sessions() as session:
        rows = await opportunities(
            session,
            limit=15,
            min_profit_cents=minimum * 100 or None,
            available_only=buyable,
            category=category or None,
        )
        categories = [
            c
            for c in await session.scalars(
                select(Product.category)
                .join(Variant, Variant.product_id == Product.id)
                .join(Valuation, Valuation.variant_id == Variant.id)
                .where(Valuation.flip_net_cents.is_not(None), Product.category.is_not(None))
                .distinct()
                .order_by(Product.category)
            )
            if c
        ]
        now = datetime.now(UTC)
        month_start, month_name = this_month(now, v.ctx.settings.app.timezone)
        month = totals(await sales_since(session, month_start)) if v.owner else None
    settings = v.ctx.settings.market
    if rows:
        description = paginate([opportunity_line(i, r) for i, r in enumerate(rows, start=1)])
    elif buyable or minimum or category:
        description = "No flips match these filters."
    elif v.ctx.market.collecting:
        description = "No flips yet. Prices are still being collected from eBay."
    else:
        description = "No flips yet. eBay isn't set up (EBAY_CLIENT_ID / EBAY_CLIENT_SECRET)."
    if month is not None:
        made = (
            f"{format_cents(month.profit_cents)} profit from {month.sales} sale"
            f"{'s' if month.sales != 1 else ''}"
            if month.sales
            else "no sales recorded yet"
        )
        description = f"**{month_name}:** {made}\n\n**Best flips**\n{description}"
    embed = discord.Embed(title="Money", description=description[:4000], color=GOLD)
    costs = [
        f"{settings.fee_rate:.1%} + {format_cents(settings.fixed_fee_cents)} fees",
        f"{format_cents(settings.outbound_shipping_cents)} shipping",
    ]
    if settings.purchase_tax_rate:
        costs.append(f"{settings.purchase_tax_rate:.1%} tax")
    embed.set_footer(
        text=f"Ranked by profit and confidence · net after {', '.join(costs)} · "
        "open one for the breakdown"
    )
    items = open_menu(
        "Open a flip…",
        state,
        [
            (r.variant.id, f"{i}. {_name(r)}", f"{format_cents(r.valuation.flip_net_cents)} · "
             f"{r.product.name}")
            for i, r in enumerate(rows, start=1)
        ],
        row=0,
    )  # fmt: skip
    current = f"{int(buyable)}|{minimum}"
    filters = [option(label, value, default=value == current) for value, label in FLIP_FILTERS]
    if not any(o.default for o in filters):
        filters.insert(0, option(f"Custom: {minimum}+", current, default=True))
    items.append(menu("Show…", "ff", state, filters, row=1))
    if categories:
        items.append(
            menu(
                "Category…",
                "fc",
                state,
                [option("Every category", "*", default=not category)]
                + [
                    option(category_name(c), c, default=c == category)
                    for c in categories[: _OPTIONS - 1]
                ],
                row=2,
            )
        )
    if v.owner:
        items.append(
            button("💰 Sales and profit", "go", SALES, row=3, style=discord.ButtonStyle.primary)
        )
    return Screen(embed, items + nav_row(v, "flips", current=state))


# ── sales ledger (owner) ───────────────────────────────────────────────────

SALES = "sales"


def _money_lines(t: Totals) -> str:
    if not t.sales:
        return "No sales."
    roi = f" ({t.roi:.0%})" if t.roi is not None else ""
    label = f" · labels {format_cents(t.label_cents)}" if t.label_cents else ""
    return (
        f"Profit **{format_cents(t.profit_cents)}**{roi}\n"
        f"{t.sales} sale{'s' if t.sales != 1 else ''} · {t.units} unit{'s' if t.units != 1 else ''}"
        f"\nSold {format_cents(t.revenue_cents)} · fees {format_cents(t.fees_cents)} · "
        f"cost {format_cents(t.cost_cents)}{label}"
    )


async def sales_screen(v: Viewer, state: str = SALES) -> Screen:
    v.need(Role.OWNER)
    now = datetime.now(UTC)
    month_start, month_name = this_month(now, v.ctx.settings.app.timezone)
    async with v.ctx.sessions() as session:
        everything = await sales_since(session)
        rows = await recent_sales(session, limit=10)
        watched = await watch_rows(session, v.user_id, regions=shown_regions(v))
        flips = await opportunities(session, limit=15)
    sellable = [(r.variant.id, _name(r), r.product.name) for r in watched]
    sellable += [(r.variant.id, _name(r), r.product.name) for r in flips]
    embed = discord.Embed(title="Sales and profit", color=BLUE)
    if not everything:
        embed.description = (
            "No sales yet. Pick the product in **Record a sale for…** below: what it sold "
            "for, what eBay took and what you paid. FlipScout works out the profit."
        )
    else:
        month = totals([s for s in everything if _aware(s.sold_at) >= month_start])
        total = totals(everything)
        embed.add_field(name=month_name, value=_money_lines(month))
        embed.add_field(name="All time", value=_money_lines(total))
        if (bias := total.estimate_bias) is not None:
            word = "high" if bias > 0 else "low"
            embed.add_field(
                name="FlipScout's estimates",
                value=(
                    f"Expected {format_cents(total.estimated_cents)}, you made "
                    f"{format_cents(total.actual_cents)}: {abs(bias):.0%} too {word} "
                    f"({total.compared} sale{'s' if total.compared != 1 else ''})"
                ),
                inline=False,
            )
        lines = []
        for row in rows:
            s = row.sale
            label = f" · label {format_cents(s.label_cents)}" if s.label_cents else ""
            lines.append(
                f"`{_aware(s.sold_at):%b %d}` **{item_name(row.sku, row.name)}** ×{s.units} · "
                f"sold {format_cents(s.sale_cents)} · fees {format_cents(s.fees_cents)} · "
                f"cost {format_cents(s.cost_cents)}{label} → **{format_cents(s.profit_cents)}**"
            )
        while len("\n".join(lines)) > 1024:  # Discord's field limit: drop whole lines
            lines.pop()
        embed.add_field(name="Recent", value="\n".join(lines), inline=False)
        embed.set_footer(text="Profit = sold − eBay fees − what you paid − shipping label")
    items: list[discord.ui.Item[Any]] = []
    if rows:
        items.append(
            menu(
                "Remove a sale recorded by mistake…",
                "sdel",
                state,
                [
                    option(
                        f"{_aware(r.sale.sold_at):%b %d} {item_name(r.sku, r.name)} "
                        f"×{r.sale.units}",
                        str(r.sale.id),
                        f"Sold {format_cents(r.sale.sale_cents)} · profit "
                        f"{format_cents(r.sale.profit_cents)}",
                    )
                    for r in rows
                ],
                row=0,
            )
        )
    if sellable:
        seen: set[int] = set()
        options = []
        for variant_id, label, name in sellable:
            if variant_id not in seen and len(options) < _OPTIONS:
                seen.add(variant_id)
                options.append(option(label, str(variant_id), name))
        picked = parts(state, 2)[1]
        for o in options:
            o.default = o.value == picked
        items.append(menu("Record a sale for…", "salepick", SALES, options, row=1))
        chosen = next((o for o in options if o.value == picked), None)
        if chosen is not None:
            items.append(
                button(
                    f"Record a sale: {chosen.label[:60]}…",
                    "sale",
                    product_state(int(picked), SALES),
                    row=2,
                    style=discord.ButtonStyle.success,
                )
            )
    return Screen(embed, items + nav_row(v, "flips", FLIPS))


def split_radar(state: str) -> tuple[str, str]:
    _, kind, region = parts(state, 3)
    return kind, region


async def radar_screen(v: Viewer, state: str = RADAR) -> Screen:
    kind, region = split_radar(state)
    products: list[tuple[int, str, str | None]] = []
    if kind == UPCOMING:
        async with v.ctx.sessions() as session:
            rows = await upcoming_restocks(
                session, datetime.now(UTC).date(), 30, regions=shown_regions(v)
            )
        rows = [r for r in rows if not region or r.listing.region == region]
        lines = [
            f"`{r.listing.restock_eta:%b %d}` **{_name(r)}** {_place(r.listing)} · "
            f"{format_cents(r.listing.price_cents, r.listing.currency)}"
            for r in rows
        ]
        title = f"Radar · announced restocks, next 30 days ({len(rows)})"
        empty = "No restock dates announced."
        products = [
            (r.variant.id, f"{_name(r)} · {_place(r.listing)}", r.product.name) for r in rows
        ]
    else:
        if kind == EVERYTHING:
            kinds: list[str] | None = None
        elif kind:
            kinds = [kind]
        else:
            kinds = list(IMPORTANT_KINDS)
        async with v.ctx.sessions() as session:
            loaded = await load_events(
                session, pending_only=False, limit=200, kinds=kinds, regions=shown_regions(v)
            )
        grouped = collapse([e for e in loaded if not region or (e.region or "") == region])[:15]
        events = [e for e, _ in grouped]
        lines = [event_line(e, n) for e, n in grouped]
        if kind in EventKind:
            label = KIND_STYLE[EventKind(kind)][1]
        else:
            label = "Everything" if kind == EVERYTHING else "Important changes"
        title = f"Radar · {label}"
        empty = "Nothing on the radar yet."
        variants = await _variant_ids(v.ctx, {e.listing_id for e in events if e.listing_id})
        products = [
            (
                variants[e.listing_id],
                f"{item_name(e.sku, e.product_name)} · {place_name(e.source, e.region)}",
                e.product_name,
            )
            for e in events
            if e.listing_id in variants
        ]
    if region:
        title += f" · {region.upper()}"
    embed = discord.Embed(title=title, description=paginate(lines) or empty, color=BLUE)
    items = open_menu("Open a product…", state, products, row=0)
    shows = [
        option("Important changes", "*", "Restocks, Early Access, new and price", default=not kind),
        option(
            "Everything", EVERYTHING, "Also sold out and restock dates", default=kind == EVERYTHING
        ),
    ]
    shows += [
        option(label, k.value, default=k.value == kind) for k, (_, label, _) in KIND_STYLE.items()
    ]
    shows.append(option("Upcoming restocks", UPCOMING, "Announced dates", default=kind == UPCOMING))
    items.append(menu("What to show…", "rk", state, shows, row=1))
    regions = shown_regions(v)
    if len(regions) > 1:
        items.append(
            menu(
                "Region…",
                "rr",
                state,
                [option("Every region", "*", default=not region)]
                + [option(r.upper(), r, default=r == region) for r in regions],
                row=2,
            )
        )
    return Screen(embed, items + nav_row(v, "radar", current=state))


async def _my_watches(v: Viewer, listing_ids: list[int]) -> dict[int, Watch]:
    async with v.ctx.sessions() as session:
        return {
            w.listing_id: w
            for w in await session.scalars(
                select(Watch).where(
                    Watch.discord_user_id == v.user_id, Watch.listing_id.in_(listing_ids)
                )
            )
            if w.listing_id is not None
        }


def watch_summary(rows: list[ListingRow], watches: dict[int, Watch], now: datetime) -> str:
    watched = [r for r in rows if r.listing.id in watches]
    if not watched:
        return (
            "**Not watching.** Pick stores in the first menu to get pinged when they restock, "
            "go Early Access, or drop in price."
        )
    parts = [f"**Watching** {', '.join(_place(r.listing) for r in watched)}"]
    caps = {watches[r.listing.id].max_price_cents for r in watched}
    if caps != {None}:
        cap = next(c for c in caps if c is not None)
        parts.append(f"pings at or below {format_cents(cap, watched[0].listing.currency)}")
    muted = [watches[r.listing.id] for r in watched if _muted(watches[r.listing.id], now)]
    if muted:
        until = max(_aware(w.muted_until) for w in muted if w.muted_until)
        parts.append(f"🔕 muted until <t:{int(until.timestamp())}:R>")
    return " · ".join(parts)


def _watching_label(count: int) -> str:
    if not count:
        return "Watch: pick stores…"
    return f"Watching {count} store{'' if count == 1 else 's'}: change…"


async def product_screen(v: Viewer, state: str) -> Screen:
    variant_id, back = split_product(state)
    async with v.ctx.sessions() as session:
        rows = await variant_listings(session, variant_id, regions=shown_regions(v))
    if not rows:
        embed = discord.Embed(title="That product is gone", color=GREY)
        return Screen(embed, nav_row(v, tab_of(back), back))
    now = datetime.now(UTC)
    watches = await _my_watches(v, [r.listing.id for r in rows])
    regions = shown_regions(v)
    rows.sort(
        key=lambda r: (
            r.listing.id not in watches,
            not StockStatus(r.listing.status).is_available,
            regions.index(r.listing.region) if r.listing.region in regions else len(regions),
            r.listing.source,
        )
    )
    embed = await stock_embed(v.ctx, rows)
    embed.description = watch_summary(rows, watches, now)
    shown = rows[:_OPTIONS]
    items: list[discord.ui.Item[Any]] = [
        menu(
            _watching_label(len(watches)),
            "wsel",
            state,
            [
                option(
                    f"{_place(r.listing)} · {status_text(StockStatus(r.listing.status))}",
                    str(r.listing.id),
                    format_cents(r.listing.price_cents, r.listing.currency),
                    default=r.listing.id in watches,
                )
                for r in shown
            ],
            row=0,
            min_values=0,
            max_values=len(shown),
        )
    ]
    link = next(
        (
            r.listing.url
            for r in rows
            if r.listing.url and StockStatus(r.listing.status).is_available
        ),
        next((r.listing.url for r in rows if r.listing.url), None),
    )
    # Row 1: what you do most. Row 2: everything else, in one menu.
    if link:
        items.append(discord.ui.Button(label="Open at store ↗", url=link, row=1))
    snatchable = [r for r in rows if _snatchable(r.listing)] if v.owner else []
    if snatchable:
        on = any(r.listing.snatch for r in snatchable)
        if on and (note := await snatch_note(v)):
            embed.description = f"{embed.description}\n{note}"
        # The label says what pressing it does, so it can't be switched off by mistake.
        items.append(
            button(
                "⚡ Stop snatching" if on else "⚡ Snatch",
                "snatch",
                state,
                row=1,
                style=discord.ButtonStyle.secondary if on else discord.ButtonStyle.success,
            )
        )
    if v.valuations:
        items.append(button("Profit", "go", f"pp|{variant_id}|{back}", row=1))
    # Actions that open a form are buttons: a menu can't be picked again after the form is
    # dismissed, because Discord sends nothing for re-picking the option already shown.
    more: list[discord.SelectOption] = []
    if watches:
        muted = any(_muted(w, now) for w in watches.values())
        more += [
            option("Unmute", "unmute") if muted else option(f"Mute {MUTE_HOURS}h", "mute"),
            option("Send a test alert", "test", "See exactly what you'd get"),
        ]
        items.append(button("Target price…", "tgt", state, row=3))
    if v.admin:
        more.append(option("Check now", "chk", "Read the store page right away"))
    if v.owner:
        items.append(button("Record a sale…", "sale", state, row=3))
    if more:
        items.append(menu("More…", "pmore", state, more, row=2))
    return Screen(embed, items + nav_row(v, tab_of(back), back))


# What the product screen's More… menu runs, by choice.
_MORE = ("mute", "unmute", "test", "chk")


def _snatchable(listing: Listing) -> bool:
    """The drop detector checks the Ubiquiti US store."""
    return listing.source == SourceKey.UNIFI.value and listing.region == "us"


async def snatch_note(v: Viewer) -> str | None:
    lane = getattr(v.ctx, "fastlane", None)
    if lane is None:
        return None
    status = await lane.status()
    if status.fast:
        return f"⚡ **Snatch list:** checked every {FAST_SECONDS:g} seconds now ({status.reason})"
    return (
        f"⚡ **Snatch list:** checked every {SLOW_SECONDS:g} seconds now, every "
        f"{FAST_SECONDS:g} on weekdays 6am–6pm Pacific and near its restock date"
    )


async def profit_screen(v: Viewer, state: str, *, refresh: bool = False) -> Screen:
    v.need_valuations()
    variant_id, back = split_product(state)
    embed = await profit_embed(v.ctx, variant_id, refresh=refresh)
    items: list[discord.ui.Item[Any]] = []
    if v.owner and v.ctx.market.collecting:
        items.append(button("Refresh from eBay", "ebay", state, row=0))
    if v.owner:
        items.append(button("Record a sale…", "sale", state, row=0))
    return Screen(embed, items + nav_row(v, tab_of(back), f"p|{variant_id}|{back}"))


async def settings_screen(v: Viewer, state: str = SETTINGS) -> Screen:
    """⚙: everything that isn't day-to-day, one screen deep."""
    embed = discord.Embed(title="⚙ Settings", color=GREY)
    items: list[discord.ui.Item[Any]] = []
    if v.admin:
        g = v.guild
        embed.add_field(name="Alerts channel", value=_channel(g.alert_channel_id))
        embed.add_field(
            name="Radar channel",
            value=_channel(g.radar_channel_id) if g.radar_channel_id else "— (uses alerts)",
        )
        items += [
            button("Alerts and channels", "go", "server", row=0),
            button("Tools", "go", "tools", row=0),
            button("Health", "go", "health", row=1),
            button("Audit log", "go", "audit", row=1),
        ]
    if v.owner:
        items.append(button("Servers and access", "go", "access", row=1))
        version = v.ctx.settings.updates.version.strip()
        embed.add_field(name="Version", value=f"`{version[:7]}`" if version else "unknown")
        lane = getattr(v.ctx, "fastlane", None)
        if lane is not None:
            status = await lane.status()
            every = FAST_SECONDS if status.fast else SLOW_SECONDS
            embed.add_field(
                name="Drop detector",
                value=f"{status.items}/{SNATCH_LIMIT} products · every {every:g}s",
            )
        updater = getattr(v.bot, "updater", None)
        new = updater.available if updater is not None else None
        if (
            updater is not None
            and new is not None
            and new.head != updater.version
            and not updater.pending_request()
        ):
            label = f"Update to {new.head[:7]}"
            success = discord.ButtonStyle.success
            items.append(button(label, "upd", state, row=2, style=success))
    items.append(button("About and privacy", "go", "about", row=2))
    if not v.admin:
        embed.description = "Server settings are for server admins."
    return Screen(embed, items + nav_row(v, SETTINGS, current=SETTINGS))


async def about_screen(v: Viewer, state: str = "about") -> Screen:
    embed = discord.Embed(
        title="About FlipScout",
        color=BLUE,
        description=(
            "A private stock and price tracker run by this server's owner.\n\n"
            "**Using it:** `/flipscout` opens your home screen and `/stock` jumps straight to a "
            "product. On a product, pick the stores to watch; you're pinged when they restock, "
            "go Early Access, or drop in price. Everything you open is private to you.\n\n"
            "**What it stores about you:** your Discord user ID, the products you watch (with "
            "any target price), and your alert settings. It can't read messages, and only the "
            "bot's operator sees it."
        ),
    )
    items = [button("Delete my data", "go", "forget", row=0, style=discord.ButtonStyle.danger)]
    return Screen(embed, items + nav_row(v, SETTINGS, SETTINGS))


async def forget_screen(v: Viewer, state: str = "forget") -> Screen:
    embed = discord.Embed(
        title="Delete your data?",
        description="All your watches and alert settings, in every server. This can't be undone.",
        color=0xED4245,
    )
    items = [
        button("Yes, delete everything", "forgetyes", "", row=0, style=discord.ButtonStyle.danger),
        button("Cancel", "go", "about", row=0),
    ]
    return Screen(embed, items)


# ── server screens (admins) ────────────────────────────────────────────────


def _channel(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id else "—"


def _kind_label(kind: str) -> str:
    style = KIND_STYLE.get(EventKind(kind)) if kind in EventKind else None
    return style[1] if style else kind


async def server_screen(v: Viewer, state: str = "server") -> Screen:
    v.need(Role.SERVER_ADMIN)
    g = v.guild
    embed = discord.Embed(title=f"{g.name or 'This server'} · alerts", color=BLUE)
    embed.description = "Changes save as soon as you pick them."
    embed.add_field(name="Alerts channel", value=_channel(g.alert_channel_id))
    embed.add_field(
        name="Radar channel",
        value=_channel(g.radar_channel_id) + ("" if g.radar_channel_id else " (uses alerts)"),
    )
    embed.add_field(name="Pings", value=g.alert_mention or "No role")
    embed.add_field(
        name="Pings for",
        value=", ".join(sorted(_kind_label(k) for k in g.mention_kinds)) or "—",
        inline=False,
    )
    embed.add_field(name="Repeat cooldown", value=f"{g.cooldown_minutes:g} min")
    embed.add_field(name="Digest after", value=f"{g.digest_threshold} events")
    text = [discord.ChannelType.text, discord.ChannelType.news]
    mention = _ROLE_RE.fullmatch(g.alert_mention or "")
    items: list[discord.ui.Item[Any]] = [
        Nav(
            discord.ui.ChannelSelect(
                custom_id=cid("sch", "server"),
                channel_types=text,
                placeholder="Alerts channel",
                default_values=[discord.Object(g.alert_channel_id)] if g.alert_channel_id else [],
            ),
            row=0,
        ),
        Nav(
            discord.ui.ChannelSelect(
                custom_id=cid("srd", "server"),
                channel_types=text,
                placeholder="Radar channel (empty: the alerts channel)",
                min_values=0,
                default_values=[discord.Object(g.radar_channel_id)] if g.radar_channel_id else [],
            ),
            row=1,
        ),
        Nav(
            discord.ui.RoleSelect(
                custom_id=cid("srl", "server"),
                placeholder="Role to ping on important alerts (empty: none)",
                min_values=0,
                default_values=[discord.Object(int(mention[1]))] if mention else [],
            ),
            row=2,
        ),
        menu(
            "Ping for…",
            "sk",
            "server",
            [
                option(label, k.value, default=k.value in g.mention_kinds)
                for k, (_, label, _) in KIND_STYLE.items()
            ],
            row=3,
            min_values=0,
            max_values=len(KIND_STYLE),
        ),
    ]
    return Screen(embed, items + nav_row(v, SETTINGS, SETTINGS))


async def tools_screen(v: Viewer, state: str = "tools") -> Screen:
    v.need(Role.SERVER_ADMIN)
    g = v.guild
    embed = discord.Embed(title=f"{g.name or 'This server'} · tools", color=BLUE)
    embed.add_field(
        name="Admin role",
        value=f"<@&{g.admin_role_id}>" if g.admin_role_id else "Manage Server only",
    )
    embed.add_field(name="Resale valuations", value="shown" if g.show_valuations else "hidden")
    items: list[discord.ui.Item[Any]] = [
        Nav(
            discord.ui.RoleSelect(
                custom_id=cid("sar", "tools"),
                placeholder="Admin role (empty: Manage Server only)",
                min_values=0,
                default_values=[discord.Object(g.admin_role_id)] if g.admin_role_id else [],
            ),
            row=0,
        ),
        button("Send a test alert here", "stest", "tools", row=1),
        button("Delete old bot messages", "sclean", "tools", row=1),
        button("Alert timing…", "stime", "server", row=2),
    ]
    if v.owner:
        label = "Hide valuations here" if g.show_valuations else "Show valuations here"
        items.append(button(label, "sval", "tools", row=3))
        items.append(button("Servers and access", "go", "access", row=3))
        if v.ctx.market.collecting:
            items.append(button("Price the store against eBay…", "sscan", "tools", row=3))
    return Screen(embed, items + nav_row(v, SETTINGS, SETTINGS))


async def health_screen(v: Viewer, state: str = "health") -> Screen:
    v.need(Role.SERVER_ADMIN)
    now = datetime.now(UTC)
    async with v.ctx.sessions() as session:
        stats = await tracker_stats(session, now, regions=shown_regions(v))
    embed = discord.Embed(title="Health", color=0x57F287, timestamp=now)
    embed.add_field(name="Uptime", value=str(now - v.ctx.started_at).split(".")[0])
    version = v.ctx.settings.updates.version.strip()
    embed.add_field(name="Version", value=f"`{version[:7]}`" if version else "unknown")
    embed.add_field(name="Watches", value=f"{stats.watches} · {stats.subscribers} subscribers")
    embed.add_field(
        name="Events", value=f"{stats.events_24h} in 24h · {stats.pending_events} pending"
    )
    for region in sorted({region for region, _ in stats.status_counts}):
        counts = {s: n for (r, s), n in stats.status_counts.items() if r == region}
        lines = [f"{status_text(StockStatus(s))}: {n}" for s, n in sorted(counts.items())]
        lines.append(f"Last check {ts(stats.last_checked.get(region))}")
        embed.add_field(name=f"{region.upper()} ({sum(counts.values())})", value="\n".join(lines))
    mono = time.monotonic()  # the scheduler's clock
    jobs = []
    for job in v.ctx.scheduler.jobs.values():
        when = "running" if job.running else f"next in {max(0, int(job.next_run - mono))}s"
        health = f" · ⚠️ {job.failures} failures" if job.failures else ""
        jobs.append(f"`{job.name}` {job.runs} runs · {when}{health}")
    lane = getattr(v.ctx, "fastlane", None)
    if lane is not None:
        status = await lane.status()
        every = FAST_SECONDS if status.fast else SLOW_SECONDS
        embed.add_field(
            name="Drop detector",
            value=(
                f"{status.items}/{SNATCH_LIMIT} products · every {every:g}s ({status.reason})\n"
                f"{lane.checks} checks since start · {lane.changes} came back changed"
            ),
            inline=False,
        )
    embed.add_field(name="Jobs", value="\n".join(jobs)[:1024] or "—", inline=False)
    items = [button("Refresh", "go", "health", row=3)]
    updater = getattr(v.bot, "updater", None)
    if v.owner and updater is not None:
        pending = updater.pending_request()
        new = updater.available
        if pending:
            embed.add_field(name="Update", value=f"Updating to `{pending[:7]}`…", inline=False)
        elif new is not None and new.head != updater.version:
            count = f"{new.ahead_by} new commit{'s' if new.ahead_by != 1 else ''}"
            embed.add_field(name="Update", value=f"{count} on GitHub", inline=False)
            label = f"Update to {new.head[:7]}"
            items.append(button(label, "upd", "health", row=3, style=discord.ButtonStyle.success))
    return Screen(embed, items + nav_row(v, SETTINGS, SETTINGS))


async def audit_screen(v: Viewer, state: str = "audit") -> Screen:
    v.need(Role.SERVER_ADMIN)
    scope = None if v.owner else v.guild_id
    async with v.ctx.sessions() as session:
        entries = await recent_audit(session, limit=20, guild_id=scope)
    text = "\n".join(f"`{describe(e)}`"[:300] for e in entries) or "No entries."
    embed = discord.Embed(title="Audit log", description=text[:4000], color=GREY)
    if v.owner:
        embed.set_footer(text="Every server (you're the owner)")
    return Screen(embed, nav_row(v, SETTINGS, SETTINGS))


STATUS_ICON = {GuildStatus.APPROVED: "✅", GuildStatus.PENDING: "⏳", GuildStatus.BLOCKED: "⛔"}


async def access_screen(v: Viewer, state: str = "access") -> Screen:
    v.need(Role.OWNER)
    _, chosen, step = parts(state, 3)
    async with v.ctx.sessions() as session:
        rows = await list_guilds(session)
    lines = [
        f"{STATUS_ICON.get(GuildStatus(r.status), '?')} "
        f"**{discord.utils.escape_markdown(r.name or '?')}** `{r.guild_id}`"
        f"{' · valuations' if r.show_valuations else ''}"
        for r in rows
    ]
    embed = discord.Embed(title="Servers", description=paginate(lines, 40) or "None.", color=BLUE)
    items: list[discord.ui.Item[Any]] = []
    if rows:
        items.append(
            menu(
                "Choose a server…",
                "go",
                "access-pick",
                [
                    option(
                        f"{STATUS_ICON.get(GuildStatus(r.status), '')} {r.name or r.guild_id}",
                        f"access|{r.guild_id}",
                        r.guild_id,
                        default=r.guild_id == chosen,
                    )
                    for r in rows
                ],
                row=0,
            )
        )
    picked = next((r for r in rows if r.guild_id == chosen), None)
    content = None
    if picked is not None and step == "block":
        content = (
            f"Block **{discord.utils.escape_markdown(picked.name or picked.guild_id)}**? "
            "The bot leaves it and its members lose access."
        )
        items += [
            button(
                "Yes, block", "ablock", picked.guild_id, row=1, style=discord.ButtonStyle.danger
            ),
            button("Cancel", "go", f"access|{picked.guild_id}", row=1),
        ]
    elif picked is not None:
        items += [
            button(
                "Approve",
                "aok",
                picked.guild_id,
                row=1,
                style=discord.ButtonStyle.success,
                disabled=picked.status == GuildStatus.APPROVED,
            ),
            button(
                "Block…",
                "go",
                f"access|{picked.guild_id}|block",
                row=1,
                style=discord.ButtonStyle.danger,
                disabled=picked.status == GuildStatus.BLOCKED,
            ),
        ]
    return Screen(embed, items + nav_row(v, SETTINGS, SETTINGS), content)


SCREENS: dict[str, Callable[[Viewer, str], Awaitable[Screen]]] = {
    "home": home_screen,
    "watches": watches_screen,
    "flips": flips_screen,
    "radar": radar_screen,
    "p": product_screen,
    "pp": profit_screen,
    "about": about_screen,
    "forget": forget_screen,
    "server": server_screen,
    "tools": tools_screen,
    "health": health_screen,
    "settings": settings_screen,
    "sales": sales_screen,
    "audit": audit_screen,
    "access": access_screen,
}


async def render(v: Viewer, state: str) -> Screen:
    builder = SCREENS.get(tab_of(state), home_screen)
    return await builder(v, state)


# ── forms ──────────────────────────────────────────────────────────────────

Submit = Callable[[Viewer, list[str]], Awaitable[None]]


class Form(discord.ui.Modal):
    """A pop-up form; on submit, the same screen is redrawn with the change."""

    def __init__(
        self, title: str, viewer: Viewer, fields: list[discord.ui.TextInput[Any]], submit: Submit
    ) -> None:
        super().__init__(title=title, timeout=900)
        self.viewer = viewer
        self.inputs = fields
        self.submit = submit
        for field in fields:
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        viewer = replace(self.viewer, interaction=interaction)
        try:
            await self.submit(viewer, [str(f.value or "").strip() for f in self.inputs])
        except Denied as exc:
            await viewer.say(f"⚠️ {exc}")

    async def on_error(
        self, interaction: discord.Interaction[Any], error: Exception, /
    ) -> None:  # pragma: no cover - logged for the operator
        logger.exception("Form %s failed", self.title, exc_info=error)
        await replace(self.viewer, interaction=interaction).say(
            "⚠️ Something went wrong. The error was logged."
        )


def field(
    label: str,
    *,
    default: str = "",
    placeholder: str = "",
    required: bool = False,
    max_length: int = 100,
) -> discord.ui.TextInput[Any]:
    return discord.ui.TextInput(
        label=label,
        default=default or None,
        placeholder=placeholder or None,
        required=required,
        max_length=max_length,
    )


def _number(text: str, low: float, high: float, what: str) -> float:
    try:
        value = float(text.replace(",", ""))
    except ValueError:
        raise Denied(f"{what} must be a number.") from None
    if not low <= value <= high:
        raise Denied(f"{what} must be between {low:g} and {high:g}.")
    return value


# ── actions ────────────────────────────────────────────────────────────────

Handler = Callable[[Viewer, str, list[Any]], Awaitable[None]]
HANDLERS: dict[str, Handler] = {}


def handles(*verbs: str) -> Callable[[Handler], Handler]:
    def register(handler: Handler) -> Handler:
        for verb in verbs:
            HANDLERS[verb] = handler
        return handler

    return register


async def dispatch(
    interaction: discord.Interaction[Any], verb: str, state: str, values: list[Any]
) -> None:
    handler = HANDLERS.get(verb)
    if handler is None:
        await interaction.response.send_message(
            "That button is from an older version. Run /flipscout again.", ephemeral=True
        )
        return
    viewer = await viewer_for(interaction)
    if viewer is None:
        return
    viewer.verb = verb
    try:
        await handler(viewer, state, values)
    except Denied as exc:
        await viewer.say(f"⚠️ {exc}")
    except Exception:
        logger.exception("Screen action %s (%s) failed", verb, state)
        await viewer.say("⚠️ Something went wrong. The error was logged.")


@handles("pmore")
async def product_more(v: Viewer, state: str, values: list[Any]) -> None:
    """The product's More… menu: run the chosen action as if its own button was pressed."""
    choice = str(values[0]) if values else ""
    if choice not in _MORE:
        raise Denied("That option is from an older version. Open the product again.")
    v.verb = choice
    await HANDLERS[choice](v, state, [])


@handles("go", "back")
async def go(v: Viewer, state: str, values: list[Any]) -> None:
    await v.show(await render(v, str(values[0]) if values else state))


@handles("open")
async def open_product(v: Viewer, back: str, values: list[Any]) -> None:
    await v.show(await product_screen(v, product_state(int(values[0]), back)))


@handles("detail")
async def detail(v: Viewer, listing_id: str, values: list[Any]) -> None:
    """From a public alert: open the product privately (a new message, not an edit)."""
    variants = await _variant_ids(v.ctx, {int(listing_id)} if listing_id.isdigit() else set())
    if not variants:
        raise Denied("That listing is gone.")
    await v.open(await product_screen(v, product_state(next(iter(variants.values())), HOME)))


@handles("ff")
async def flip_filter(v: Viewer, state: str, values: list[Any]) -> None:
    _, _, category = split_flips(state)
    buyable, _, minimum = str(values[0]).partition("|")
    await v.show(await flips_screen(v, flips_state(buyable == "1", int(minimum or 0), category)))


@handles("fc")
async def flip_category(v: Viewer, state: str, values: list[Any]) -> None:
    buyable, minimum, _ = split_flips(state)
    category = "" if values[0] == "*" else str(values[0])
    await v.show(await flips_screen(v, flips_state(buyable, minimum, category)))


@handles("rk", "rr")
async def radar_filter(v: Viewer, state: str, values: list[Any]) -> None:
    kind, region = split_radar(state)
    chosen = "" if values[0] == "*" else str(values[0])
    if v.verb == "rk":
        kind = chosen
    else:
        region = chosen
    await v.show(await radar_screen(v, f"radar|{kind}|{region}"))


@handles("every")
async def everything(v: Viewer, state: str, values: list[Any]) -> None:
    choice = str(values[0])
    async with v.ctx.sessions() as session, session.begin():
        await set_subscribed(session, v.user_id, choice != "off", v.guild_id)
        if choice != "off":
            await session.flush()
            regions = None if choice == "all" else choice
            await set_subscription_regions(session, v.user_id, regions, v.guild_id)
    await v.show(await watches_screen(v))


@handles("evtog")
async def everything_toggle(v: Viewer, state: str, values: list[Any]) -> None:
    async with v.ctx.sessions() as session:
        subscribed = await subscription_for(session, v.user_id, v.guild_id) is not None
    await everything(v, state, ["off" if subscribed else "all"])


@handles("muteall", "unmuteall")
async def mute_all(v: Viewer, state: str, values: list[Any]) -> None:
    muting = v.verb == "muteall"
    until = datetime.now(UTC) + timedelta(hours=MUTE_HOURS) if muting else None
    async with v.ctx.sessions() as session, session.begin():
        ids = [r.watch.id for r in await watch_rows(session, v.user_id)]
        count = await mute_watches(session, v.user_id, ids, until)
    done = (
        f"Muted {count} watch(es) for {MUTE_HOURS}h." if muting else f"Unmuted {count} watch(es)."
    )
    await v.show(await watches_screen(v), content=done)


async def _product_rows(v: Viewer, state: str) -> list[ListingRow]:
    variant_id, _ = split_product(state)
    async with v.ctx.sessions() as session:
        rows = await variant_listings(session, variant_id, regions=shown_regions(v))
    if not rows:
        raise Denied("That product is gone.")
    return rows


@handles("wsel")
async def watch_stores(v: Viewer, state: str, values: list[Any]) -> None:
    rows = await _product_rows(v, state)
    shown = {r.listing.id for r in rows[:_OPTIONS]}
    chosen = {int(x) for x in values} & shown
    current = await _my_watches(v, list(shown))
    caps = [w.max_price_cents for w in current.values() if w.max_price_cents]
    async with v.ctx.sessions() as session, session.begin():
        if chosen - set(current):
            new = sorted(chosen - set(current))
            await add_watches(session, v.user_id, new, caps[0] if caps else None, v.guild_id)
        if set(current) - chosen:
            await remove_watches(session, v.user_id, sorted(set(current) - chosen))
    if chosen == set(current):
        note = None
    elif chosen:
        note = f"🔔 Watching {len(chosen)} store(s)."
    else:
        note = "🔕 Not watching this any more."
    await v.show(await product_screen(v, state), content=note)


@handles("chk")
async def check(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.SERVER_ADMIN)
    rows = await _product_rows(v, state)
    await v.defer()
    await v.audit("stock.check", rows[0].variant.sku)
    await check_now(v.ctx, rows)
    await v.show(await product_screen(v, state), content="Checked just now.")


@handles("mute", "unmute")
async def mute_product(v: Viewer, state: str, values: list[Any]) -> None:
    rows = await _product_rows(v, state)
    muting = v.verb == "mute"
    watches = await _my_watches(v, [r.listing.id for r in rows])
    until = datetime.now(UTC) + timedelta(hours=MUTE_HOURS) if muting else None
    async with v.ctx.sessions() as session, session.begin():
        await mute_watches(session, v.user_id, [w.id for w in watches.values()], until)
    await v.show(await product_screen(v, state))


@handles("tgt")
async def target(v: Viewer, state: str, values: list[Any]) -> None:
    rows = await _product_rows(v, state)
    watches = await _my_watches(v, [r.listing.id for r in rows])
    if not watches:
        raise Denied("Watch at least one store first.")
    caps = [w.max_price_cents for w in watches.values() if w.max_price_cents]
    current = f"{caps[0] / 100:.2f}" if caps else ""

    async def submit(viewer: Viewer, answers: list[str]) -> None:
        cap = parse_money(answers[0]) if answers[0] else None
        if answers[0] and cap is None:
            raise Denied("Enter a price like 149.99, or leave it empty.")
        async with viewer.ctx.sessions() as session, session.begin():
            await add_watches(session, viewer.user_id, sorted(watches), cap, viewer.guild_id)
        note = f"Pings only at or below {format_cents(cap)}." if cap else "Pings at any price."
        await viewer.show(await product_screen(viewer, state), content=note)

    await v.interaction.response.send_modal(
        Form(
            "Target price",
            v,
            [
                field(
                    "Ping only at or below (empty: any price)",
                    default=current,
                    placeholder="149.99",
                )
            ],
            submit,
        )
    )


@handles("test")
async def test_alert(v: Viewer, state: str, values: list[Any]) -> None:
    rows = await _product_rows(v, state)
    watches = await _my_watches(v, [r.listing.id for r in rows])
    if not watches:
        raise Denied("Watch at least one store first.")
    first = next(watches[r.listing.id] for r in rows if r.listing.id in watches)
    await v.defer()
    async with v.ctx.sessions() as session:
        planned = await plan_watch_test(session, v.ctx.settings, first.id, user_id=v.user_id)
    if planned is None:
        raise Denied("That watch is gone.")
    link: str | None = None
    error: str | None = None
    try:
        link = await v.bot.post_test_alert(planned)
    except SampleAlertError as exc:
        error = str(exc)
    await v.audit(
        "watch.test",
        planned.sku,
        alert=planned.selected.key,
        sent=bool(link),
        error=error,
    )
    _, back = split_product(state)
    await v.show(Screen(watch_test_embed(planned, link, error), nav_row(v, tab_of(back), state)))


@handles("sale")
async def record_sale(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.OWNER)
    variant_id, _ = split_product(state)

    async with v.ctx.sessions() as session:
        listing = await retail_listing(session, variant_id)
    each = (
        estimate_cost(listing.price_cents, 1, v.ctx.settings.market)
        if listing is not None and listing.price_cents
        else None
    )

    async def submit(viewer: Viewer, answers: list[str]) -> None:
        price_text, units_text, fees_text, cost_text, label_text = answers
        price = parse_money(price_text)
        if price is None or price <= 0:
            raise Denied("Enter what the buyer paid for all units, like 1125.00.")
        units = int(_number(units_text or "1", 1, 50, "Units"))
        fees = _optional_money(fees_text, "eBay fees")
        cost = _optional_money(cost_text, "What you paid")
        label = _optional_money(label_text, "Shipping label") or 0
        async with viewer.ctx.sessions() as session:
            variant = await session.get(Variant, variant_id)
        if variant is None:
            raise Denied("That product is gone.")
        try:
            sale, _ = await viewer.ctx.market.record_sale(
                variant_id,
                price,
                units=units,
                fees_cents=fees,
                cost_cents=cost,
                label_cents=label,
                created_by=viewer.user_id,
            )
        except ValueError as exc:
            raise Denied("Enter what you paid: there's no store price to estimate it.") from exc
        await viewer.audit("sale.add", variant.sku, sold=price / 100, units=units)
        each_profit = format_cents(sale.profit_cents // units)
        await viewer.show(
            await sales_screen(viewer),
            content=(
                f"✅ Recorded {variant.sku} ×{units}: profit "
                f"**{format_cents(sale.profit_cents)}** ({each_profit} each)."
            ),
        )

    await v.interaction.response.send_modal(
        Form(
            "Record a sale",
            v,
            [
                field(
                    "Sold for, all units (before buyer's tax)", placeholder="1125.00", required=True
                ),
                field("Units in the sale", default="1"),
                field("eBay fees (blank: estimated)", placeholder="166.79"),
                field(
                    "What you paid, all units (blank: estimated)",
                    placeholder=(
                        f"About {format_cents(each)} each with tax and shipping"
                        if each
                        else "Store price + tax + shipping"
                    ),
                ),
                field("Your shipping label", placeholder="0"),
            ],
            submit,
        )
    )


_ZERO = re.compile(r"\$?\s*0+(?:\.0+)?")


def _optional_money(text: str, what: str) -> int | None:
    text = text.strip()
    if not text:
        return None
    if _ZERO.fullmatch(text):
        return 0  # a real answer, e.g. the buyer paid for the label
    value = parse_money(text)
    if value is None or value < 0:
        raise Denied(f"{what}: enter an amount like 12.50, or leave it blank.")
    return value


@handles("salepick")
async def pick_sale(v: Viewer, state: str, values: list[Any]) -> None:
    await v.show(await sales_screen(v, f"{SALES}|{int(values[0])}"))


@handles("sdel")
async def delete_sale(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.OWNER)
    async with v.ctx.sessions() as session, session.begin():
        variant_id = await remove_sale(session, int(values[0]))
    if variant_id is not None:
        await v.ctx.market.revalue([variant_id])
    await v.audit("sale.remove", str(values[0]))
    await v.show(await sales_screen(v), content="Removed that sale.")


@handles("ebay")
async def refresh_ebay(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.OWNER)
    await v.defer()
    await v.show(await profit_screen(v, state, refresh=True), content="Refreshed from eBay.")


@handles("find")
async def find(v: Viewer, back: str, values: list[Any]) -> None:
    async def submit(viewer: Viewer, answers: list[str]) -> None:
        await viewer.defer()
        found = await resolve(viewer.ctx, answers[0], None)
        if found.error or not found.rows:
            raise Denied(found.error or "Nothing found.")
        await viewer.show(
            await product_screen(viewer, product_state(found.rows[0].variant.id, back))
        )

    await v.interaction.response.send_modal(
        Form(
            "Find a product",
            v,
            [
                field(
                    "SKU, name, or store link",
                    placeholder="U7-Pro, Dream Machine SE, or a store URL",
                    required=True,
                    max_length=300,
                )
            ],
            submit,
        )
    )


@handles("forgetyes")
async def forget(v: Viewer, state: str, values: list[Any]) -> None:
    async with v.ctx.sessions() as session, session.begin():
        counts = await forget_user(session, v.user_id)
        # Logged without the member's identity: the point is to forget them.
        await audit(session, "member.forget", guild_id=v.interaction.guild_id, details=counts)
    await v.show(
        await about_screen(v), content=f"Done: removed {counts['watches']} watch(es) and settings."
    )


# ── server actions ─────────────────────────────────────────────────────────


async def _configure(v: Viewer, changes: dict[str, Any], back: str, note: str = "Saved.") -> None:
    allowed = ADMIN_FIELDS | ({"show_valuations"} if v.owner else frozenset())
    async with v.ctx.sessions() as session, session.begin():
        await save_config(
            session,
            v.guild_id,
            changes,
            allowed=frozenset(allowed),
            actor_id=v.user_id,
            actor_name=str(v.interaction.user),
        )
        fresh = await config_for(session, v.ctx.settings.discord, v.guild_id)
    viewer = replace(v, guild=fresh or v.guild)
    await viewer.show(await render(viewer, back), content=note)


def _can_post(channel: Any) -> bool:
    """Whether the bot can post embeds in a picked channel (unknown counts as yes)."""
    resolved = channel.resolve() if hasattr(channel, "resolve") else None
    if resolved is None:
        return True
    perms = resolved.permissions_for(resolved.guild.me) if resolved.guild.me else None
    return bool(perms and perms.send_messages and perms.embed_links)


@handles("sch", "srd")
async def set_channel(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.SERVER_ADMIN)
    key = "alert_channel_id" if v.verb == "sch" else "radar_channel_id"
    channel = values[0] if values else None
    note = "Saved."
    if channel is not None and not _can_post(channel):
        note = f"Saved, but I can't post embeds in {channel.mention}; fix its permissions."
    await _configure(v, {key: str(channel.id) if channel else None}, state, note)


@handles("srl")
async def set_mention(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.SERVER_ADMIN)
    await _configure(v, {"alert_mention": values[0].mention if values else None}, state)


@handles("sar")
async def set_admin_role(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.SERVER_ADMIN)
    await _configure(v, {"admin_role_id": str(values[0].id) if values else None}, state)


@handles("sk")
async def set_kinds(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.SERVER_ADMIN)
    kinds = [str(k) for k in values if str(k) in EventKind]
    await _configure(v, {"mention_kinds": ",".join(kinds)}, state)


@handles("stime")
async def timing(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.SERVER_ADMIN)
    g = v.guild

    async def submit(viewer: Viewer, answers: list[str]) -> None:
        cooldown = _number(answers[0], 0, 1440, "Cooldown")
        digest = int(_number(answers[1], 1, 100, "Digest threshold"))
        await _configure(viewer, {"cooldown_minutes": cooldown, "digest_threshold": digest}, state)

    await v.interaction.response.send_modal(
        Form(
            "Alert timing",
            v,
            [
                field("Minutes before repeating the same alert", default=f"{g.cooldown_minutes:g}"),
                field(
                    "Combine routine events into a digest after", default=str(g.digest_threshold)
                ),
            ],
            submit,
        )
    )


@handles("stest")
async def server_test(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.SERVER_ADMIN)
    channel = v.interaction.channel
    if channel is None:
        raise Denied("Run this from a channel.")
    await v.audit("alert.test", EventKind.BACK_IN_STOCK.value)
    event = RadarEvent(
        id=0,
        kind=EventKind.BACK_IN_STOCK,
        occurred_at=datetime.now(UTC),
        old_value=None,
        new_value=None,
        listing_id=None,
        source="unifi",
        region="us",
        url="https://store.ui.com/us/en/products/u7-pro",
        sku="U7-Pro",
        product_name="Access Point U7 Pro (TEST)",
        category="wifi-flagship",
        pack_size=1,
        status=StockStatus.IN_STOCK,
        price_cents=18900,
        currency="USD",
        restock_eta=None,
        is_early_access=False,
    )
    plan = AlertPlan(event=event, important=True, channel_id=None, mention_user_ids=[v.user_id])
    from tracker.bot.views import alert_view

    await channel.send(  # type: ignore[union-attr]
        content=alert_content(plan), embed=alert_embed(event), view=alert_view(None, event.url)
    )
    await v.show(await tools_screen(v), content="Posted a sample alert in this channel.")


@handles("sclean")
async def server_cleanup(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.SERVER_ADMIN)
    await v.defer()
    g = v.guild
    channels = [c for c in (g.alert_channel_id, g.radar_channel_id) if c]
    deleted = await cleanup_messages(v.bot, channels, v.ctx.settings.cleanup, datetime.now(UTC))
    await v.audit("messages.cleanup", deleted=deleted)
    await v.show(await tools_screen(v), content=f"Deleted {deleted} old bot message(s).")


@handles("sval")
async def toggle_valuations(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.OWNER)
    show = not v.guild.show_valuations
    note = (
        "Valuations are shown here now. eBay's license treats showing them to other people as "
        "displaying eBay content; keep it to servers that are just you."
        if show
        else "Valuations are hidden here now."
    )
    await _configure(v, {"show_valuations": show}, state, note)


@handles("snatch")
async def snatch(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.OWNER)
    rows = [r for r in await _product_rows(v, state) if _snatchable(r.listing)]
    if not rows:
        raise Denied("The drop detector checks the Ubiquiti US store only.")
    on = not any(r.listing.snatch for r in rows)
    ids = [r.listing.id for r in rows]
    watching = await _my_watches(v, ids)
    async with v.ctx.sessions() as session, session.begin():
        if on:
            listed = await session.scalar(
                select(func.count(func.distinct(Listing.variant_id))).where(
                    Listing.snatch.is_(True)
                )
            )
            if (listed or 0) >= SNATCH_LIMIT:
                raise Denied(
                    f"The snatch list holds {SNATCH_LIMIT} products so each one can be checked "
                    "every few seconds. Take one off first."
                )
        for listing in await session.scalars(select(Listing).where(Listing.id.in_(ids))):
            listing.snatch = on
        if on and (new := [i for i in ids if i not in watching]):
            await add_watches(session, v.user_id, new, None, v.guild_id)
    note = (
        "⚡ On the snatch list: you're pinged the moment it's back."
        if on
        else "Off the snatch list: back to normal checks."
    )
    await v.show(await product_screen(v, state), content=note)
    await v.audit("snatch.on" if on else "snatch.off", rows[0].variant.sku)


@handles("upd")
async def update_bot(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.OWNER)
    updater = getattr(v.bot, "updater", None)
    new = updater.available if updater is not None else None
    if updater is None or new is None:
        raise Denied("There's no update waiting.")
    try:
        message = updater.request(new.head)
    except (UpdateError, OSError) as exc:
        raise Denied(str(exc)) from exc
    await v.show(await render(v, state or "health"), content=message)
    await v.audit("bot.update", new.head[:7])


@handles("sscan")
async def scan(v: Viewer, state: str, values: list[Any]) -> None:
    v.need(Role.OWNER)
    if v.ctx.market.scanning:
        raise Denied("A scan is already running; try again in a minute.")

    async def submit(viewer: Viewer, answers: list[str]) -> None:
        limit = int(_number(answers[0], 5, 60, "Items"))
        minimum = _number(answers[1], 0, 10000, "Minimum retail")
        await viewer.defer()
        report = await viewer.ctx.market.scan(limit=limit, min_retail_cents=round(minimum * 100))
        await viewer.audit("market.scan", f"{report.priced} items", calls=report.calls)
        embed = scan_embed(report, viewer.ctx.settings.market)
        await viewer.show(
            Screen(
                embed, [button("◀ Back", "back", "tools", row=4), button("Home", "go", HOME, row=4)]
            )
        )

    await v.interaction.response.send_modal(
        Form(
            "Price the store against eBay",
            v,
            [
                field("How many items (one eBay call each, 5-60)", default="25"),
                field("Only items costing at least ($)", default="100"),
            ],
            submit,
        )
    )


@handles("aok", "ablock")
async def decide_server(v: Viewer, guild_id: str, values: list[Any]) -> None:
    v.need(Role.OWNER)
    if not guild_id.isdigit():
        raise Denied("Server IDs are numbers.")
    status = GuildStatus.APPROVED if v.verb == "aok" else GuildStatus.BLOCKED
    await v.defer()
    await v.bot.decide_guild(int(guild_id), status, v.interaction.user)
    await v.show(
        await access_screen(v, f"access|{guild_id}"),
        content=f"Server `{guild_id}` → {status.value}.",
    )
