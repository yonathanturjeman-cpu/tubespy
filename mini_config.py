#!/usr/bin/env python3
"""Isolation + scheduling config for OUR deployment on the shared Mac mini.

The mini also runs other agents (Sam) and Liel's own library. This project must
never touch their resources. Everything we read or write lives under OUR_ROOT, in
OUR OWN store, with OUR OWN schedule and logs. We never open Liel's brands store,
change his add-brand limits, run during his Sunday refresh, or publish to his live
page.

Henry can override any path, window, budget, or safety switch via environment
variables (TUBESPY_* below) without editing code, so our footprint on the mini is
explicit and auditable.
"""
from __future__ import annotations

import os
from pathlib import Path

OUR_ROOT = Path(__file__).resolve().parent


def _flag(name: str, default: bool = False) -> bool:
    return os.environ.get(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


# --- Isolated storage (never shared with Liel) ---
STORE_PATH = Path(os.environ.get("TUBESPY_STORE", OUR_ROOT / "build" / "coolina-brands.sqlite"))
EXPORTS_DIR = Path(os.environ.get("TUBESPY_EXPORTS", OUR_ROOT / "build" / "tubespy-exports"))
LOGS_DIR = Path(os.environ.get("TUBESPY_LOGS", OUR_ROOT / "build" / "logs"))

# --- Mini-wide Google scrape lock (A) ---
# A single lock serializes EVERY Google Transparency request on the mini, so our
# scrapes wait for Liel's and Sam's (one scraper at a time = no "unusual traffic").
# Henry points this at the existing shared lock; default is our own local file.
GOOGLE_LOCK_PATH = Path(os.environ.get("TUBESPY_GOOGLE_LOCK", OUR_ROOT / "build" / "google-scrape.lock"))

# --- Key handling (C): never fall back to a shared / Liel key ---
# When TUBESPY_NO_SHARED_KEY=1, the ~/.hermes/.env fallback is disabled and a
# missing YOUTUBE_DATA_API_KEY is a hard, clear error instead of a silent fallback.
NO_SHARED_KEY = _flag("TUBESPY_NO_SHARED_KEY", default=False)

# --- Shared raw data (E): read-only path to Liel's raw scrapes for the All tab ---
# Our code may READ this to show Liel's advertisers in All without re-scraping; it
# must NEVER write under it. None unless Henry sets it.
SHARED_RAW_DIR = Path(os.environ["TUBESPY_SHARED_RAW"]) if os.environ.get("TUBESPY_SHARED_RAW") else None

# --- Used-tab seed (F): the video(s) that seed the Used tab, no longer hard-coded ---
USED_SEED_VIDEO_IDS = [v.strip() for v in os.environ.get("TUBESPY_USED_SEED", "GmrgKvRelpk").split(",") if v.strip()]

# --- Publish target (G): default a SEPARATE preview site, never Liel's live page ---
# Liel's live library publishes to the slug below; we refuse to publish there.
LIVE_PUBLISH_SLUG = "youtube-competitor-library"
PUBLISH_DIR = Path(os.environ.get("TUBESPY_PUBLISH_DIR", OUR_ROOT / "build" / "preview"))
PUBLISH_SLUG = os.environ.get("TUBESPY_PUBLISH_SLUG", "coolina-library-preview")

# --- Schedule (never Sunday = Liel's refresh) ---
SKIP_WEEKDAY = 6                       # 0=Mon .. 6=Sun; we never run Sunday
RUN_TZ = os.environ.get("TUBESPY_RUN_TZ", "Asia/Jerusalem")
# Nightly run window (D): 00:30–02:30 Israel time by default.
RUN_WINDOW_START = os.environ.get("TUBESPY_WINDOW_START", "00:30")
RUN_WINDOW_END = os.environ.get("TUBESPY_WINDOW_END", "02:30")
# Hard wall-clock budget per night (D). 2h now; raise to 3h later via the env var.
NIGHTLY_BUDGET_SECONDS = int(os.environ.get("TUBESPY_BUDGET_SECONDS", str(2 * 3600)))

# --- Conservative scraping (a Google block hits the whole mini IP) ---
# Use the REAL Google Chrome, like Liel's main branch. With no fallback, an unset
# CHROME_PATH made run_nightly launch Playwright's BUNDLED Chromium (HeadlessChrome UA,
# navigator.webdriver) -- which Google bot-flags and blocks after ~20 ad pages, while
# Liel's real-Chrome runs open hundreds with no errors.
CHROME_PATH = os.environ.get("CHROME_PATH", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
SCRAPE_CONCURRENCY = 1                 # one advertiser at a time
# Max first-time (new) brand scrapes per night (D/I): 5 now; raise to 20 later.
MAX_NEW_BRANDS_PER_RUN = int(os.environ.get("TUBESPY_MAX_NEW_PER_RUN", "5"))
# The MAIN per-night throttle is the Google-request budget below: listing pages, ad-
# preview downloads AND ad detail pages all count toward it (so a preview burst can no
# longer sneak past). A run keeps scraping the next brand (smallest first, oldest-scraped
# first) while the budget and time remain. The planner packs brands against this budget.
MAX_AD_PAGES_PER_RUN = int(os.environ.get("TUBESPY_MAX_AD_PAGES_PER_RUN", "300"))
# Ad-preview downloads (resolve_preview_js) were a 4-wide uncounted burst that tripped
# Google's block. They now run one at a time with a short random pause, count toward the
# budget above, and have this own sub-cap. Concurrency/pause are configurable.
MAX_PREVIEWS_PER_RUN = int(os.environ.get("TUBESPY_MAX_PREVIEWS_PER_RUN", "50"))
# Discovery (Wednesday) has its OWN preview sub-budget, separate from the scrape's, so the
# scrape can never starve it. Discovery runs BEFORE the scrape on discovery nights. Both
# still count toward the one total Google budget above.
DISCOVERY_PREVIEWS_PER_RUN = int(os.environ.get("TUBESPY_DISCOVERY_PREVIEWS_PER_RUN", "30"))
PREVIEW_CONCURRENCY = int(os.environ.get("TUBESPY_PREVIEW_CONCURRENCY", "1"))
PREVIEW_PAUSE_MIN = float(os.environ.get("TUBESPY_PREVIEW_PAUSE_MIN", "1.0"))
PREVIEW_PAUSE_MAX = float(os.environ.get("TUBESPY_PREVIEW_PAUSE_MAX", "3.0"))
# OPTIONAL extra cap on how many brands a single run may touch. 0 = off (the ad-page
# budget is the limiter); set e.g. 1 for the strict one-brand-a-night mode.
MAX_BRANDS_PER_RUN = int(os.environ.get("TUBESPY_MAX_BRANDS_PER_RUN", "0"))
# Huge brands (e.g. 20,000 ads) are NOT skipped: above this ad count we list and scrape
# only the newest MAX_ADS_PER_BRAND, so a giant catalogue is bounded instead of taking
# a year. 0 for the threshold = never cap.
HUGE_BRAND_ADS_THRESHOLD = int(os.environ.get("TUBESPY_HUGE_BRAND_ADS", "2000"))
MAX_ADS_PER_BRAND = int(os.environ.get("TUBESPY_MAX_ADS_PER_BRAND", "500"))
# True giants we never scrape at all: advertiser IDs (AR...), comma-separated.
GIANT_SKIP_IDS = {s.strip() for s in os.environ.get("TUBESPY_GIANT_SKIP_IDS", "").split(",") if s.strip()}
PER_CREATIVE_SECONDS = float(os.environ.get("TUBESPY_PER_CREATIVE_SECONDS", "1.3"))
# Stop the whole night after this many Google "too many requests" (429) hits,
# counting even the ones the scraper retries per ad.
MAX_RATE_LIMIT_HITS = int(os.environ.get("TUBESPY_MAX_429", "2"))

# --- Discovery cadence: once a week on a fixed non-Sunday weekday, and only a
# handful of advertisers checked per night (each probe is a live Google request). ---
DISCOVERY_WEEKDAY = int(os.environ.get("TUBESPY_DISCOVERY_WEEKDAY", "2"))   # 0=Mon..6=Sun; 2=Wed
DISCOVERY_MAX_CHECKED = int(os.environ.get("TUBESPY_DISCOVERY_MAX", "10"))  # advertisers probed/night
# Candidates over the per-night limit, and ones whose Google check failed, are kept in
# the store's discovery_queue and retried next run. Give up after this many failed checks.
DISCOVERY_RETRY_MAX = int(os.environ.get("TUBESPY_DISCOVERY_RETRY_MAX", "5"))

# --- Tiers: how often each class of brand is refreshed (days) ---
TIER_CADENCE_DAYS = {"weekly": 7, "monthly": 30}
# A brand counts as "active" (weekly tier) if it ran ads within this window.
ACTIVE_WINDOW_DAYS = 30

# --- Landing-domain backfill (slow, gradual; fills the click-through domain of
# existing videos that pre-date scrape-time capture, so discovery gains seeds).
# Deliberately tiny and well-paced: a secondary job that must never burst Google
# nor eat the scrape budget. A few per night, spaced seconds apart, is the point.
BACKFILL_MAX_PER_RUN = int(os.environ.get("TUBESPY_BACKFILL_MAX_PER_RUN", "40"))
BACKFILL_ITEM_SECONDS = float(os.environ.get("TUBESPY_BACKFILL_ITEM_SECONDS", "6.0"))  # spacing per fetch
BACKFILL_BUDGET_SECONDS = int(os.environ.get("TUBESPY_BACKFILL_BUDGET_SECONDS", str(20 * 60)))  # <= nightly slice
