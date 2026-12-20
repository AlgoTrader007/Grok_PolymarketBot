"""Entry rules: fees, ask floor, ask cap, full stake, stale data, and one side per window."""
from decimal import Decimal

import gates


def _kw(**overrides):
    base = dict(
        fair=0.60,
        asks=[(0.50, 100)],
        fee_rate=0.07,
        fee_exp=1,
        max_price=0.65,
        min_price=0.30,
        edge_threshold=0.05,
        size_usd=15,
        min_shares=5,
        tick="0.01",
        min_order_size=5,
        book_age_s=1,
        book_exchange_age_s=1,
        max_book_age_s=30,
        feed_fresh=True,
        ptb_fresh=True,
        feed_gap=False,
        secs_left=60,
        min_secs_left=10,
        elapsed=30,
        min_secs_elapsed=3,
        side="Up",
        occupied_side=None,
        kill=False,
        rules_ok=True,
        accepting=True,
        live=False,
        live_entry_allowed=False,
        open_cost_usd=0,
        reserved_usd=0,
        max_open_cost_usd=75,
        # Pins keep these cases on the band itself. Code defaults are a 1.5 cushion
        # and one extra tick; those have their own tests.
        depth_cushion_mult=1,
        limit_price_extra_ticks=0,
    )
    base.update(overrides)
    return base


def test_fee_matches_published_crypto_formula_and_model():
    assert gates.reference_fee_matches_model()
    assert gates.fee_usd(Decimal("100"), Decimal("0.50"), Decimal("0.07"), Decimal(1)) == Decimal("1.75000")
    assert gates.fee_usd(Decimal("100"), Decimal("0.70"), Decimal("0.07"), Decimal(1)) == Decimal("1.47000")
    # BTC 5-minute schedule checked 2026-12-04: rate 0.05, exponent 1.
    # Edge is fair - (ask + fee). The configured band is 0.60 to 0.65, edge 0.065.
    per = gates.fee_per_share(Decimal("0.62"), Decimal("0.05"), Decimal(1))
    assert per == Decimal("0.01178")
    plan = gates.evaluate_entry(**_kw(
        fair=0.80, asks=[(0.62, 100)], fee_rate=0.05, fee_exp=1,
        min_price=0.60, max_price=0.65, edge_threshold=0.065,
    ))
    assert plan["action"] == "enter"
    assert abs(plan["fee_per_share"] - float(per)) < 1e-12
    assert abs(plan["edge"] - (0.80 - 0.62 - float(per))) < 1e-9
    short = gates.evaluate_entry(**_kw(
        fair=0.62 + float(per) + 0.064, asks=[(0.62, 100)], fee_rate=0.05, fee_exp=1,
        min_price=0.60, max_price=0.65, edge_threshold=0.065,
    ))
    assert short["action"] == "skip"
    assert "edge" in short["reasons"]


def test_full_stake_enters_when_edge_clears_fees():
    plan = gates.evaluate_entry(**_kw())
    assert plan["action"] == "enter"
    assert plan["cost_usd"] >= 15
    assert plan["limit_price"] <= 0.65
    assert plan["limit_price"] >= 0.30
    assert plan["edge"] >= 0.05


def test_edge_below_threshold_after_fees_is_rejected():
    plan = gates.evaluate_entry(**_kw(fair=0.55))
    assert plan["action"] == "skip"
    assert "edge" in plan["reasons"]
    assert "price_floor" not in plan["reasons"]
    assert "price_cap" not in plan["reasons"]
    assert plan["shares"] == 0


def test_edge_threshold_stays_five_cents_and_is_configurable():
    """0.0825 of edge clears 5c and fails 10c. The default argument stays 5c."""
    assert gates.DEFAULT_EDGE_THRESHOLD == 0.05
    accepted = gates.evaluate_entry(**_kw(edge_threshold=0.05))
    rejected = gates.evaluate_entry(**_kw(edge_threshold=0.10))
    assert accepted["action"] == "enter"
    assert rejected["action"] == "skip"
    assert "edge" in rejected["reasons"]


