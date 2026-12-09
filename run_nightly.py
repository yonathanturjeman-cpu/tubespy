#!/usr/bin/env python3
"""THE single nightly entry point for our isolated Coolina library on the mini.

Runs the whole night in order, and STOPS THE WHOLE NIGHT at the first Google block:

  1. plan      - which brands are due tonight (refresh_policy), capped to the budget
  2. scrape    - one advertiser at a time, under the mini-wide Google lock
  3. backfill  - a tiny landing-domain slice  +  discovery snowball/screen (queues
                 new advertisers for a FUTURE night; it does not scrape them now)
  4. suggest   - rebuild the weekly Suggestions
  5. publish   - build the library (+ Liel's shared raw, read-only, for All) and
                 publish to OUR preview target -- never Liel's live page

Safety rails (all configurable in mini_config / TUBESPY_* env):
  * never Sunday, only inside the run window (default 00:30-02:30 Asia/Jerusalem)
  * one scrape at a time; every Google request waits on the shared lock
  * hard wall-clock budget (default 2h) and max new brands/night (default 5)
  * first "too many requests" / "unusual traffic" -> stop everything, exit non-zero
  * logs to our own folder; ANY failure (including a block) exits non-zero so
    Henry's Slack alert fires.

The pure decisions (window, block detection, publish guard, shared-raw) live in
nightly.py and are unit-tested; this file is the live glue, validated on deploy."""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time as _time
from datetime import datetime, timezone
from pathlib import Path

import mini_config
import nightly

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

log = logging.getLogger("nightly")


def _now_local() -> datetime:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo(mini_config.RUN_TZ))
        except Exception:
            pass
    return datetime.now(timezone.utc)


def _setup_logging() -> Path:
    mini_config.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    path = mini_config.LOGS_DIR / f"nightly-{_now_local():%Y%m%d}.log"
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler(sys.stderr)])
    return path


