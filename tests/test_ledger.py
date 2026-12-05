"""The sales ledger: real profit per sale, totals, and how the estimates compare."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from tests.test_market_service import SETTINGS, _service, _variant_id, catalog  # noqa: F401
from tracker.db.models import MarketComp, Sale
from tracker.ledger import estimate_cost, estimate_fees, remove_sale, sales_since, totals


def test_fees_match_a_real_ebay_order() -> None:
    """3 intercoms for $1,125: eBay took 13.6% of $1,223.44 (8.75% buyer tax) + $0.40."""
    settings = SETTINGS.model_copy(update={"buyer_tax_rate": 0.0875})
    assert estimate_fees(112500, settings) == 16679


def test_cost_is_price_tax_and_one_shipping_charge() -> None:
    settings = SETTINGS.model_copy(
        update={"purchase_tax_rate": 0.06, "inbound_shipping_cents": 1390}
    )
    assert estimate_cost(19900, 3, settings) == round(59700 * 1.06) + 1390  # $646.72


async def test_a_sale_records_profit_and_a_comp(catalog: Any) -> None:  # noqa: F811
    service = _service(catalog, None)
    variant = await _variant_id(catalog, "U7-Pro")
    sale, _ = await service.record_sale(
        variant, 112500, units=3, fees_cents=16679, cost_cents=64672, label_cents=4500
    )
    assert sale.profit_cents == 112500 - 16679 - 64672 - 4500  # $266.49
    async with catalog() as session:
        comp = await session.get(MarketComp, sale.comp_id)
        assert comp is not None
        assert comp.quantity == 3  # $375 a unit for valuations
        assert comp.sold

        # Blank fees and cost are estimated from the settings and the store price ($189).
        estimated, _ = await service.record_sale(variant, 30000)
        assert estimated.fees_cents == estimate_fees(30000, SETTINGS)
        assert estimated.cost_cents == estimate_cost(18900, 1, SETTINGS)

    async with catalog() as session:
        all_sales = await sales_since(session)
    summary = totals(all_sales)
    assert summary.sales == 2
    assert summary.units == 4
    assert summary.profit_cents == sale.profit_cents + estimated.profit_cents


async def test_removing_a_sale_removes_its_comp(catalog: Any) -> None:  # noqa: F811
    service = _service(catalog, None)
    variant = await _variant_id(catalog, "U7-Pro")
    sale, _ = await service.record_sale(variant, 25000, fees_cents=3500, cost_cents=20000)
    async with catalog() as session, session.begin():
        assert await remove_sale(session, sale.id) == variant
    async with catalog() as session:
        assert await session.scalar(select(func.count()).select_from(Sale)) == 0
        assert await session.scalar(select(func.count()).select_from(MarketComp)) == 0


def test_estimate_bias_compares_expected_with_made() -> None:
    sale = Sale(units=2, sale_cents=50000, fees_cents=7000, cost_cents=30000, label_cents=0)
    sale.estimate_net_cents = 9000  # expected $90 a unit; made $65 a unit
    summary = totals([sale])
    assert summary.estimated_cents == 18000
    assert summary.actual_cents == 13000
    assert summary.estimate_bias is not None
    assert round(summary.estimate_bias, 2) == 0.38


async def test_a_pack_sale_counts_every_item(catalog: Any) -> None:  # noqa: F811
    """2 three-packs sold are 6 items: the comp must say so, or valuations triple."""
    from tracker.db.models import Variant

    service = _service(catalog, None)
    variant = await _variant_id(catalog, "U7-Pro")
    async with catalog() as session, session.begin():
        (await session.get(Variant, variant)).pack_size = 3
    sale, _ = await service.record_sale(variant, 126000, units=2, fees_cents=0, cost_cents=0)
    async with catalog() as session:
        comp = await session.get(MarketComp, sale.comp_id)
        assert comp is not None
        assert comp.quantity == 6  # $210 an item, so a 3-pack values at $630


def test_this_month_follows_the_owners_clock() -> None:
    from datetime import UTC, datetime

    from tracker.ledger import this_month

    # 8pm Eastern on Nov 30 is already Dec 1 in UTC, but it's still November for the owner.
    evening = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)
    start, name = this_month(evening, "America/New_York")
    if start.month == 11:  # a time zone database is available
        assert name == "November"
        assert start == datetime(2026, 11, 1, 4, 0, tzinfo=UTC)
    start, name = this_month(evening, "UTC")
    assert (start, name) == (datetime(2026, 12, 1, tzinfo=UTC), "December")