def test_price_above_cap_is_rejected():
    plan = gates.evaluate_entry(**_kw(fair=0.95, asks=[(0.66, 100)]))
    assert plan["action"] == "skip"
    assert "price_cap" in plan["reasons"]
    assert plan["shares"] == 0
    # The old 70c default is outside the new cap.
    above_old_cap = gates.evaluate_entry(**_kw(fair=0.95, asks=[(0.71, 100)]))
    assert "price_cap" in above_old_cap["reasons"]


def test_price_band_is_inclusive_and_matches_on_paper_and_live():
    """Exactly 0.30 and exactly 0.65 are allowed. Strictly outside is not.

    The ask is compared, not ask plus fee. A cheap quote in front of a
    tradable ask skips the whole entry on both paths.
    """
    at_floor = gates.evaluate_entry(**_kw(fair=0.60, asks=[(0.30, 100)]))
    assert at_floor["action"] == "enter"
    assert at_floor["limit_price"] == 0.30
    assert "price_floor" not in at_floor["reasons"]

    at_cap = gates.evaluate_entry(**_kw(fair=0.90, asks=[(0.65, 100)]))
    assert at_cap["action"] == "enter"
    assert at_cap["limit_price"] == 0.65
    assert "price_cap" not in at_cap["reasons"]

    below = gates.evaluate_entry(**_kw(fair=0.99, asks=[(0.29, 100)]))
    assert below["action"] == "skip"
    assert below["reasons"] == ["price_floor"]
    assert below["shares"] == 0
    assert below["cost_usd"] == 0
    assert below["best_ask"] == 0.29

    above = gates.evaluate_entry(**_kw(fair=0.99, asks=[(0.66, 100)]))
    assert above["action"] == "skip"
    assert "price_cap" in above["reasons"]
    assert "edge" not in above["reasons"]
    assert above["shares"] == 0
    assert above["best_ask"] == 0.66

    # Edge still wins when the ask is exactly on the floor but the edge is short.
    thin_edge = gates.evaluate_entry(**_kw(fair=0.36, asks=[(0.30, 100)]))
    assert thin_edge["action"] == "skip"
    assert "edge" in thin_edge["reasons"]
    assert "price_floor" not in thin_edge["reasons"]

    # Do not reach through a sub-floor ask to a higher one. FAK would buy the cheap ask.
    hidden = gates.evaluate_entry(**_kw(fair=0.80, asks=[(0.10, 500), (0.40, 500)]))
    assert hidden["action"] == "skip"
    assert hidden["reasons"] == ["price_floor"]
    assert hidden["shares"] == 0
    assert hidden["best_ask"] == 0.10

    def both(asks, fair):
        paper = gates.evaluate_entry(**_kw(asks=asks, fair=fair, live=False))
        live = gates.evaluate_entry(**_kw(
            asks=asks, fair=fair, live=True, live_entry_allowed=True,
        ))
        assert paper["action"] == live["action"]
        assert paper["reasons"] == live["reasons"]
        assert paper["shares"] == live["shares"]
        return paper

    assert both([(0.22, 100)], 0.90)["reasons"] == ["price_floor"]
    assert both([(0.70, 100)], 0.95)["reasons"] == ["price_cap"]
    assert both([(0.50, 100)], 0.70)["action"] == "enter"

    disabled = gates.evaluate_entry(**_kw(min_price=0, fair=0.50, asks=[(0.22, 100)]))
    assert disabled["action"] == "enter"
    assert "price_floor" not in disabled["reasons"]

    # A configured cap of 0.70 still allows exactly 0.70. The default is what changed.
    configured = gates.evaluate_entry(**_kw(fair=0.95, asks=[(0.70, 100)], max_price=0.70))
    assert configured["action"] == "enter"
    assert configured["limit_price"] == 0.70
    still_capped = gates.evaluate_entry(**_kw(fair=0.95, asks=[(0.71, 100)], max_price=0.70))
    assert "price_cap" in still_capped["reasons"]


def test_thin_book_is_rejected_instead_of_a_smaller_stake():
    plan = gates.evaluate_entry(**_kw(asks=[(0.50, 10)]))
    assert plan["action"] == "skip"
    assert "insufficient_depth" in plan["reasons"]
    assert plan["shares"] == 0
    assert plan["cost_usd"] == 0