def _epoch(iso) -> float | None:
    """Epoch seconds from an ISO-8601 string (Z or offset), or None if unparseable."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _last_ad_at_by_advertiser(lib_path: Path) -> dict:
    """advertiser_id -> epoch secs of its NEWEST ad (latest video upload_date). The
    planner tiers a brand weekly when its newest ad is recent, else monthly; without
    this, every brand looked inactive and fell to the monthly tier. Empty if no library."""
    out: dict = {}
    if not lib_path.exists():
        return out
    try:
        lib = json.loads(lib_path.read_text(encoding="utf-8"))
    except Exception:
        return out
    for a in lib.get("advertisers", []):
        aid = (a.get("advertiser") or {}).get("google_advertiser_id")
        if not aid:
            continue
        newest = None
        for v in a.get("videos", []):
            ts = _epoch(v.get("upload_date"))
            if ts is not None and (newest is None or ts > newest):
                newest = ts
        if newest is not None:
            out[aid] = newest
    return out


def _unread_for_brand(name) -> int | None:
    """Ad pages still pending for a partly-done brand, from its last run's summary
    (pending_creatives). None when unknown (the planner then falls back to the estimate)."""
    import collect_all
    sp = mini_config.EXPORTS_DIR / collect_all.slugify(name or "") / "summary.json"
    try:
        value = json.loads(sp.read_text(encoding="utf-8")).get("pending_creatives")
        return int(value) if value is not None else None
    except Exception:
        return None


def _ad_count_by_advertiser(lib_path: Path) -> dict:
    """advertiser_id -> its real ad (creative) count in the library, for a time estimate
    based on real numbers (not a flat guess) and the smallest-first ordering. Uses the
    summed creative_count, falling back to the video count."""
    out: dict = {}
    if not lib_path.exists():
        return out
    try:
        lib = json.loads(lib_path.read_text(encoding="utf-8"))
    except Exception:
        return out
    for a in lib.get("advertisers", []):
        aid = (a.get("advertiser") or {}).get("google_advertiser_id")
        if not aid:
            continue
        videos = a.get("videos") or []
        creatives = sum(int(v.get("creative_count") or 0) for v in videos)
        out[aid] = creatives or len(videos)
    return out


def _plan_brands(store, now_local: datetime, lib_path: Path | None = None):
    """Due brands for tonight. last_ad_at and ad_count come from the library so active
    brands tier weekly and the estimate/ordering use real ad counts; a brand whose
    scrape is mid-way (store state 'partial') resumes first."""
    import refresh_policy
    now_ts = now_local.timestamp()
    last_ad = _last_ad_at_by_advertiser(lib_path) if lib_path else {}
    ad_count = _ad_count_by_advertiser(lib_path) if lib_path else {}
    brands = []
    for row in store.list():
        if row.get("state") == "inactive":
            continue
        aid = row.get("advertiser_id")
        if aid in mini_config.GIANT_SKIP_IDS:        # owner's true-giant skip list: never scrape
            continue
        # Prefer the library's real creative count; fall back to the count the discovery
        # check saved in the store (so a new brand estimates from 27-300, not 1500).
        count = ad_count.get(aid)
        if count is None:
            count = row.get("ad_count")
        resuming = row.get("state") == "partial"
        brands.append({"advertiser_id": aid,
                       "name": row.get("name"), "transparency_url": row.get("url"),
                       "last_scraped_at": row.get("completed_at"),
                       "last_ad_at": last_ad.get(aid), "ad_count": count,
                       "resuming": resuming,
                       # unread ads left for a partial brand, so the planner reserves only
                       # that (capped at half the budget) and other brands still fit tonight.
                       "unread": _unread_for_brand(row.get("name")) if resuming else None})
    plan = refresh_policy.plan_run(brands, now_ts,
                                   budget_s=mini_config.NIGHTLY_BUDGET_SECONDS,
                                   per_creative_s=mini_config.PER_CREATIVE_SECONDS,
                                   max_new=mini_config.MAX_NEW_BRANDS_PER_RUN,
                                   max_brands=mini_config.MAX_BRANDS_PER_RUN,
                                   max_ad_pages=mini_config.MAX_AD_PAGES_PER_RUN)
    return plan


def _seed_store(store, lib_path: Path) -> dict:
    """One-time, idempotent: register OUR already-scraped advertisers (from library.json)
    into the store as COMPLETE with their snapshot time, so the nightly planner sees and
    refreshes them. Safe to re-run -- advertisers already in the store are left untouched."""
    if not lib_path.exists():
        return {"seeded": 0, "reason": "no library.json"}
    lib = json.loads(lib_path.read_text(encoding="utf-8"))
    records = []
    for a in lib.get("advertisers", []):
        adv = a.get("advertiser") or {}
        aid = adv.get("google_advertiser_id")
        if not aid:
            continue
        records.append({"advertiser_id": aid, "name": adv.get("name") or aid,
                        "completed_at": _epoch(a.get("snapshot_at"))})
    added = store.seed_completed(records)
    return {"seeded": added, "advertisers_in_library": len(records)}


async def _run_async(now_local: datetime, deadline: float, dry_run: bool) -> dict:
    import collect_all
    from add_brand import Store
    collect_all.RAW = mini_config.EXPORTS_DIR            # keep every raw scrape in OUR exports
    collect_all.reset_rate_limit()                      # fresh 429 counter for the night
    collect_all.reset_ad_pages()                        # fresh per-run ad-page budget

    store = Store(mini_config.STORE_PATH)
    lib_path = mini_config.OUR_ROOT / "public" / "data" / "library.json"
    report = {"scraped": [], "blocked": False, "backfill": None, "discovery": None,
              "suggestions": None, "published": None, "errors": []}

    # 1) PLAN
    plan = _plan_brands(store, now_local, lib_path)
    selected = plan.get("selected", [])
    report["plan"] = {"selected": len(selected), "deferred": len(plan.get("deferred", [])),
                      "estimated_seconds": plan.get("estimated_seconds")}
    log.info("plan: %d brand(s) due tonight, %d deferred (budget %ds, max_new %d)",
             len(selected), len(plan.get("deferred", [])), mini_config.NIGHTLY_BUDGET_SECONDS,
             mini_config.MAX_NEW_BRANDS_PER_RUN)
    if dry_run:
        report["plan_only"] = [b.get("name") for b in selected]
        return report

    from brand_worker import RestrictedBrowser
    from playwright.async_api import async_playwright
    import landing_backfill
    prio = _priority_ids(store)
    run_discovery = now_local.weekday() == mini_config.DISCOVERY_WEEKDAY
    report["discovery"] = {"skipped": "not the weekly discovery weekday"} if not run_discovery else {"skipped": "budget/library"}

    # 2) DISCOVERY runs BEFORE the scrape on discovery nights, so it claims its own preview
    # budget before the scrape spends the shared total Google budget.
    if run_discovery and _time.monotonic() < deadline and lib_path.exists():
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, executable_path=mini_config.CHROME_PATH)
            context = await browser.new_context(locale="en-US")
            try:
                report["discovery"] = await _discover_and_screen(context, store, lib_path, prio, now_local)
                log.info("discovery: %s", report["discovery"])
            except (nightly.NightBlocked, collect_all.RateLimitExceeded) as exc:
                report["blocked"] = True
                raise nightly.NightBlocked(str(exc))
            finally:
                await context.close(); await browser.close()

    # 3) SCRAPE (one at a time, under the shared Google lock; stop the night on a block)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, executable_path=mini_config.CHROME_PATH)
        try:
            for brand in selected:
                if _time.monotonic() >= deadline:
                    log.info("budget reached; deferring the rest of the scrape queue")
                    break
                if collect_all.ad_pages_remaining() <= 0:
                    log.info("ad-page budget spent (%d); deferring the rest of the scrape queue",
                             collect_all.ad_pages_opened())
                    break
                name, url = brand.get("name"), brand.get("transparency_url")
                if not (name and url):
                    continue
                # Huge brands aren't skipped: above the threshold we list/scrape only the
                # newest MAX_ADS_PER_BRAND so a 20,000-ad catalogue is bounded.
                max_ads = _max_ads_for(brand.get("ad_count"))
                if max_ads:
                    log.info("scrape: %s is huge (%s ads) -> newest %d only", name, brand.get("ad_count"), max_ads)
                log.info("scrape: %s", name)
                try:
                    with collect_all.google_lock("scrape:" + collect_all.slugify(name)):
                        summary = await collect_all.collect_advertiser(
                            RestrictedBrowser(browser), {"name": name, "transparency_url": url},
                            mini_config.SCRAPE_CONCURRENCY, max_ads=max_ads)
                except collect_all.RateLimitExceeded as exc:
                    report["blocked"] = True
                    _mark_partial_on_block(brand, store)   # resume where it stopped, don't re-list
                    raise nightly.NightBlocked(f"429 threshold reached while scraping {name}: {exc}")
                if nightly.is_block_signal(summary):
                    report["blocked"] = True
                    _mark_partial_on_block(brand, store)
                    raise nightly.NightBlocked(f"Google block while scraping {name}: {summary.get('reason') or summary.get('status')}")
                # Build this brand's videos into library.json now. A PARTIAL run (stopped
                # by the ad-page budget) keeps its progress but stays due so it resumes
                # the same brand next night; only a COMPLETE run is marked scraped (#1).
                complete = summary.get("status") == "complete"
                integrated = _integrate_brand(brand, now_local, lib_path, store, complete=complete)
                report["scraped"].append({"name": name, "status": summary.get("status"),
                                          "pending_creatives": summary.get("pending_creatives"),
                                          "videos": integrated.get("videos"), "integrated": integrated.get("ok")})
                if not complete:
                    log.info("scrape: %s is PARTIAL (%s ads pending); resumes next night",
                             name, summary.get("pending_creatives"))
        finally:
            await browser.close()

    # 4) BACKFILL (tiny slice, after the scrape)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, executable_path=mini_config.CHROME_PATH)
        context = await browser.new_context(locale="en-US")
        try:
            if _time.monotonic() < deadline and lib_path.exists():
                fetch = landing_backfill.make_live_fetch(context)       # self-locks each fetch
                # Backfill rate (ads per night) is configurable via TUBESPY_BACKFILL_MAX_PER_RUN
                # (default 40); pass it explicitly so it can be raised later with Liel's OK.
                report["backfill"] = await landing_backfill.backfill_once(
                    lib_path, fetch, when=now_local, priority_video_ids=prio,
                    max_per_run=mini_config.BACKFILL_MAX_PER_RUN)
                log.info("backfill: rate=%d %s", mini_config.BACKFILL_MAX_PER_RUN, report["backfill"])
        except (nightly.NightBlocked, collect_all.RateLimitExceeded) as exc:
            report["blocked"] = True
            raise nightly.NightBlocked(str(exc))
        finally:
            await context.close(); await browser.close()

    # 5) SUGGESTIONS
    # The FULL library the public sees: our advertisers + Liel's shared raw (read-only).
    # Suggestions AND publish both use it, so Suggestions can pick from Liel's brands too.
    all_tab = _merged_all_tab(lib_path, now_local)
    item_states = store.item_states()

    import suggestions
    sugg_path = mini_config.OUR_ROOT / "public" / "data" / "suggestions.json"
    if all_tab.get("advertisers"):
        # Seed the durable no-repeat history once from every video ever suggested
        # (idempotent/add-only), then refresh against the store-backed history so a
        # fresh mini never re-offers old picks and each refresh is 10 NEW ones.
        suggestions.seed_store_history(store, sugg_path, suggestions.HISTORY_PATH)
        report["suggestions"] = suggestions.run_refresh(
            lib_path, item_states, sugg_path, when=now_local,
            history_get=store.suggested_history, history_add=store.add_suggested,
            dataset=all_tab)
        log.info("suggestions: %s", report["suggestions"])

    # 6) PUBLISH (full site to OUR preview; never Liel's live page)
    report["published"] = _publish(all_tab, item_states, now_local)
    log.info("published: %s", report["published"])

    report["google"] = collect_all.google_counts()      # listing / previews / ad pages / total
    _log_step_summary(report)
    return report


def _log_step_summary(report: dict) -> None:
    """One log line per nightly step with its counts, so the record is complete even if
    the final combined summary is truncated."""
    def j(v):
        return json.dumps(v, default=str) if v is not None else "skipped"
    log.info("STEP plan        | %s", j(report.get("plan")))
    log.info("STEP scrape      | scraped=%d %s", len(report.get("scraped") or []), j(report.get("scraped")))
    log.info("STEP backfill    | %s", j(report.get("backfill")))
    log.info("STEP discovery   | %s", j(report.get("discovery")))
    log.info("STEP suggestions | %s", j(report.get("suggestions")))
    log.info("STEP publish     | %s", j(report.get("published")))
    g = report.get("google") or {}
    log.info("GOOGLE requests  | listing=%s previews=%s discovery_previews=%s ad_pages=%s total=%s",
             g.get("listing"), g.get("previews"), g.get("discovery_previews"), g.get("ad_pages"), g.get("total"))


def _max_ads_for(ad_count) -> int | None:
    """Newest-N cap for a huge brand: MAX_ADS_PER_BRAND when the ad count is over the
    threshold, else None (scrape all). Threshold 0 disables capping."""
    t = mini_config.HUGE_BRAND_ADS_THRESHOLD
    if t and ad_count and ad_count > t:
        return mini_config.MAX_ADS_PER_BRAND
    return None


def _mark_partial_on_block(brand: dict, store) -> None:
    """A Google block mid-scrape: mark the brand 'partial' (status + store state) so the
    next night RESUMES where it stopped instead of re-listing all its ads. Progress is
    already saved incrementally in the raw export; this just flags it to resume."""
    import collect_all
    slug = collect_all.slugify(brand.get("name") or "")
    out = mini_config.EXPORTS_DIR / slug
    try:
        sp = out / "summary.json"
        data = {}
        if sp.exists():
            try:
                data = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data.update({"status": "partial", "truncated": True, "stopped_by_block": True})
        out.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        log.warning("block-resume: could not flag %s partial: %s", brand.get("name"), exc)
    store_id = brand.get("advertiser_id")
    if store_id:
        try:
            with store.connect() as db:
                db.execute("UPDATE brands SET state='partial', message=? WHERE advertiser_id=?",
                           ("Stopped by a Google block; resumes next night.", store_id))
        except Exception as exc:
            log.warning("block-resume: could not mark %s partial in store: %s", store_id, exc)


def _integrate_brand(brand: dict, now_local: datetime, lib_path: Path, store, complete: bool = True) -> dict:
    """Build this brand's videos from its fresh raw export into library.json (insert/
    replace by advertiser ID). A COMPLETE scrape records completed_at and marks the brand
    scraped so the planner won't re-run it every night; a PARTIAL scrape keeps the videos
    but marks the brand 'partial' (no completed_at) so it stays due and resumes next night."""
    import collect_all
    import time as _t
    slug = collect_all.slugify(brand.get("name") or "")
    dataset = nightly.build_advertiser_from_raw(mini_config.EXPORTS_DIR / slug, now_local)
    if not dataset:
        log.warning("integrate: no usable videos built for %s", brand.get("name"))
        return {"ok": False, "videos": 0}
    aid = dataset["advertiser"]["google_advertiser_id"]

    if lib_path.exists():
        library_doc = json.loads(lib_path.read_text(encoding="utf-8"))
    else:
        library_doc = {"schema_version": 2, "snapshot_at": now_local.isoformat(),
                       "source_summary": {}, "advertisers": [],
                       "provenance": {"platform": "Google Ads Transparency Center + YouTube",
                                      "media_policy": "Native YouTube embeds only; videos are not downloaded or rehosted.",
                                      "foreplay_dependency": False}}
    merged = nightly.merge_advertiser(library_doc, dataset)
    lib_path.parent.mkdir(parents=True, exist_ok=True)
    lib_path.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    store_id = brand.get("advertiser_id") or aid
    try:
        with store.connect() as db:
            if complete:
                db.execute("UPDATE brands SET state='complete', completed_at=?, message=? WHERE advertiser_id=?",
                           (_t.time(), "Scraped and built into the library.", store_id))
            else:
                # Partial: keep it due (no completed_at change) and flag it to resume first.
                db.execute("UPDATE brands SET state='partial', message=? WHERE advertiser_id=?",
                           ("Partial scrape; resumes next night.", store_id))
    except Exception as exc:
        log.warning("integrate: could not record scrape state for %s: %s", store_id, exc)
    return {"ok": True, "videos": len(dataset["videos"]), "advertiser_id": aid, "complete": complete}


def _priority_ids(store) -> set:
    ids = {v for v, s in store.item_states().items() if s == "used"}
    try:
        sugg = json.loads((mini_config.OUR_ROOT / "public/data/suggestions.json").read_text(encoding="utf-8"))
        ids |= {r["video_id"] for r in sugg.get("suggestions", [])}
    except Exception:
        pass
    return ids


def _norm_name(name) -> str:
    """A normalized brand name for matching the SAME company under a second advertiser ID
    (almost-identical names, e.g. 'Xun Meng International Limited'). Lowercases, drops
    punctuation and common company-form words/suffixes, collapses spaces."""
    import re
    n = re.sub(r"[^\w\s]", " ", (name or "").casefold())
    n = re.sub(r"(有限公司|股份有限公司|集团)", " ", n)
    n = re.sub(r"\b(co|ltd|limited|llc|inc|incorporated|holdings?|group|international|company|corp|corporation)\b", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def _merge_discovery_candidates(pending, discovered, hot, known, in_scrape) -> list[dict]:
    """Merge candidates waiting in the store (over-limit or check-failed from prior
    nights) with freshly snowballed ones, de-duped by advertiser_id, dropping any we
    already hold or already have queued to scrape. Pending come first (they have waited);
    priority (Used/Suggested source) is ordered first overall."""
    by_id: dict = {}
    for p in pending:
        aid = p.get("advertiser_id")
        if aid:
            by_id[aid] = {"advertiser_id": aid, "name": aid,
                          "source_domain": p.get("source_domain"), "priority": bool(p.get("priority"))}
    for aid, domain in discovered:
        by_id.setdefault(aid, {"advertiser_id": aid, "name": aid,
                               "source_domain": domain, "priority": domain in hot})
    skip = set(known) | set(in_scrape)
    cands = [c for c in by_id.values() if c["advertiser_id"] not in skip]
    cands.sort(key=lambda c: 0 if c["priority"] else 1)   # priority first; dict order is stable otherwise
    return cands


async def _discover_and_screen(context, store, lib_path, prio, now_local) -> dict:
    """Snowball our landing-domain seeds -> screen candidates -> queue the survivors
    for a FUTURE night (we do not scrape them now). Candidates over the per-night probe
    limit, and ones whose Google check failed, are kept in the store's discovery_queue
    and retried on later nights instead of being lost. All Google requests self-lock."""
    import discovery, screening, own_brands, junk_domains
    library = json.loads(lib_path.read_text(encoding="utf-8"))
    junk = junk_domains.find_junk_domains(library.get("advertisers", []))
    store.prune_exhausted_discovery(mini_config.DISCOVERY_RETRY_MAX)   # drop give-ups before planning
    pending = store.pending_discovery(max_attempts=mini_config.DISCOVERY_RETRY_MAX)
    seeds = sorted({d for a in library.get("advertisers", []) for d in discovery.landing_domains(a)
                    if not own_brands.is_own_domain(d) and not junk_domains.is_junk(d, junk)})
    if not seeds and not pending:
        return {"seeds": 0, "pending": 0, "queued": []}
    lookup = {}
    if seeds:
        page = await context.new_page()
        try:
            for d in seeds:
                lookup[d] = await discovery.advertisers_for_domain(page, d)   # self-locked
        finally:
            await page.close()
    known = {(a.get("advertiser") or {}).get("google_advertiser_id") for a in library.get("advertisers", [])}
    known.discard(None)
    discovered = discovery.snowball_sources(seeds, known, lookup.get) if seeds else []
    hot = discovery.priority_domains(library, prio)
    in_scrape = {b.get("advertiser_id") for b in store.list()}
    candidates = _merge_discovery_candidates(pending, discovered, hot, known, in_scrape)

    found_total = len(candidates)
    to_check = candidates[:mini_config.DISCOVERY_MAX_CHECKED]
    overflow = candidates[mini_config.DISCOVERY_MAX_CHECKED:]
    # over the per-night limit: keep for next run (NOT an attempt -- they were never checked)
    store.queue_discovery([{**c, "reason": "over-limit"} for c in overflow], attempted=False)

    probes = {}
    for c in to_check:
        aid = c["advertiser_id"]
        pg = await context.new_page()
        try:
            probe = await screening.probe_advertiser(pg, aid, now=now_local)
            probes[aid] = probe
            if probe.get("name"):
                c["name"] = probe["name"]
            if probe.get("us_video_ads") is None:
                log.warning("discovery probe %s read no ad count (name=%s, samples=%d)",
                            aid, probe.get("name"), len(probe.get("samples") or []))
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            if nightly.is_block_signal(detail):
                raise nightly.NightBlocked(f"Google block during discovery probe: {exc}")
            # Record the REAL failure so it shows up as the check-failed reason, not a
            # silent empty probe (Henry's #1: every failed check must log its cause).
            log.warning("discovery probe FAILED %s: %s", aid, detail)
            probes[aid] = {"probe_error": detail}
        finally:
            await pg.close()
    # (4a / 4c) Never SEND a brand we already have to screening. A known advertiser can
    # appear under a SECOND id with an almost-identical name (e.g. "Xun Meng International
    # Limited"); the id-based exclusion at merge misses it, so match on the probed NAME too,
    # and dedup candidates that share a normalized name (same company, different ids).
    known_names = {_norm_name(b.get("name")) for b in store.list()}
    known_names |= {_norm_name((a.get("advertiser") or {}).get("name")) for a in library.get("advertisers", [])}
    known_names.discard("")
    filtered, seen_names, dropped_known, dropped_dup = [], set(), [], []
    for c in to_check:
        nm = _norm_name(c.get("name"))
        if nm and nm in known_names:
            dropped_known.append(c["advertiser_id"]); continue        # already in our store (dup id)
        if nm and nm in seen_names:
            dropped_dup.append(c["advertiser_id"]); continue          # same company, second id
        if nm:
            seen_names.add(nm)
        filtered.append(c)
    if dropped_known or dropped_dup:
        log.info("discovery: dropped %d already-in-store (dup-id) + %d same-name duplicates before screening: %s",
                 len(dropped_known), len(dropped_dup), dropped_known + dropped_dup)
        store.dequeue_discovery(dropped_known + dropped_dup)          # resolved -> leave the queue
    to_check = filtered

    screened = screening.screen_candidates(to_check, lambda a: probes.get(a, {}),
                                           screening.classify_with_haiku, junk=junk,
                                           giant_skip=mini_config.GIANT_SKIP_IDS)
    passed_ids = [p["advertiser_id"] for p in screened["passed"]]
    queued = discovery.queue_new_advertisers(store, passed_ids,
                                             name_fn=lambda a: next((p.get("name") for p in screened["passed"] if p["advertiser_id"] == a), a))
    # Save each queued brand's real ad count so the planner estimates from it (and the
    # scraper caps a huge one to the newest N) instead of assuming 1500.
    for p in screened["passed"]:
        store.set_ad_count(p["advertiser_id"], p.get("us_video_ads"))
    # failed checks -> retry next night (bumps the attempt count); resolved candidates
    # (passed or permanently skipped) leave the queue.
    store.queue_discovery([{**r, "reason": "check-failed"} for r in screened["retry"]], attempted=True)
    store.dequeue_discovery(passed_ids + [s["advertiser_id"] for s in screened["skipped"]])
    gaveup = store.prune_exhausted_discovery(mini_config.DISCOVERY_RETRY_MAX)

    _log_discovery(screened, found_total, len(to_check), len(overflow), len(pending), gaveup)
    return {"seeds": len(seeds), "pending": len(pending), "found": found_total,
            "checked": len(to_check), "over_limit_requeued": len(overflow),
            "passed": len(screened["passed"]), "queued": queued,
            "skipped": len(screened["skipped"]), "retry": len(screened["retry"]),
            "gave_up": len(gaveup)}


def _log_discovery(screened: dict, found: int, checked: int, overflow: int,
                   pending: int, gaveup: list) -> None:
    """Per Henry's patch: one line per passed / skipped / retried candidate with its
    numbers, plus a count per skip reason -- so a night's discovery is fully auditable."""
    from collections import Counter
    log.info("discovery: found=%d (pending=%d) checked=%d over_limit_requeued=%d",
             found, pending, checked, overflow)
    for p in screened["passed"]:
        log.info("discovery PASS  %s | %s | ads=%s idle=%sd english=%s fit=%s",
                 p.get("advertiser_id"), p.get("name"), p.get("us_video_ads"),
                 p.get("days_since_active"), p.get("english_count"), p.get("fit"))
    for r in screened["retry"]:
        log.info("discovery RETRY %s | %s | check-failed (%s)",
                 r.get("advertiser_id"), r.get("name"),
                 r.get("detail") or r.get("reason"))
    for s in screened["skipped"]:
        nums = {k: s[k] for k in ("us_video_ads", "days_since_active", "english_count", "languages") if k in s}
        log.info("discovery SKIP  %s | %s | %s %s",
                 s.get("advertiser_id"), s.get("name"), s.get("reason"), nums or "")
    counts = Counter(s["reason"] for s in screened["skipped"])
    if counts:
        log.info("discovery skip counts: %s", dict(counts))
    if gaveup:
        log.info("discovery gave up (too many failed checks): %s", gaveup)


