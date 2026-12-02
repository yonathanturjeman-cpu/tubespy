"""Refresh policy: tiering, incremental cursor, time-budgeted batch selection."""
import mini_config as cfg
import refresh_policy as rp

DAY = 86400
NOW = 1_000 * DAY  # arbitrary epoch


def brand(aid, last_scraped=None, last_ad=None, tier=None, expected=None):
    b = {"advertiser_id": aid, "last_scraped_at": last_scraped, "last_ad_at": last_ad}
    if tier: b["tier"] = tier
    if expected is not None: b["expected_new_creatives"] = expected
    return b


def test_tier_active_is_weekly_stale_is_monthly_pin_wins():
    assert rp.tier_for(brand("A", last_ad=NOW - 5 * DAY), NOW) == "weekly"
    assert rp.tier_for(brand("B", last_ad=NOW - 200 * DAY), NOW) == "monthly"
    assert rp.tier_for(brand("C", last_ad=NOW - 200 * DAY, tier="weekly"), NOW) == "weekly"


def test_is_due_respects_cadence_and_first_time():
    assert rp.is_due(brand("new"), NOW) is True                         # never scraped
    assert rp.is_due(brand("w", last_scraped=NOW - 8 * DAY, last_ad=NOW), NOW) is True
    assert rp.is_due(brand("w2", last_scraped=NOW - 3 * DAY, last_ad=NOW), NOW) is False
    # monthly tier: 10 days is not yet due
    assert rp.is_due(brand("m", last_scraped=NOW - 10 * DAY, last_ad=NOW - 100 * DAY), NOW) is False
    assert rp.is_due(brand("m2", last_scraped=NOW - 31 * DAY, last_ad=NOW - 100 * DAY), NOW) is True


def test_scrape_since_is_incremental_cursor():
    assert rp.scrape_since(brand("x")) is None                          # full first scrape
    assert rp.scrape_since(brand("x", last_scraped=NOW - DAY)) == NOW - DAY


def test_plan_run_budget_packs_smallest_first_and_defers_overflow():
    # all overdue (40d) -> ordered smallest first; wall-clock budget fits small+mid, big deferred
    brands = [
        brand("big", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=200),
        brand("small", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=100),
        brand("mid", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=150),
    ]
    plan = rp.plan_run(brands, NOW, budget_s=260, per_creative_s=1.0, max_new=99, max_ad_pages=0)
    assert [b["advertiser_id"] for b in plan["selected"]] == ["small", "mid"]
    assert [b["advertiser_id"] for b in plan["deferred"]] == ["big"]
    assert plan["estimated_seconds"] == 250


def test_ad_page_budget_is_the_main_limit_packing_many_small_brands():
    # the per-night ad-page budget (300), not a brand count, is what stops the run:
    # ~11 small brands of 27 ads fit; the rest defer to the next night.
    brands = [brand(f"b{i:02d}", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=27) for i in range(20)]
    plan = rp.plan_run(brands, NOW, budget_s=10 ** 9, per_creative_s=1.0, max_new=99,
                       max_brands=0, max_ad_pages=300)
    assert len(plan["selected"]) == 12            # 11*27=297 < 300 <= 12*27=324
    assert plan["estimated_seconds"] == 300       # capped at the ad-page budget


def test_max_brands_is_an_optional_extra_cap():
    brands = [brand(f"b{i}", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=10) for i in range(5)]
    assert len(rp.plan_run(brands, NOW, budget_s=10 ** 9, per_creative_s=1.0,
                           max_new=99, max_brands=0, max_ad_pages=0)["selected"]) == 5   # off: all
    assert len(rp.plan_run(brands, NOW, budget_s=10 ** 9, per_creative_s=1.0,
                           max_new=99, max_brands=1)["selected"]) == 1                   # one-a-night mode