def test_stale_feed_book_and_price_to_beat_block_entry():
    assert "feed_stale" in gates.evaluate_entry(**_kw(feed_fresh=False))["reasons"]
    assert "feed_stale" in gates.evaluate_entry(**_kw(feed_gap=True))["reasons"]
    assert "book_stale" in gates.evaluate_entry(**_kw(book_age_s=31))["reasons"]
    assert "book_stale" in gates.evaluate_entry(**_kw(book_exchange_age_s=31))["reasons"]
    assert "ptb_stale" in gates.evaluate_entry(**_kw(ptb_fresh=False))["reasons"]


def test_configured_book_age_blocks_at_8_1_and_passes_at_7_9():
    import bot
    limit = float(bot.TC["max_book_age_s"])
    assert limit == 8
    blocked = gates.evaluate_entry(**_kw(book_age_s=8.1, book_exchange_age_s=1, max_book_age_s=limit))
    allowed = gates.evaluate_entry(**_kw(book_age_s=7.9, book_exchange_age_s=1, max_book_age_s=limit))
    assert blocked["action"] == "skip"
    assert "book_stale" in blocked["reasons"]
    assert allowed["action"] == "enter"
    assert "book_stale" not in allowed["reasons"]


def test_one_direction_blocks_the_other_side_and_a_second_entry():
    other = gates.evaluate_entry(**_kw(side="Down", fair=0.60, occupied_side="Up"))
    same = gates.evaluate_entry(**_kw(occupied_side="Up"))
    assert "opposite_side" in other["reasons"]
    assert "already_entered" in same["reasons"]


def test_balance_below_stake_plus_fee_is_insufficient_balance():
    short = gates.evaluate_entry(**_kw(live=True, live_entry_allowed=True, balance_usd=15.50, allowance_usd=100))
    assert "insufficient_balance" in short["reasons"]
    assert short["action"] == "skip"
    allowed = gates.evaluate_entry(**_kw(live=True, live_entry_allowed=True, balance_usd=16, allowance_usd=100))
    assert allowed["action"] == "enter"
    thin_allowance = gates.evaluate_entry(**_kw(
        live=True, live_entry_allowed=True, balance_usd=100, allowance_usd=1,
    ))
    assert "insufficient_balance" in thin_allowance["reasons"]
    paper = gates.evaluate_entry(**_kw(live=False, balance_usd=0, allowance_usd=0))
    assert paper["action"] == "enter"
    omitted = gates.evaluate_entry(**_kw(live=True, live_entry_allowed=True))
    assert omitted["action"] == "enter"
    assert "insufficient_balance" not in omitted["reasons"]
    assert gates.entry_fee_estimate(15, "0.50", "0.07", 1) == Decimal("0.52500")


def test_live_constraints_and_exposure_cap():
    missing = gates.evaluate_entry(**_kw(live=True, live_entry_allowed=True, tick=None))
    assert "constraints_unknown" in missing["reasons"]
    capped = gates.evaluate_entry(**_kw(
        live=True, live_entry_allowed=True, open_cost_usd=70, max_open_cost_usd=75,
    ))
    assert "exposure_cap" in capped["reasons"]
    allowed = gates.evaluate_entry(**_kw(live=True, live_entry_allowed=True, open_cost_usd=0))
    assert allowed["action"] == "enter"


def test_kill_switch_and_geoblock_and_closed_market_block_live_entries():
    assert "kill_switch" in gates.evaluate_entry(**_kw(kill=True))["reasons"]
    assert "not_accepting" in gates.evaluate_entry(**_kw(accepting=False))["reasons"]
    assert "live_not_allowed" in gates.evaluate_entry(**_kw(live=True, live_entry_allowed=False))["reasons"]
    assert "market_rules" in gates.evaluate_entry(**_kw(rules_ok=False))["reasons"]


def test_tick_conflict_and_compatible_finer_tick():
    assert gates.effective_tick("0.01", "0.001", 0.01) == Decimal("0.01")
    assert gates.effective_tick("0.01", "0.003") is None
    off = gates.evaluate_entry(**_kw(asks=[(0.505, 100)], tick="0.01"))
    assert "off_tick" in off["reasons"]


