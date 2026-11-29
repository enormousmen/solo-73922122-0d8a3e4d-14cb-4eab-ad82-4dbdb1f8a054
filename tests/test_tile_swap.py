"""End-to-end tests for the coverage-gated tile swap API."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

# Region used by most tests: the z=4 tile 4/3/5.  Its four children at z=5
# are (6,10), (7,10), (6,11), (7,11); the z=6 children of 5/7/11 are
# (14,22), (15,22), (14,23), (15,23).
REGION = {"z": 4, "x": 3, "y": 5}
QUARTERS = [
    {"z": 5, "x": 6, "y": 10},
    {"z": 5, "x": 7, "y": 10},
    {"z": 5, "x": 6, "y": 11},
    {"z": 5, "x": 7, "y": 11},
]
SE_GRANDCHILDREN = [
    {"z": 6, "x": 14, "y": 22},
    {"z": 6, "x": 15, "y": 22},
    {"z": 6, "x": 14, "y": 23},
    {"z": 6, "x": 15, "y": 23},
]


@pytest.fixture()
def client(tmp_path):
    app = create_app(tmp_path / "data")
    with TestClient(app) as c:
        yield c


def _publish(client: TestClient, tiles) -> dict:
    r = client.post("/tiles/publish", json={"tiles": tiles})
    assert r.status_code == 201, r.text
    return r.json()


def _unpublish(client: TestClient, tiles) -> dict:
    r = client.post("/tiles/unpublish", json={"tiles": tiles})
    assert r.status_code == 201, r.text
    return r.json()


def _swap(client: TestClient, min_zoom=4, publish=None, unpublish=None,
          region=None, commit=True):
    body = {"region": region or REGION, "min_zoom": min_zoom, "commit": commit}
    if publish is not None:
        body["publish"] = publish
    if unpublish is not None:
        body["unpublish"] = unpublish
    return client.post("/swaps", json=body)


def _segment_ids(client: TestClient) -> list[int]:
    r = client.get("/segments")
    assert r.status_code == 200
    return [s["id"] for s in r.json()]


def _assert_gap_under_region(gap, region=REGION):
    """The reported gap must be a z=30 cell inside the region tile."""
    assert gap["z"] == 30
    shift = 30 - region["z"]
    assert gap["x"] >> shift == region["x"]
    assert gap["y"] >> shift == region["y"]


def _assert_not_covered_by(gap, tiles):
    """The gap cell must not sit under any of these (in-use) tiles."""
    for t in tiles:
        shift = 30 - t["z"]
        assert (gap["x"] >> shift, gap["y"] >> shift) != (t["x"], t["y"])


# ---------------------------------------------------------------- success


def test_swap_commits_when_region_covered_cross_level(client):
    # One quarter already live before the swap.
    _publish(client, [{**QUARTERS[0], "summary": {"file": "old.pbf"}}])
    # The swap publishes two more quarters at z=5 and stitches the last one
    # from four z=6 tiles; it also unpublishes an unrelated tile.
    _publish(client, [{"z": 3, "x": 0, "y": 0, "summary": {"file": "gone.pbf"}}])
    r = _swap(
        client,
        publish=[{**q, "summary": {"file": f"{q['x']}-{q['y']}.pbf"}}
                 for q in QUARTERS[1:3]]
                + [{**q, "summary": {"file": "se.pbf"}} for q in SE_GRANDCHILDREN],
        unpublish=[{"z": 3, "x": 0, "y": 0}],
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["state"] == "COMMITTED"
    assert body["precheck_covered"] is True
    assert body["segment_id"] is not None

    # The whole batch was applied as one segment.
    seg_id = body["segment_id"]
    assert _segment_ids(client) == [1, 2, seg_id]
    got = client.get("/tiles/5/7/10").json()
    assert got["summary"] == {"file": "7-10.pbf"}
    assert got["segment_id"] == seg_id
    assert client.get("/tiles/6/15/23").json()["segment_id"] == seg_id
    assert client.get("/tiles/3/0/0").status_code == 404  # unpublished by swap


def test_swap_covered_by_coarser_tile_at_min_zoom(client):
    # A single z=2 tile containing the region covers it when min_zoom=2;
    # no descent towards z=30 is needed.
    _publish(client, [{"z": 2, "x": 0, "y": 1, "summary": {"file": "big.pbf"}}])
    r = _swap(client, min_zoom=2,
              publish=[{"z": 6, "x": 12, "y": 20, "summary": {"v": 1}}])
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "COMMITTED"


def test_swap_whole_world_region_no_z30_expansion(client):
    # z=0 region covered by the z=0 tile itself: the check must prune
    # immediately (expanding to z=30 cells would never finish).
    r = _swap(client, min_zoom=0, region={"z": 0, "x": 0, "y": 0},
              publish=[{"z": 0, "x": 0, "y": 0, "summary": {"v": 1}}])
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "COMMITTED"


def test_swap_z30_region(client):
    r = _swap(client, min_zoom=30, region={"z": 30, "x": 7, "y": 9},
              publish=[{"z": 30, "x": 7, "y": 9, "summary": {"v": 1}}])
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "COMMITTED"


def test_min_zoom_above_region_zoom(client):
    # min_zoom=6 with a z=4 region: only tiles at z>=6 inside the region
    # count.  The z=5 children do not count even though they exist.
    _publish(client, [{**q, "summary": {"v": 1}} for q in QUARTERS])
    r = _swap(client, min_zoom=6,
              publish=[{"z": 6, "x": 12, "y": 20, "summary": {"v": 1}}])
    assert r.status_code == 409
    _assert_gap_under_region(r.json()["uncovered"])

    # Cover every z=6 grandchild of the region (16 tiles) -> commits.
    # 4/3/5 spans x in [12,16), y in [20,24) at z=6.
    grandchildren = [
        {"z": 6, "x": 12 + dx, "y": 20 + dy, "summary": {"v": 2}}
        for dx in range(4) for dy in range(4)
    ]
    r = _swap(client, min_zoom=6, publish=grandchildren)
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "COMMITTED"


def test_deep_mixed_level_stitching(client):
    # Cover three quarters at z=5 and drill the last quarter down to z=7.
    z6 = [{"z": 6, "x": 14, "y": 22}, {"z": 6, "x": 15, "y": 22},
          {"z": 6, "x": 14, "y": 23}]
    # z=7 children of 6/15/23 (the last uncovered z=6 cell).
    z7 = [{"z": 7, "x": 30, "y": 46}, {"z": 7, "x": 31, "y": 46},
          {"z": 7, "x": 30, "y": 47}, {"z": 7, "x": 31, "y": 47}]
    batch = ([{**q, "summary": {"v": 1}} for q in QUARTERS[:3]]
             + [{**q, "summary": {"v": 1}} for q in z6]
             + [{**q, "summary": {"v": 1}} for q in z7])
    r = _swap(client, publish=batch)
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "COMMITTED"


def test_deep_gap_surfaces_at_deepest_missing_tile(client):
    z6 = [{"z": 6, "x": 14, "y": 22}, {"z": 6, "x": 15, "y": 22},
          {"z": 6, "x": 14, "y": 23}]
    z7 = [{"z": 7, "x": 30, "y": 46}, {"z": 7, "x": 31, "y": 46},
          {"z": 7, "x": 30, "y": 47}, {"z": 7, "x": 31, "y": 47}]
    batch = ([{**q, "summary": {"v": 1}} for q in QUARTERS[:3]]
             + [{**q, "summary": {"v": 1}} for q in z6]
             + [{**q, "summary": {"v": 1}} for q in z7])
    # Drop one z=7 tile from the batch -> the gap surfaces inside 6/15/23.
    r = _swap(client, publish=batch[:-1])
    assert r.status_code == 409
    gap = r.json()["uncovered"]
    _assert_gap_under_region(gap)
    _assert_not_covered_by(gap, QUARTERS[:3] + z6 + z7[:-1])
    # ... specifically under the dropped tile 7/31/47 (parent 6/15/23).
    assert (gap["x"] >> (30 - 6), gap["y"] >> (30 - 6)) == (15, 23)
    assert (gap["x"] >> (30 - 7), gap["y"] >> (30 - 7)) == (31, 47)


def test_swap_empty_batch_is_pure_coverage_check(client):
    _publish(client, [{**REGION, "summary": {"v": 1}}])
    r = _swap(client)  # no publish, no unpublish
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["state"] == "COMMITTED"
    assert body["segment_id"] is None  # nothing to append
    assert _segment_ids(client) == [1]  # no new segment


# ---------------------------------------------------------------- gaps


def test_swap_rejected_on_gap_returns_z30_cell_and_skips_batch(client):
    r = _swap(client, publish=[{**QUARTERS[0], "summary": {"v": 1}}])
    assert r.status_code == 409, r.text
    body = r.json()
    gap = body["uncovered"]
    _assert_gap_under_region(gap)
    _assert_not_covered_by(gap, QUARTERS[:1])
    assert body["swap_id"]

    # The batch did not take effect: nothing published, no segment appended.
    assert client.get("/tiles/5/6/10").status_code == 404
    assert _segment_ids(client) == []

    # The swap stays PREPARED and records the gap.
    info = client.get(f"/swaps/{body['swap_id']}").json()
    assert info["state"] == "PREPARED"
    assert info["precheck_covered"] is False
    assert info["last_uncovered"] == gap


def test_swap_gap_found_fast_for_uncovered_world(client):
    # Nothing published: the first z=30 gap is found by a short descent.
    r = _swap(client, min_zoom=0, region={"z": 0, "x": 0, "y": 0})
    assert r.status_code == 409
    assert r.json()["uncovered"] == {"z": 30, "x": 0, "y": 0}


def test_tiles_below_min_zoom_do_not_count(client):
    # The z=2 tile contains the region but min_zoom=3 makes it unusable.
    _publish(client, [{"z": 2, "x": 0, "y": 1, "summary": {"v": 1}}])
    r = _swap(client, min_zoom=3,
              publish=[{"z": 6, "x": 12, "y": 20, "summary": {"v": 1}}])
    assert r.status_code == 409
    _assert_gap_under_region(r.json()["uncovered"])


def test_unpublished_tiles_do_not_cover(client):
    _publish(client, [{**REGION, "summary": {"v": 1}}])
    _unpublish(client, [REGION])
    r = _swap(client)  # pure check: the tombstoned tile must not count
    assert r.status_code == 409
    _assert_gap_under_region(r.json()["uncovered"])


def test_coverage_is_evaluated_after_the_batch(client):
    # The region is fully covered right now, but the batch unpublishes the
    # covering tile without replacing it -> gap in the post-batch view.
    _publish(client, [{**REGION, "summary": {"v": 1}}])
    r = _swap(client, unpublish=[REGION])
    assert r.status_code == 409
    _assert_gap_under_region(r.json()["uncovered"])
    # The tile is still live: the batch was not applied.
    assert client.get(f"/tiles/4/3/5").status_code == 200

    # Same unpublish, but the batch also publishes the four z=5 children:
    # covered after the batch -> commits.
    r = _swap(client, unpublish=[REGION],
              publish=[{**q, "summary": {"v": 2}} for q in QUARTERS])
    assert r.status_code == 201, r.text
    assert r.json()["state"] == "COMMITTED"
    assert client.get("/tiles/4/3/5").json()["detail"] == "tile is unpublished"
    assert client.get("/tiles/5/7/11").status_code == 200


# ------------------------------------------------------- two-phase swaps


def test_commit_uses_live_tiles_at_commit_time(client):
    # Register a swap whose batch alone leaves the SE quarter uncovered.
    r = _swap(client, commit=False,
              publish=[{**q, "summary": {"v": 1}} for q in QUARTERS[:3]])
    assert r.status_code == 201, r.text
    swap = r.json()
    assert swap["state"] == "PREPARED"
    assert swap["precheck_covered"] is False
    _assert_gap_under_region(swap["precheck_uncovered"])
    _assert_not_covered_by(swap["precheck_uncovered"], QUARTERS[:3])

    # While the swap is being checked, normal publish/unpublish still work.
    _publish(client, [{**QUARTERS[3], "summary": {"file": "se.pbf"}}])
    _publish(client, [{"z": 2, "x": 0, "y": 0, "summary": {"v": 1}}])
    _unpublish(client, [{"z": 2, "x": 0, "y": 0}])

    # Commit: judged on the live tiles at commit time + the batch -> covered.
    r = client.post(f"/swaps/{swap['id']}/commit")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "COMMITTED"
    assert body["segment_id"] is not None
    assert client.get("/tiles/5/6/10").json()["summary"] == {"v": 1}
    assert client.get("/tiles/5/7/11").json()["summary"] == {"file": "se.pbf"}


def test_failed_commit_is_retryable_after_filling_gap(client):
    r = _swap(client, publish=[{**q, "summary": {"v": 1}} for q in QUARTERS[:3]])
    assert r.status_code == 409
    swap_id = r.json()["swap_id"]

    # Fill the gap with a normal publish, then retry the commit.
    _publish(client, [{**QUARTERS[3], "summary": {"file": "se.pbf"}}])
    r = client.post(f"/swaps/{swap_id}/commit")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "COMMITTED"
    assert client.get("/tiles/5/6/10").status_code == 200

    # Committing again is idempotent: no new segment.
    segs = _segment_ids(client)
    r = client.post(f"/swaps/{swap_id}/commit")
    assert r.status_code == 200
    assert r.json()["state"] == "COMMITTED"
    assert _segment_ids(client) == segs


def test_merge_does_not_change_coverage_conclusion(client):
    # Covered direction: precheck covered, merge in between, commit covered.
    _publish(client, [{**q, "summary": {"v": 1}} for q in QUARTERS[:2]])  # seg 1
    _publish(client, [{**q, "summary": {"v": 1}} for q in QUARTERS[2:]])  # seg 2
    r = _swap(client, commit=False,
              publish=[{"z": 6, "x": 0, "y": 0, "summary": {"v": 1}}])
    swap = r.json()
    assert swap["precheck_covered"] is True
    m = client.post("/merges", json={"first_segment_id": 1, "last_segment_id": 2})
    assert m.json()["state"] == "COMMITTED"
    r = client.post(f"/swaps/{swap['id']}/commit")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "COMMITTED"


def test_merge_preserves_gap_conclusion(client):
    # Gap direction: same uncovered z=30 cell before and after a merge.
    _publish(client, [{**QUARTERS[0], "summary": {"v": 1}}])  # seg 1
    _publish(client, [{**QUARTERS[1], "summary": {"v": 1}}])  # seg 2
    r = _swap(client, commit=False,
              publish=[{"z": 6, "x": 0, "y": 0, "summary": {"v": 1}}])
    swap = r.json()
    assert swap["precheck_covered"] is False
    gap_before = swap["precheck_uncovered"]
    m = client.post("/merges", json={"first_segment_id": 1, "last_segment_id": 2})
    assert m.json()["state"] == "COMMITTED"
    r = client.post(f"/swaps/{swap['id']}/commit")
    assert r.status_code == 409
    assert r.json()["uncovered"] == gap_before
    # Still not applied.
    assert client.get("/tiles/6/0/0").status_code == 404


# ---------------------------------------------------------------- misc


def test_swap_validation(client):
    # region coordinate out of range for its zoom
    r = client.post("/swaps", json={"region": {"z": 1, "x": 5, "y": 0},
                                    "min_zoom": 1})
    assert r.status_code == 422
    # min_zoom out of range
    r = client.post("/swaps", json={"region": REGION, "min_zoom": 31})
    assert r.status_code == 422
    r = client.post("/swaps", json={"region": REGION, "min_zoom": -1})
    assert r.status_code == 422
    # publish tile coordinate out of range
    r = _swap(client, publish=[{"z": 2, "x": 4, "y": 0}])
    assert r.status_code == 422
    # same coordinate in publish and unpublish
    r = _swap(client, publish=[{"z": 5, "x": 6, "y": 10}],
              unpublish=[{"z": 5, "x": 6, "y": 10}])
    assert r.status_code == 422
    # unknown swap id
    assert client.post("/swaps/nope/commit").status_code == 404
    assert client.get("/swaps/nope").status_code == 404


def test_list_swaps(client):
    _swap(client, commit=False, publish=[{"z": 5, "x": 6, "y": 10}])
    _swap(client, commit=False, publish=[{"z": 5, "x": 7, "y": 10}])
    r = client.get("/swaps")
    assert r.status_code == 200
    swaps = r.json()
    assert len(swaps) == 2
    assert {s["state"] for s in swaps} == {"PREPARED"}
    assert swaps[0]["created_at"] <= swaps[1]["created_at"]


def test_normal_publish_unpublish_unaffected_by_prepared_swap(client):
    r = _swap(client, commit=False,
              publish=[{**q, "summary": {"v": 1}} for q in QUARTERS])
    swap_id = r.json()["id"]
    # Ordinary traffic proceeds while the swap is PREPARED.
    _publish(client, [{"z": 3, "x": 1, "y": 1, "summary": {"v": 9}}])
    _unpublish(client, [{"z": 3, "x": 1, "y": 1}])
    assert client.get("/tiles/3/1/1").json()["detail"] == "tile is unpublished"
    # The prepared swap batch is still not visible.
    assert client.get("/tiles/5/6/10").status_code == 404
    # Commit applies exactly the swap batch.
    r = client.post(f"/swaps/{swap_id}/commit")
    assert r.status_code == 200
    assert client.get("/tiles/5/6/10").status_code == 200
