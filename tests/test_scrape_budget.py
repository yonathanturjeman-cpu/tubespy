"""Per-run ad-page budget, refresh re-list merge, non-Latin slug, and resume capping."""
import asyncio
import json

import collect_all as C


async def _noop_sleep(_seconds=0):
    pass


def test_google_budget_unifies_listing_previews_ad_pages(monkeypatch):
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "300")
    monkeypatch.setenv("TUBESPY_MAX_PREVIEWS_PER_RUN", "50")
    C.reset_ad_pages()
    assert C.google_counts() == {"listing": 0, "previews": 0, "discovery_previews": 0, "ad_pages": 0, "total": 0}
    C._consume_listing(10); C._consume_previews(20); C._consume_ad_pages(30)
    assert C.google_counts() == {"listing": 10, "previews": 20, "discovery_previews": 0, "ad_pages": 30, "total": 60}
    # previews (and listing) count toward the TOTAL budget the planner packs against
    assert C.ad_pages_remaining() == 300 - 60
    # preview sub-cap: 50 - 20 = 30 (and well under the 240 total remaining)
    assert C.previews_remaining() == 30
    C._consume_previews(30)                      # hit the preview sub-cap
    assert C.previews_remaining() == 0
    assert C.ad_pages_remaining() == 300 - 90    # ad pages still have total budget left


def test_scrape_and_discovery_previews_have_separate_sub_budgets(monkeypatch):
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "300")
    monkeypatch.setenv("TUBESPY_MAX_PREVIEWS_PER_RUN", "50")
    monkeypatch.setenv("TUBESPY_DISCOVERY_PREVIEWS_PER_RUN", "30")
    C.reset_ad_pages()
    assert C.previews_remaining("scrape") == 50 and C.previews_remaining("discovery") == 30
    # the scrape spending its whole sub-cap does NOT touch discovery's
    C._consume_previews(50, "scrape")
    assert C.previews_remaining("scrape") == 0
    assert C.previews_remaining("discovery") == 30          # discovery is untouched
    C._consume_previews(30, "discovery")
    assert C.previews_remaining("discovery") == 0
    # both counted toward the one total Google budget
    g = C.google_counts()
    assert g["previews"] == 50 and g["discovery_previews"] == 30 and g["total"] == 80
    assert C.ad_pages_remaining() == 300 - 80


def test_discovery_previews_still_bounded_by_total_budget(monkeypatch):
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "300")
    monkeypatch.setenv("TUBESPY_DISCOVERY_PREVIEWS_PER_RUN", "30")
    C.reset_ad_pages()
    C._consume_ad_pages(285)                                 # total budget nearly spent
    assert C.previews_remaining("discovery") == 15          # 15 total left < 30 sub-cap


def test_previews_remaining_is_bounded_by_the_total_budget(monkeypatch):
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "10")
    monkeypatch.setenv("TUBESPY_MAX_PREVIEWS_PER_RUN", "50")
    C.reset_ad_pages()
    assert C.previews_remaining() == 10          # total budget (10) < preview sub-cap (50)


def test_resolve_preview_js_is_serial_capped_and_counted(monkeypatch):
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "300")
    monkeypatch.setenv("TUBESPY_MAX_PREVIEWS_PER_RUN", "50")
    monkeypatch.setenv("TUBESPY_PREVIEW_CONCURRENCY", "1")
    C.reset_ad_pages()
    inflight = {"now": 0, "max": 0}

    class Resp:
        status = 200
        async def text(self): return ""          # parsing result doesn't matter for this test

    class Req:
        async def get(self, js, timeout=0):
            inflight["now"] += 1
            inflight["max"] = max(inflight["max"], inflight["now"])
            await asyncio.sleep(0)                # yield so a burst would show as max > 1
            inflight["now"] -= 1
            return Resp()

    class Ctx:
        request = Req()

    targets = {f"https://adstransparency.google.com/advertiser/AR1/creative/CR{i:04d}": f"js{i}" for i in range(200)}
    asyncio.run(C.resolve_preview_js(Ctx(), targets, sleep=_noop_sleep))
    assert C.google_counts()["previews"] == 50   # capped at the sub-cap, not 200
    assert inflight["max"] == 1                    # ONE at a time, never a 4-wide burst


def test_preview_429_counts_toward_the_limit_and_stops_the_night(monkeypatch):
    import pytest
    monkeypatch.setenv("TUBESPY_MAX_429", "1")
    monkeypatch.setenv("TUBESPY_MAX_PREVIEWS_PER_RUN", "50")
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "300")
    C.reset_ad_pages(); C.reset_rate_limit()

    class Resp:
        status = 429
        async def text(self): return ""
    class Req:
        async def get(self, js, timeout=0): return Resp()
    class Ctx:
        request = Req()

    with pytest.raises(C.RateLimitExceeded):          # must NOT be swallowed by the retry
        asyncio.run(C.resolve_preview_js(Ctx(), {"u": "js"}, sleep=_noop_sleep))


