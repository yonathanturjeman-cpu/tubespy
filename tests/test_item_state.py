"""Per-video library state: Used / Not relevant, and the seeded Used item."""
import pytest

from add_brand import Invalid, Store

VID = "GmrgKvRelpk"


def test_set_get_and_clear_item_state(tmp_path):
    store = Store(tmp_path / "q.sqlite")
    assert store.item_states() == {}
    store.set_item_state(VID, "used")
    assert store.item_states() == {VID: "used"}
    store.set_item_state(VID, "not_relevant")
    assert store.item_states() == {VID: "not_relevant"}
    store.set_item_state(VID, "new")  # clears
    assert store.item_states() == {}


def test_item_state_validates_inputs(tmp_path):
    store = Store(tmp_path / "q.sqlite")
    with pytest.raises(Invalid):
        store.set_item_state("short", "used")
    with pytest.raises(Invalid):
        store.set_item_state(VID, "bogus")


def test_seed_used_is_idempotent_and_non_destructive(tmp_path):
    store = Store(tmp_path / "q.sqlite")
    store.seed_used([VID])
    assert store.item_states() == {VID: "used"}
    # a later manual change is not overwritten by re-seeding
    store.set_item_state(VID, "not_relevant")
    store.seed_used([VID])
    assert store.item_states() == {VID: "not_relevant"}


def test_seed_completed_registers_complete_and_is_idempotent(tmp_path):
    store = Store(tmp_path / "q.sqlite")
    recs = [{"advertiser_id": "AR12345678901", "name": "Brand One", "completed_at": 1700000000.0}]
    assert store.seed_completed(recs) == 1
    row = next(r for r in store.list() if r["advertiser_id"] == "AR12345678901")
    assert row["state"] == "complete" and row["completed_at"] == 1700000000.0
    assert store.seed_completed(recs) == 0                      # idempotent: no re-insert
    assert store.seed_completed([{"advertiser_id": "notanid", "name": "X"}]) == 0  # bad id skipped, not fatal
    # a different advertiser with a name that already exists is not duplicated
    assert store.seed_completed([{"advertiser_id": "AR99999999999", "name": "brand one"}]) == 0


def test_suggested_history_is_durable_and_add_only(tmp_path):
    db = tmp_path / "q.sqlite"
    store = Store(db)
    assert store.suggested_history() == set()
    store.add_suggested(["aaa", "bbb"])
    store.add_suggested(["bbb", "ccc"])          # repeat 'bbb' is ignored, not an error
    assert store.suggested_history() == {"aaa", "bbb", "ccc"}
    # survives a restart (same sqlite file) -> history is not lost on redeploy
    assert Store(db).suggested_history() == {"aaa", "bbb", "ccc"}


def test_discovery_queue_defers_overflow_and_retries_failed_checks(tmp_path):
    store = Store(tmp_path / "q.sqlite")
    # over-limit candidates are kept WITHOUT counting as an attempt
    store.queue_discovery([{"advertiser_id": "AR1", "source_domain": "a.com", "priority": True},
                           {"advertiser_id": "AR2", "source_domain": "b.com"}], attempted=False)
    pend = {p["advertiser_id"]: p for p in store.pending_discovery()}
    assert set(pend) == {"AR1", "AR2"} and pend["AR1"]["attempts"] == 0
    assert pend["AR1"]["priority"] == 1                       # priority first in the ordering
    assert [p["advertiser_id"] for p in store.pending_discovery()][0] == "AR1"
    # a failed check bumps the attempt count
    store.queue_discovery([{"advertiser_id": "AR2", "source_domain": "b.com", "reason": "check-failed"}],
                          attempted=True)
    assert {p["advertiser_id"]: p["attempts"] for p in store.pending_discovery()}["AR2"] == 1
    # resolved candidates leave the queue
    store.dequeue_discovery(["AR1"])
    assert {p["advertiser_id"] for p in store.pending_discovery()} == {"AR2"}


def test_discovery_queue_gives_up_after_max_attempts(tmp_path):
    store = Store(tmp_path / "q.sqlite")
    for _ in range(5):
        store.queue_discovery([{"advertiser_id": "ARz", "source_domain": "z.com", "reason": "check-failed"}],
                              attempted=True)
    assert {p["advertiser_id"]: p["attempts"] for p in store.pending_discovery()}["ARz"] == 5
    assert store.pending_discovery(max_attempts=5) == []     # over the give-up threshold -> not returned
    assert store.prune_exhausted_discovery(5) == ["ARz"]     # and pruned from the table
    assert store.pending_discovery() == []
