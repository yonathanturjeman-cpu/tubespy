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


def plan_run(brands, now_ts, *, budget_s=None, per_creative_s=None,
             max_new=None, max_brands=None, expected_fn=None):
    """Pick the brands to scrape tonight. Returns {'selected','deferred',
    'estimated_seconds'}.

    Order: a brand whose scrape is mid-way (resuming) first, so we finish it before
    starting another; then brands not scraped in 30+ days; then smallest first, so a
    night chips at the backlog without one huge brand hogging it. At most `max_brands`
    are taken (default 1 after the Google block). A brand that alone exceeds the whole
    budget is still taken once (never starved), but only as the first pick."""
    budget_s = cfg.NIGHTLY_BUDGET_SECONDS if budget_s is None else budget_s
    per = cfg.PER_CREATIVE_SECONDS if per_creative_s is None else per_creative_s
    max_new = cfg.MAX_NEW_BRANDS_PER_RUN if max_new is None else max_new
    max_brands = cfg.MAX_BRANDS_PER_RUN if max_brands is None else max_brands
    est = expected_fn or _expected_creatives

    due = [b for b in brands if b.get("resuming") or is_due(b, now_ts)]
    due.sort(key=lambda b: (0 if b.get("resuming") else 1,
                            0 if _overdue(b, now_ts) else 1,
                            est(b)))

    selected, spent, new_count = [], 0.0, 0
    for b in due:
        if max_brands and len(selected) >= max_brands:
            break  # hard per-run cap (default 1 brand a night)
        first_time = not b.get("last_scraped_at")
        if first_time and new_count >= max_new:
            continue  # protect the IP: cap costly first-time scrapes per run
        cost = est(b) * per
        if spent + cost > budget_s and selected:
            continue  # doesn't fit tonight; try to pack a smaller one, else defer
        selected.append(b)
        spent += cost
        new_count += 1 if first_time else 0
    chosen = {id(b) for b in selected}
    deferred = [b for b in due if id(b) not in chosen]
    return {"selected": selected, "deferred": deferred, "estimated_seconds": round(spent)}


def weekly_capacity(budget_s=None, per_creative_s=None, avg_incremental_creatives=80,
                    run_days_per_week=6):
    """Rough steady-state capacity: how many incremental brand-refreshes fit per
    week given the nightly budget (first-time scrapes are separately capped)."""
    budget_s = cfg.NIGHTLY_BUDGET_SECONDS if budget_s is None else budget_s
    per = cfg.PER_CREATIVE_SECONDS if per_creative_s is None else per_creative_s
    per_night = int(budget_s / (avg_incremental_creatives * per))
    return per_night * run_days_per_week