def test_btc_5m_rules_match_the_live_market_shape():
    shape = {
        "start": 1794335400,
        "end": 1794335700,
        "slug": "btc-updown-5m-1794335400",
        "version": "v1",
        "resolution_source": "https://data.chain.link/streams/btc-usd-twap-60s-streams",
        "crypto_config": {"asset": "btc", "duration": "5m", "twapEnabled": True, "twapLookbackSeconds": 60},
        "up": "1",
        "down": "2",
    }
    ok, reason = gates.market_rules_ok(shape)
    assert ok, reason
    v2_ok, v2_reason = gates.market_rules_ok({**shape, "version": "v2"})
    assert v2_ok, v2_reason
    bad, why = gates.market_rules_ok({**shape, "version": "v3"})
    assert not bad and why == "version"
    incomplete, why = gates.market_rules_ok({
        "start": 1794335400, "end": 1794335700, "slug": "btc-updown-5m-1794335400",
        "version": "v2", "up": "1", "down": "2",
    })
    assert not incomplete and why == "resolution_source"


def test_market_rules_skip_records_the_failed_check():
    refused = gates.evaluate_entry(**_kw(rules_ok=False, rules_reason="version"))
    assert "market_rules:version" in refused["reasons"]
    assert "market_rules" not in refused["reasons"]
    bare = gates.evaluate_entry(**_kw(rules_ok=False))
    assert "market_rules" in bare["reasons"]


def test_freshness_helpers_reject_backfill_and_holes():
    assert gates.ptb_is_fresh(1_000, 1_003, 6)
    assert not gates.ptb_is_fresh(1_000, 1_020, 6)
    assert gates.window_has_feed_gap([0, 1, 2, 10], 0, 10, 6)
    assert gates.window_has_feed_gap([40, 41, 42], 0, 42, 6)
    assert not gates.window_has_feed_gap(range(0, 11), 0, 10, 6)
    assert not gates.window_has_feed_gap([1, 2, 3], 0, 3, 6)
    assert gates.point_is_fresh(100, 101, 104, 6)
    assert not gates.point_is_fresh(100, 130, 131, 6)


def _defaults(**overrides):
    """evaluate_entry kwargs with the code-default cushion and headroom."""
    base = _kw()
    base.pop("depth_cushion_mult")
    base.pop("limit_price_extra_ticks")
    base.update(overrides)
    return base


def test_depth_cushion_skips_a_book_that_covers_the_stake_but_not_the_cushion():
    """$20 of valid asks covers a $15 stake and misses a 1.5 cushion. Both modes skip."""
    short_kw = _defaults(asks=[(0.50, 40)])
    paper = gates.evaluate_entry(**short_kw)
    live = gates.evaluate_entry(**{**short_kw, "live": True, "live_entry_allowed": True})
    assert paper["action"] == live["action"] == "skip"
    assert paper["reasons"] == live["reasons"]
    assert "insufficient_depth" in paper["reasons"]
    assert paper["shares"] == live["shares"] == 0
    assert paper["cost_usd"] == live["cost_usd"] == 0

    # The same book is an entry when the cushion is 1. The order is still $15.
    old = gates.evaluate_entry(**_kw(asks=[(0.50, 40)], depth_cushion_mult=1))
    assert old["action"] == "enter"
    assert abs(old["cost_usd"] - 15) < 0.02

    # Exactly stake * 1.5 of displayed depth is enough, and the fill stays $15.
    exact = gates.evaluate_entry(**_defaults(asks=[(0.50, 45)]))
    assert exact["action"] == "enter"
    assert abs(exact["cost_usd"] - 15) < 0.02
    assert abs(exact["shares"] - 30) < 1e-6
    assert abs(exact["vwap"] - 0.50) < 1e-9