def test_extract_one_counts_an_ad_page_when_it_opens(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "300")
    monkeypatch.setattr(C.asyncio, "sleep", _noop_sleep)
    C.reset_ad_pages()

    class Page:
        frames = []
        def on(self, *a): pass
        async def goto(self, *a, **k): return SimpleNamespace(status=200)
        async def wait_for_timeout(self, *a): pass
        def locator(self, *a): return self
        async def evaluate_all(self, *a): return []
        async def content(self): return "https://www.youtube.com/embed/abcdefghijk"
        async def inner_text(self): return "Ad details"
        async def close(self): pass
    class Ctx:
        async def new_page(self): return Page()

    assert C.ad_pages_opened() == 0
    asyncio.run(C.extract_one(Ctx(), "https://adstransparency.google.com/advertiser/AR15438241099155505153/creative/CR1",
                              0, asyncio.Semaphore(1)))
    assert C.ad_pages_opened() == 1                   # counted on the actual open, not when set aside


def test_slugify_non_latin_names_get_stable_unique_folders():
    assert C.slugify("HONGKONG GOBLIN") == "hongkong-goblin"        # Latin names unchanged
    a = C.slugify("武汉市瑞旺丰商贸有限公司")
    b = C.slugify("甘肃韵浩商贸有限公司")
    assert a.startswith("adv-") and b.startswith("adv-")
    assert a != b                                                   # different names -> different folders
    assert C.slugify("武汉市瑞旺丰商贸有限公司") == a                 # same name -> same folder (stable)
    assert C.slugify("") .startswith("adv-")                        # empty name still gets a folder


def _fake_browser():
    class FakePage:
        def on(self, *a): pass
        async def goto(self, *a, **k): pass
        async def close(self): pass
    class FakeCtx:
        async def new_page(self): return FakePage()
        async def close(self): pass
    class FakeBrowser:
        async def new_context(self, **k): return FakeCtx()
    return FakeBrowser()


def test_resume_cuts_huge_saved_list_and_uses_half_the_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "RAW", tmp_path)
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "300")
    monkeypatch.setenv("TUBESPY_HUGE_BRAND_ADS", "2000")
    monkeypatch.setenv("TUBESPY_MAX_ADS_PER_BRAND", "500")
    C.reset_ad_pages()

    name = "Huge Co"
    out = tmp_path / C.slugify(name)
    out.mkdir(parents=True)
    aid = "AR15438241099155505153"
    urls = [f"https://adstransparency.google.com/advertiser/{aid}/creative/CR{i:05d}" for i in range(3000)]
    C.write_json(out / "creative_urls.json", urls)
    (out / "summary.json").write_text(json.dumps({"status": "partial"}), encoding="utf-8")
    (out / "creative_video_results.jsonl").write_text("", encoding="utf-8")   # nothing read yet

    calls = []
    async def fake_extract_one(context, url, index, sem):
        calls.append(url)
        return {"index": index, "creative_url": url, "video_ids": [f"vid{index:05d}aa"],
                "variation_count": 1, "last_shown": None, "error": None}
    monkeypatch.setattr(C, "extract_one", fake_extract_one)
    monkeypatch.setattr(C, "_youtube_api_key", lambda: None)
    monkeypatch.setattr(C, "_api_stats_update", lambda *a, **k: None)
    monkeypatch.setattr(C, "fetch_youtube",
                        lambda vid, u: {"video_id": vid, "title": "t", "views": 1, "length_seconds": 100, "error": None})

    summary = asyncio.run(C.collect_advertiser(
        _fake_browser(), {"name": name, "transparency_url": f"https://adstransparency.google.com/advertiser/{aid}"}, 2))

    saved = json.loads((out / "creative_urls.json").read_text(encoding="utf-8"))
    assert len(saved) == 500                        # item 2: huge saved list cut to the newest 500
    assert len(calls) == 150                         # item 3: at most half the 300-page budget this run
    assert summary["status"] == "partial"            # still pending -> resumes next night
    assert summary["pending_creatives"] == 350       # 500 - 150


