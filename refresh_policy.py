#!/usr/bin/env python3
"""Refresh policy for the growing library: tiered, incremental, time-budgeted.

Designed to scale to thousands of brands on a shared machine without ever
overlapping Liel's Sunday refresh:

  * tiered     — top/active brands refresh weekly, the long tail monthly.
  * incremental— each run pulls only ads newer than that brand's last scrape
                 (`scrape_since`), so steady-state runs are small.
  * budgeted   — `plan_run` packs only as many brands as fit tonight's wall-clock
                 budget; the rest roll to the next run. No run runs long.

Pure functions over plain dicts so the scheduler stays unit-testable and never
needs a live browser. A "brand" dict carries at least:
  { 'advertiser_id', 'last_scraped_at' (epoch secs or None),
    'last_ad_at' (epoch secs or None), 'tier' (optional override),
    'expected_new_creatives' (optional int) }
"""
from __future__ import annotations

import mini_config as cfg


def tier_for(brand: dict, now_ts: float) -> str:
    """'weekly' for top/active brands, else 'monthly'. An explicit brand['tier']
    always wins (Henry/owner can pin a brand)."""
    pinned = brand.get("tier")
    if pinned in cfg.TIER_CADENCE_DAYS:
        return pinned
    last_ad = brand.get("last_ad_at")
    if last_ad and (now_ts - last_ad) <= cfg.ACTIVE_WINDOW_DAYS * 86400:
        return "weekly"
    return "monthly"


def is_due(brand: dict, now_ts: float) -> bool:
    """True if this brand's cadence has elapsed since its last scrape (or never
    scraped). First-time brands are always due."""
    last = brand.get("last_scraped_at")
    if not last:
        return True
    cadence = cfg.TIER_CADENCE_DAYS[tier_for(brand, now_ts)]
    return (now_ts - last) >= cadence * 86400


def scrape_since(brand: dict):
    """Incremental cursor: scrape only ads newer than the last successful scrape.
    None => a full first scrape (the only expensive run a brand ever needs)."""
    return brand.get("last_scraped_at")


def _overdue(brand: dict, now_ts: float, days: int = 30) -> bool:
    """True if the brand has not been scraped in `days`+ days (or never)."""
    last = brand.get("last_scraped_at")
    return (not last) or (now_ts - last) >= days * 86400


def _expected_creatives(brand: dict) -> int:
    """How many creatives tonight's run will open, used for both the time estimate and
    the smallest-first ordering. Based on the brand's REAL ad count when known (so a
    4,692-ad brand is estimated as 4,692, not a flat guess); a first scrape opens the
    whole brand, an incremental run only a small delta."""
    if brand.get("expected_new_creatives") is not None:
        return max(0, int(brand["expected_new_creatives"]))
    ads = brand.get("ad_count")
    if ads is not None:
        ads = max(0, int(ads))
        return ads if not brand.get("last_scraped_at") else min(ads, 80)
    return 1500 if not brand.get("last_scraped_at") else 80


def _planned_pages(brand: dict, est_pages: int, max_ad_pages: int) -> int:
    """How many ad pages tonight's plan should reserve for this brand. A resuming
    (partly-done) brand is capped at min(its unread ads, HALF the nightly budget) --
    the scraper limits a partial brand to half the budget, so counting it by its full
    ad count would reserve the whole budget and starve small brands."""
    if not brand.get("resuming"):
        return est_pages
    unread = brand.get("unread")
    base = unread if unread is not None else est_pages
    half = (max_ad_pages // 2) if max_ad_pages else 0
    return min(base, half) if half else base


def plan_run(brands, now_ts, *, budget_s=None, per_creative_s=None,
             max_new=None, max_brands=None, max_ad_pages=None, expected_fn=None):
    """Pick the brands to scrape tonight. Returns {'selected','deferred',
    'estimated_seconds'}.

    The MAIN limit is the ad-page budget: brands are packed smallest-first until their
    cumulative real ad count reaches `max_ad_pages`, so a night keeps scraping the next
    brand while pages (and time) remain and a big brand is taken but runs only up to the
    budget (it resumes next night). Order: a brand whose scrape is mid-way (resuming)
    first; then not scraped in 30+ days; then smallest first. `max_brands` is an OPTIONAL
    extra cap (0 = off). A brand that alone exceeds the budget is still taken once."""
    budget_s = cfg.NIGHTLY_BUDGET_SECONDS if budget_s is None else budget_s
    per = cfg.PER_CREATIVE_SECONDS if per_creative_s is None else per_creative_s
    max_new = cfg.MAX_NEW_BRANDS_PER_RUN if max_new is None else max_new
    max_brands = cfg.MAX_BRANDS_PER_RUN if max_brands is None else max_brands
    max_ad_pages = cfg.MAX_AD_PAGES_PER_RUN if max_ad_pages is None else max_ad_pages
    est = expected_fn or _expected_creatives

    due = [b for b in brands if b.get("resuming") or is_due(b, now_ts)]
    due.sort(key=lambda b: (0 if b.get("resuming") else 1,
                            0 if _overdue(b, now_ts) else 1,
                            est(b)))

    selected, pages, new_count = [], 0, 0
    for b in due:
        if max_brands and len(selected) >= max_brands:
            break  # optional extra per-run brand cap
        if max_ad_pages and pages >= max_ad_pages and selected:
            break  # ad-page budget full; the rest roll to the next run
        first_time = not b.get("last_scraped_at")
        if first_time and new_count >= max_new:
            continue  # protect the IP: cap costly first-time scrapes per run
        e = _planned_pages(b, est(b), max_ad_pages)
        if selected and (pages + e) * per > budget_s:
            continue  # doesn't fit tonight's wall-clock; try a smaller one, else defer
        selected.append(b)
        pages += e
        new_count += 1 if first_time else 0
    chosen = {id(b) for b in selected}
    deferred = [b for b in due if id(b) not in chosen]
    # The night opens at most `max_ad_pages` ad pages, so the estimate is capped there.
    effective = min(pages, max_ad_pages) if max_ad_pages else pages
    return {"selected": selected, "deferred": deferred, "estimated_seconds": round(effective * per)}


def weekly_capacity(budget_s=None, per_creative_s=None, avg_incremental_creatives=80,
                    run_days_per_week=6):
    """Rough steady-state capacity: how many incremental brand-refreshes fit per
    week given the nightly budget (first-time scrapes are separately capped)."""
    budget_s = cfg.NIGHTLY_BUDGET_SECONDS if budget_s is None else budget_s
    per = cfg.PER_CREATIVE_SECONDS if per_creative_s is None else per_creative_s
    per_night = int(budget_s / (avg_incremental_creatives * per))
    return per_night * run_days_per_week