def _merged_all_tab(lib_path: Path, now_local: datetime) -> dict:
    """The All-tab library the public sees: our advertisers + Liel's shared raw
    (READ-ONLY; never mutated). Used for both Suggestions and publish so they agree."""
    our = json.loads(lib_path.read_text(encoding="utf-8")) if lib_path.exists() else {"schema_version": 2, "advertisers": []}
    shared = nightly.read_shared_advertisers(mini_config.SHARED_RAW_DIR, now_local)   # read-only; may be []
    return nightly.merge_all_tab(our, shared)


def _publish(merged: dict, item_states: dict, now_local: datetime) -> dict:
    """Build the COMPLETE static site folder (index.html, app.js, styles.css + data)
    into OUR preview target, with the All-tab library (our brands + Liel's shared raw,
    READ-ONLY). Henry uploads this folder to a separate preview link. Refuses, as a hard
    backstop, to publish to Liel's live slug/path. Never writes under the shared raw."""
    import library as lib_mod
    import shutil
    nightly.assert_safe_publish_target(mini_config.PUBLISH_SLUG, mini_config.PUBLISH_DIR)
    # The preview can't reach the Mini's API, so snapshot the owner's Used / Not relevant
    # list into the published data: Not relevant stays hidden and Used stays on the Used
    # tab for EVERYONE (one night delay). Browser-local clicks still apply on top.
    merged = dict(merged)
    merged["item_states"] = dict(item_states or {})

    public_dir = mini_config.OUR_ROOT / "public"
    # Stage the full allowlisted site (html/js/css + data/library.json) into the target,
    # then overwrite data/library.json with the merged (shared-included) All-tab data so
    # our own public/ copy is never polluted with Liel's advertisers.
    stage = lib_mod.build_stage(public_dir, mini_config.PUBLISH_DIR)
    (stage / "data" / "library.json").write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    # build_stage does not allowlist data/suggestions.json, so the preview's Suggestions
    # tab would be empty — copy the current suggestions file into the published folder.
    sugg_src = public_dir / "data" / "suggestions.json"
    if sugg_src.exists():
        shutil.copyfile(sugg_src, stage / "data" / "suggestions.json")

    files = sorted(p.name for p in stage.glob("*") if p.is_file())
    return {"target": str(stage), "slug": mini_config.PUBLISH_SLUG, "files": files,
            "advertisers": len(merged["advertisers"]),
            "shared_included": merged.get("source_summary", {}).get("shared_advertisers_included", 0),
            "item_states_embedded": len(merged["item_states"]),
            "suggestions_copied": sugg_src.exists()}


