"""Per-run ad-page budget, refresh re-list merge, non-Latin slug, and resume capping."""
import asyncio
import json

import collect_all as C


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