def test_limit_headroom_stays_inside_the_edge_the_cap_and_the_tick():
    """One extra tick protects a FOK cap. The paper fill still uses the displayed asks."""
    raised = gates.evaluate_entry(**_defaults(asks=[(0.50, 100)], fair=0.80))
    assert raised["action"] == "enter"
    assert raised["limit_price"] == 0.51
    assert abs(raised["vwap"] - 0.50) < 1e-9
    assert abs(raised["cost_usd"] - 15) < 0.02

    # The next tick loses the edge, so the cap stays on the ask the stake consumes.
    held = gates.evaluate_entry(**_defaults(asks=[(0.60, 100)], fair=0.67))
    assert held["action"] == "enter"
    assert held["limit_price"] == 0.60
    assert abs(held["vwap"] - 0.60) < 1e-9

    # Headroom cannot cross max_price, even when more ticks were requested.
    capped = gates.evaluate_entry(**_defaults(
        asks=[(0.64, 100)], fair=0.95, max_price=0.65, limit_price_extra_ticks=3,
    ))
    assert capped["action"] == "enter"
    assert capped["limit_price"] == 0.65

    # A candidate of 1.00 is not a price. The cap stays on the last valid tick.
    under_one = gates.evaluate_entry(**_defaults(
        asks=[(0.99, 100)], fair=0.995, max_price=0.999, min_price=0.30,
        edge_threshold=0, limit_price_extra_ticks=2, tick="0.01",
    ))
    assert under_one["action"] == "enter"
    assert under_one["limit_price"] == 0.99

    # Two ticks are allowed when both still clear the edge and the cap.
    two = gates.evaluate_entry(**_defaults(
        asks=[(0.50, 100)], fair=0.90, limit_price_extra_ticks=2,
    ))
    assert two["limit_price"] == 0.52
    assert abs(two["vwap"] - 0.50) < 1e-9

    # No headroom when the operator sets zero, or when the tick is unknown.
    flat = gates.evaluate_entry(**_defaults(asks=[(0.50, 100)], limit_price_extra_ticks=0))
    assert flat["limit_price"] == 0.50
    unknown = gates.evaluate_entry(**_defaults(asks=[(0.50, 100)], tick=None))
    assert unknown["action"] == "enter"
    assert unknown["limit_price"] == 0.50
    live_unknown = gates.evaluate_entry(**_defaults(
        asks=[(0.50, 100)], tick=None, live=True, live_entry_allowed=True,
    ))
    assert "constraints_unknown" in live_unknown["reasons"]
    assert live_unknown["limit_price"] == 0.50


def test_multi_level_fill_keeps_the_displayed_vwap_and_raises_the_cap_one_tick():
    """The stake consumes 0.50 then 0.60. The live cap may sit at 0.61. VWAP does not."""
    plan = gates.evaluate_entry(**_defaults(
        asks=[(0.50, 20), (0.60, 40)], fair=0.90,
    ))
    assert plan["action"] == "enter"
    assert plan["limit_price"] == 0.61
    assert plan["vwap"] < 0.60
    assert abs(plan["vwap"] - (15 / (20 + 5 / 0.60))) < 1e-6
    assert abs(plan["cost_usd"] - 15) < 0.02
    assert plan["best_ask"] == 0.50

    paper = gates.evaluate_entry(**_defaults(asks=[(0.50, 20), (0.60, 40)], fair=0.90, live=False))
    live = gates.evaluate_entry(**_defaults(
        asks=[(0.50, 20), (0.60, 40)], fair=0.90, live=True, live_entry_allowed=True,
    ))
    assert paper["action"] == live["action"] == "enter"
    assert paper["shares"] == live["shares"]
    assert paper["vwap"] == live["vwap"]
    assert paper["limit_price"] == live["limit_price"]


def test_geoblock_fails_closed():
    assert gates.geoblock_allows({"blocked": False, "country": "NL", "region": "NH"})[0]
    assert gates.geoblock_allows({"blocked": True, "country": "US", "region": "VA"})[1] == "geoblock_blocked"
    assert gates.geoblock_allows({"blocked": False, "country": "US", "region": "VA"})[1] == "geoblock_us"
    assert not gates.geoblock_allows(None, error="down")[0]
    assert not gates.geoblock_allows({"country": "NL"})[0]
    assert gates.proxy_env_set({"HTTP_PROXY": "http://proxy.example"}) == ["HTTP_PROXY"]
    assert gates.OFFICIAL_GEOBLOCK_URL == "https://polymarket.com/api/geoblock"