def main() -> int:
    parser = argparse.ArgumentParser(description="Nightly Coolina library run (isolated).")
    parser.add_argument("--force", action="store_true", help="ignore the day/window gate (manual run)")
    parser.add_argument("--dry-run", action="store_true", help="plan only; no scraping or publishing")
    parser.add_argument("--seed-store", action="store_true",
                        help="one-time, idempotent: register our scraped advertisers (from "
                             "library.json) into the store as complete, then exit")
    args = parser.parse_args()
    log_path = _setup_logging()
    now_local = _now_local()
    log.info("=== nightly start %s (%s) log=%s ===", now_local.isoformat(), mini_config.RUN_TZ, log_path)

    if args.seed_store:
        from add_brand import Store
        store = Store(mini_config.STORE_PATH)
        lib_path = mini_config.OUR_ROOT / "public" / "data" / "library.json"
        result = _seed_store(store, lib_path)
        log.info("seed-store: %s", result)
        print(json.dumps(result))
        return 0

    ok, reason = nightly.should_run(now_local)
    if not ok and not args.force:
        log.info("not running: %s", reason)
        return 0

    if mini_config.NO_SHARED_KEY and not os.environ.get("YOUTUBE_DATA_API_KEY"):
        log.error("YOUTUBE_DATA_API_KEY is not set and shared-key fallback is disabled; aborting.")
        return 1

    # Make the scraper's 429 counter stop the night after MAX_RATE_LIMIT_HITS hits.
    os.environ["TUBESPY_MAX_429"] = str(mini_config.MAX_RATE_LIMIT_HITS)

    deadline = _time.monotonic() + mini_config.NIGHTLY_BUDGET_SECONDS
    try:
        import asyncio
        report = asyncio.run(_run_async(now_local, deadline, args.dry_run))
    except nightly.NightBlocked as block:
        import collect_all
        log.error("BLOCK — stopping the whole night: %s", block)
        log.error("GOOGLE requests at block | %s", collect_all.google_counts())
        return 2
    except Exception:
        log.exception("nightly run failed")
        return 1

    if report.get("errors"):
        log.error("nightly finished with errors: %s", report["errors"])
        return 1
    log.info("=== nightly done: %s ===", json.dumps(report, default=str)[:800])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