def test_plan_run_orders_overdue_then_smallest():
    brands = [
        brand("recent_small", last_scraped=NOW - 8 * DAY, last_ad=NOW, expected=10),    # due, not 30d-overdue
        brand("overdue_big", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=500),   # overdue
        brand("overdue_small", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=50),  # overdue, smallest
    ]
    plan = rp.plan_run(brands, NOW, budget_s=10 ** 9, per_creative_s=1.0, max_new=99,
                       max_brands=99, max_ad_pages=0)
    assert [b["advertiser_id"] for b in plan["selected"]] == ["overdue_small", "overdue_big", "recent_small"]


def test_resuming_brand_planned_at_min_unread_half_budget_lets_small_brands_in():
    # a partly-done brand (full ad count 2105) with 1000 unread, plus two small brands.
    # The scraper caps a partial brand at half the ad-page budget, so the planner must
    # reserve only min(unread, half)=150 for it -- leaving room for the small brands.
    partial = {**brand("partial", last_ad=NOW), "resuming": True, "ad_count": 2105, "unread": 1000}
    brands = [partial,
              brand("s1", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=10),
              brand("s2", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=10)]
    plan = rp.plan_run(brands, NOW, budget_s=10 ** 9, per_creative_s=1.0,
                       max_new=99, max_brands=0, max_ad_pages=300)
    ids = [b["advertiser_id"] for b in plan["selected"]]
    assert ids[0] == "partial"                      # resumes first
    assert "s1" in ids and "s2" in ids              # small brands still fit the same night


def test_resuming_brand_without_unread_still_capped_at_half_budget():
    partial = {**brand("partial", last_ad=NOW), "resuming": True, "ad_count": 5000}   # no unread known
    assert rp._planned_pages(partial, rp._expected_creatives(partial), 300) == 150     # capped at half
    # a non-resuming brand is unchanged (its full estimate)
    normal = brand("n", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=400)
    assert rp._planned_pages(normal, rp._expected_creatives(normal), 300) == 400


def test_plan_run_resumes_a_partial_brand_first():
    brands = [
        brand("small_overdue", last_scraped=NOW - 40 * DAY, last_ad=NOW, expected=10),
        {**brand("big_recent", last_scraped=NOW - 2 * DAY, last_ad=NOW, expected=9999), "resuming": True},
    ]
    plan = rp.plan_run(brands, NOW, budget_s=10 ** 9, per_creative_s=1.0, max_new=99, max_brands=1)
    assert [b["advertiser_id"] for b in plan["selected"]] == ["big_recent"]  # resume first despite size/recency


def test_plan_run_caps_first_time_scrapes():
    firsts = [brand(f"first{i}", expected=100) for i in range(5)]
    plan = rp.plan_run(firsts, NOW, budget_s=10 ** 9, per_creative_s=1.0, max_new=2, max_brands=99)
    assert len(plan["selected"]) == 2            # only 2 first-time scrapes per run
    assert len(plan["deferred"]) == 3


def test_expected_creatives_uses_real_ad_count():
    assert rp._expected_creatives({"ad_count": 4692}) == 4692                         # first scrape: whole brand
    assert rp._expected_creatives({"ad_count": 4692, "last_scraped_at": NOW}) == 80   # incremental: bounded delta
    assert rp._expected_creatives({"ad_count": 30, "last_scraped_at": NOW}) == 30     # incremental: min(ads, 80)
    assert rp._expected_creatives({}) == 1500                                         # unknown first scrape: default


def test_huge_brand_is_not_starved():
    huge = brand("huge", last_scraped=NOW - 8 * DAY, last_ad=NOW, expected=10 ** 6)
    plan = rp.plan_run([huge], NOW, budget_s=100, per_creative_s=1.0, max_new=99)
    assert [b["advertiser_id"] for b in plan["selected"]] == ["huge"]  # taken once despite overflow


def test_weekly_capacity_is_positive_and_scales_with_budget():
    small = rp.weekly_capacity(budget_s=3600, per_creative_s=1.0, avg_incremental_creatives=100)
    big = rp.weekly_capacity(budget_s=7200, per_creative_s=1.0, avg_incremental_creatives=100)
    assert big == 2 * small and small > 0
