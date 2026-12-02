"""Nightly planner + store seed: last_ad_at comes from each brand's newest ad in the
library (so active brands tier weekly, not everything monthly), and the one-time seed
registers our already-scraped advertisers into the store as complete."""
import json
from datetime import datetime, timezone

import run_nightly as R
import refresh_policy


def _library(tmp_path, advertisers):
    lib = tmp_path / "library.json"
    lib.write_text(json.dumps({"schema_version": 2, "advertisers": advertisers}), encoding="utf-8")
    return lib


NOW = datetime(2026, 11, 29, tzinfo=timezone.utc)


def test_last_ad_at_by_advertiser_takes_the_newest_upload(tmp_path):
    lib = _library(tmp_path, [
        {"advertiser": {"google_advertiser_id": "AR10000000001", "name": "Co"},
         "videos": [{"video_id": "a", "upload_date": "2026-10-01T00:00:00Z"},
                    {"video_id": "b", "upload_date": "2026-11-20T00:00:00Z"},   # newest
                    {"video_id": "c", "upload_date": "2026-09-05T00:00:00Z"}]}])
    got = R._last_ad_at_by_advertiser(lib)
    assert got == {"AR10000000001": R._epoch("2026-11-20T00:00:00Z")}


def test_plan_brands_tiers_active_brand_weekly_not_monthly(tmp_path):
    from add_brand import Store
    lib = _library(tmp_path, [
        {"advertiser": {"google_advertiser_id": "AR10000000001", "name": "Active Co"},
         "snapshot_at": "2026-09-01T00:00:00+00:00",
         "videos": [{"video_id": "vvvvvvvvvvv", "upload_date": "2026-11-20T00:00:00Z"}]}])   # recent ad
    store = Store(tmp_path / "q.sqlite")
    R._seed_store(store, lib)                                  # registers Active Co complete @ snapshot
    plan = R._plan_brands(store, NOW, lib)
    selected = plan["selected"]
    assert [b["advertiser_id"] for b in selected] == ["AR10000000001"]
    b = selected[0]
    assert b["last_ad_at"] == R._epoch("2026-11-20T00:00:00Z")      # the bug: this used to be None
    assert refresh_policy.tier_for(b, NOW.timestamp()) == "weekly"  # active -> weekly, not monthly


def test_plan_brands_without_recent_ad_is_monthly(tmp_path):
    from add_brand import Store
    lib = _library(tmp_path, [
        {"advertiser": {"google_advertiser_id": "AR10000000002", "name": "Stale Co"},
         "snapshot_at": "2026-09-01T00:00:00+00:00",
         "videos": [{"video_id": "zzzzzzzzzzz", "upload_date": "2026-06-01T00:00:00Z"}]}])   # old ad
    store = Store(tmp_path / "q.sqlite")
    R._seed_store(store, lib)
    plan = R._plan_brands(store, NOW, lib)
    b = plan["selected"][0]
    assert refresh_policy.tier_for(b, NOW.timestamp()) == "monthly"  # newest ad > 30d -> monthly


def test_merge_discovery_candidates_prefers_pending_dedupes_and_excludes():
    pending = [{"advertiser_id": "ARwait", "source_domain": "w.com", "priority": 0}]
    discovered = [("ARwait", "w2.com"),       # already pending -> kept once, pending's domain wins
                  ("ARnew", "hot.com"),        # fresh, from a hot (priority) domain
                  ("ARknown", "k.com"),        # already in the library -> excluded
                  ("ARqueued", "q.com")]       # already queued to scrape -> excluded
    out = R._merge_discovery_candidates(
        pending, discovered, hot={"hot.com"},
        known={"ARknown"}, in_scrape={"ARqueued"})
    ids = [c["advertiser_id"] for c in out]
    assert set(ids) == {"ARwait", "ARnew"}                 # known + queued excluded, deduped
    assert out[0]["advertiser_id"] == "ARnew"              # priority (hot domain) first
    assert next(c for c in out if c["advertiser_id"] == "ARwait")["source_domain"] == "w.com"


def test_ad_count_by_advertiser_sums_creative_counts(tmp_path):
    lib = _library(tmp_path, [
        {"advertiser": {"google_advertiser_id": "AR10000000001", "name": "Co"},
         "videos": [{"video_id": "a", "creative_count": 3}, {"video_id": "b", "creative_count": 5}]},
        {"advertiser": {"google_advertiser_id": "AR10000000002", "name": "NoCounts"},
         "videos": [{"video_id": "c"}, {"video_id": "d"}]}])            # no creative_count -> video count
    got = R._ad_count_by_advertiser(lib)
    assert got == {"AR10000000001": 8, "AR10000000002": 2}


def test_partial_scrape_stays_due_and_resumes_first(tmp_path, monkeypatch):
    # A partial scrape marks the brand 'partial' (no completed_at) so the planner keeps
    # it due AND resumes it ahead of everything else next night.
    from add_brand import Store
    import nightly as N
    lib = _library(tmp_path, [
        {"advertiser": {"google_advertiser_id": "AR10000000009", "name": "Partial Co"},
         "snapshot_at": "2026-09-01T00:00:00+00:00",
         "videos": [{"video_id": "vvvvvvvvvvv", "upload_date": "2026-11-20T00:00:00Z", "creative_count": 9999}]}])
    store = Store(tmp_path / "q.sqlite")
    R._seed_store(store, lib)                                 # registers Partial Co complete
    # stub the raw->dataset build so _integrate_brand doesn't need a real scrape export
    monkeypatch.setattr(N, "build_advertiser_from_raw", lambda *a, **k: {
        "advertiser": {"google_advertiser_id": "AR10000000009", "name": "Partial Co"}, "videos": [{"video_id": "v"}]})
    brand = {"advertiser_id": "AR10000000009", "name": "Partial Co", "transparency_url": "u"}
    R._integrate_brand(brand, NOW, lib, store, complete=False)
    row = next(r for r in store.list() if r["advertiser_id"] == "AR10000000009")
    assert row["state"] == "partial" and row["completed_at"] is not None  # kept its old completed_at, not refreshed
    # add a small overdue brand that would normally win smallest-first; the partial one resumes first
    store.seed_completed([{"advertiser_id": "AR10000000010", "name": "Tiny", "completed_at": NOW.timestamp() - 40 * 86400}])
    selected = R._plan_brands(store, NOW, lib)["selected"]
    assert selected[0]["advertiser_id"] == "AR10000000009"               # the partial brand resumes first
    assert selected[0]["resuming"] is True


def test_seed_store_from_library_is_idempotent(tmp_path):
    from add_brand import Store
    lib = _library(tmp_path, [
        {"advertiser": {"google_advertiser_id": "AR10000000003", "name": "Seed Co"},
         "snapshot_at": "2026-09-01T00:00:00+00:00", "videos": []}])
    store = Store(tmp_path / "q.sqlite")
    assert R._seed_store(store, lib) == {"seeded": 1, "advertisers_in_library": 1}
    row = next(r for r in store.list() if r["advertiser_id"] == "AR10000000003")
    assert row["state"] == "complete"
    assert row["completed_at"] == R._epoch("2026-09-01T00:00:00+00:00")
    assert R._seed_store(store, lib)["seeded"] == 0            # re-run adds nothing