def test_resume_trim_never_drops_already_read_ads_goblin(tmp_path, monkeypatch):
    # GOBLIN: an OLD alphabetical saved list (4,692), 3,263 already read. The cut must
    # keep EVERY read ad (so the library's ~1,591 videos survive) and, since the read
    # count is over the cap, drop only the unread and complete the brand.
    monkeypatch.setattr(C, "RAW", tmp_path)
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "300")
    monkeypatch.setenv("TUBESPY_HUGE_BRAND_ADS", "2000")
    monkeypatch.setenv("TUBESPY_MAX_ADS_PER_BRAND", "500")
    C.reset_ad_pages()

    name = "HONGKONG GOBLIN"
    out = tmp_path / C.slugify(name)
    out.mkdir(parents=True)
    aid = "AR09919249097783508993"
    all_urls = [C.canonical_creative_url(f"https://adstransparency.google.com/advertiser/{aid}/creative/CR{i:05d}")
                for i in range(4692)]
    # saved by the OLD code: a plain JSON array (no order marker)
    C.write_json(out / "creative_urls.json", all_urls)
    (out / "summary.json").write_text(json.dumps({"status": "partial"}), encoding="utf-8")
    # 3,263 already read (error-free rows in creative_video_results.jsonl)
    read_urls = all_urls[:3263]
    (out / "creative_video_results.jsonl").write_text(
        "".join(json.dumps({"index": i, "creative_url": u, "video_ids": [f"vid{i:05d}aa"],
                            "variation_count": 1, "last_shown": None, "error": None}) + "\n"
                for i, u in enumerate(read_urls)), encoding="utf-8")

    calls = []
    async def fake_extract_one(context, url, index, sem):
        calls.append(url)
        return {"index": index, "creative_url": url, "video_ids": [f"new{index:05d}a"],
                "variation_count": 1, "last_shown": None, "error": None}
    monkeypatch.setattr(C, "extract_one", fake_extract_one)
    monkeypatch.setattr(C, "_youtube_api_key", lambda: None)
    monkeypatch.setattr(C, "_api_stats_update", lambda *a, **k: None)
    monkeypatch.setattr(C, "fetch_youtube",
                        lambda vid, u: {"video_id": vid, "title": "t", "views": 1, "length_seconds": 100, "error": None})

    summary = asyncio.run(C.collect_advertiser(
        _fake_browser(), {"name": name, "transparency_url": f"https://adstransparency.google.com/advertiser/{aid}"}, 2))

    saved = set(C.read_existing_creatives(out / "creative_urls.json"))
    assert set(read_urls) <= saved                   # EVERY already-read ad is kept (no data loss)
    assert len(saved) == 3263                         # read kept, unread (1,429) dropped
    assert calls == []                                # nothing new to open -> no ad pages
    assert summary["status"] == "complete"            # read count >= cap -> the brand completes


def test_ad_pages_budget_resets_counts_and_caps(monkeypatch):
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "300")
    C.reset_ad_pages()
    assert C.ad_pages_opened() == 0 and C.ad_pages_remaining() == 300
    C._consume_ad_pages(120)
    assert C.ad_pages_opened() == 120 and C.ad_pages_remaining() == 180
    C._consume_ad_pages(500)                      # over-consume clamps remaining at 0
    assert C.ad_pages_remaining() == 0
    C.reset_ad_pages()                            # a new night starts fresh
    assert C.ad_pages_remaining() == 300


def test_ad_pages_budget_zero_means_unlimited(monkeypatch):
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "0")
    C.reset_ad_pages()
    assert C.ad_pages_remaining() > 10 ** 8       # 0 => effectively unlimited


def test_budget_truncation_arithmetic(monkeypatch):
    # the slice collect_advertiser uses: only `remaining` of the pending ads are opened
    monkeypatch.setenv("TUBESPY_MAX_AD_PAGES_PER_RUN", "2")
    C.reset_ad_pages()
    pending_all = ["u1", "u2", "u3", "u4"]
    remaining = C.ad_pages_remaining()
    pending = pending_all[:remaining]
    assert pending == ["u1", "u2"]
    truncated = len(pending) < len(pending_all)
    assert truncated and (len(pending_all) - len(pending)) == 2   # two resume next night


def test_parse_count_for_the_huge_brand_self_cap():
    assert C._parse_count("27") == 27
    assert C._parse_count("5K") == 5000
    assert C._parse_count("2.5K") == 2500
    assert C._parse_count("1,120") == 1120
    assert C._parse_count("3M") == 3_000_000
    assert C._parse_count(None) is None and C._parse_count("") is None


def test_merge_refreshed_creatives_appends_only_new_ads():
    existing = ["a", "b", "c"]
    listed = ["b", "c", "d", "e"]                 # d, e are new; a dropped from the live grid but kept
    urls, new = C.merge_refreshed_creatives(existing, listed)
    assert new == ["d", "e"]                      # only the genuinely new ads
    assert urls == ["a", "b", "c", "d", "e"]      # saved list preserved + new appended
    # the bug this fixes: reusing `existing` alone would yield no new ads on a refresh
    assert C.merge_refreshed_creatives(existing, existing)[1] == []
