"""Per-run ad-page budget (item 2) and the refresh re-list merge (item 3 core)."""
import collect_all as C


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
