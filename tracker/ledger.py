"""Sales ledger: what each sale really made, and how FlipScout's estimates compare.

A sale records what the buyer paid (before their sales tax), what eBay took, what you paid for
the units (with your tax and store shipping) and your shipping label. Profit is what's left.
Anything you leave blank is estimated the same way valuations are, so the ledger works even
without the exact numbers, and you can correct them later from eBay's order page.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tracker.db.models import MarketComp, Product, Sale, Variant
from tracker.settings import MarketSettings


def _zone(name: str) -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # unknown name, or no time zone database (Windows without tzdata)
        return UTC


def this_month(now: datetime, zone: str) -> tuple[datetime, str]:
    """(start of the month in UTC, its name), counted in the owner's time zone."""
    local = now.astimezone(_zone(zone))
    start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(UTC), f"{local:%B}"


def estimate_fees(sale_cents: int, settings: MarketSettings) -> int:
    """eBay's cut of one order: its rate on the total including the buyer's tax, plus $0.40."""
    rate = settings.fee_rate + settings.promoted_rate
    return round(sale_cents * (1 + settings.buyer_tax_rate) * rate) + settings.fixed_fee_cents


def estimate_cost(retail_cents: int, units: int, settings: MarketSettings) -> int:
    """What buying ``units`` at the store costs: price, your sales tax, one order's shipping."""
    return (
        round(retail_cents * units * (1 + settings.purchase_tax_rate))
        + settings.inbound_shipping_cents
    )


@dataclass(frozen=True, slots=True)
class Totals:
    sales: int = 0
    units: int = 0
    revenue_cents: int = 0
    fees_cents: int = 0
    cost_cents: int = 0
    label_cents: int = 0
    profit_cents: int = 0
    # Sales recorded with an estimate: what FlipScout expected against what they made.
    estimated_cents: int = 0
    actual_cents: int = 0
    compared: int = 0

    @property
    def roi(self) -> float | None:
        spent = self.cost_cents + self.label_cents
        return self.profit_cents / spent if spent else None

    @property
    def estimate_bias(self) -> float | None:
        """+0.25 means estimates were 25% higher than what the sales made."""
        if not self.compared or self.actual_cents <= 0:
            return None
        return self.estimated_cents / self.actual_cents - 1


def totals(sales: list[Sale]) -> Totals:
    estimated = actual = compared = 0
    for sale in sales:
        if sale.estimate_net_cents is not None:
            estimated += sale.estimate_net_cents * sale.units
            actual += sale.profit_cents
            compared += 1
    return Totals(
        sales=len(sales),
        units=sum(s.units for s in sales),
        revenue_cents=sum(s.sale_cents for s in sales),
        fees_cents=sum(s.fees_cents for s in sales),
        cost_cents=sum(s.cost_cents for s in sales),
        label_cents=sum(s.label_cents for s in sales),
        profit_cents=sum(s.profit_cents for s in sales),
        estimated_cents=estimated,
        actual_cents=actual,
        compared=compared,
    )


@dataclass(frozen=True, slots=True)
class SaleRow:
    sale: Sale
    sku: str | None
    name: str | None


async def sales_since(session: AsyncSession, since: datetime | None = None) -> list[Sale]:
    stmt = select(Sale).order_by(Sale.sold_at.desc(), Sale.id.desc())
    if since is not None:
        stmt = stmt.where(Sale.sold_at >= since)
    return list(await session.scalars(stmt))


async def recent_sales(session: AsyncSession, limit: int = 10) -> list[SaleRow]:
    rows = await session.execute(
        select(Sale, Variant.sku, Product.name)
        .outerjoin(Variant, Sale.variant_id == Variant.id)
        .outerjoin(Product, Variant.product_id == Product.id)
        .order_by(Sale.sold_at.desc(), Sale.id.desc())
        .limit(limit)
    )
    return [SaleRow(sale, sku, name) for sale, sku, name in rows.all()]


async def remove_sale(session: AsyncSession, sale_id: int) -> int | None:
    """Delete a sale and the comp it added. Returns its variant id (to revalue), or None."""
    sale = await session.get(Sale, sale_id)
    if sale is None:
        return None
    variant_id, comp_id = sale.variant_id, sale.comp_id
    await session.delete(sale)
    if comp_id is not None:
        await session.execute(delete(MarketComp).where(MarketComp.id == comp_id))
    return variant_id


__all__ = [
    "SaleRow",
    "Totals",
    "estimate_cost",
    "estimate_fees",
    "recent_sales",
    "remove_sale",
    "sales_since",
    "this_month",
    "totals",
]
