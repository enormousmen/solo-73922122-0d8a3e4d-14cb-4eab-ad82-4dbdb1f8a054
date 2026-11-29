"""Append-only on-disk segment index for edge map tile summaries.

Layout under the data directory::

    manifest.json                 # authoritative, atomically replaced
    segments/seg-000001.jsonl     # one file per appended batch
    segments/seg-000002.jsonl
    ...

Every publish / unpublish batch appends exactly one new segment file and then
atomically rewrites the manifest (tmp file + os.replace + fsync).  Queries
resolve a coordinate by scanning live segments from newest to oldest, so the
last operation wins.

Merges are two-phase:

* ``prepare_merge`` compacts a contiguous range of live segments into a new
  merged file written next to the live ones.  Queries keep using the original
  segments; if the write fails the merge is marked FAILED and nothing changes.
* ``commit_merge`` re-validates that the live layout still matches what was
  prepared, atomically swaps the manifest, and reclaims the replaced files.

Segments appended while a merge is paused land behind the merged segment in
the manifest and therefore keep priority after the swap.

Tombstone rule: inside the merged range, if the last record for a coordinate
is an unpublish, the tombstone is kept only when an earlier (older, unmerged)
live segment still contains that coordinate -- otherwise it would shadow
nothing and is dropped.

Swaps (coverage-gated batch commits) are two-phase:

* ``create_swap`` registers a batch (region tile + minimum usable zoom +
  tiles to publish + coordinates to unpublish) and runs an advisory
  precheck.  Nothing is applied; normal publish/unpublish/merges continue.
* ``commit_swap`` re-evaluates coverage against the live tiles *at commit
  time* plus the batch.  Only when the region is fully covered by in-use
  tiles at zoom >= min_zoom (stitched across zoom levels) is the whole
  batch appended as one segment; otherwise a CoverageGapError carries one
  uncovered z=30 coordinate and nothing is applied.

The coverage check descends the region quadtree and prunes any node already
contained in an in-use tile, so the region is never expanded into z=30
cells.  Merges only rewrite segment layout and preserve the resolved view,
so they never change a swap's coverage conclusion.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Iterable

log = logging.getLogger("tile-index")

OP_PUT = "put"
OP_DEL = "del"

KIND_BATCH = "batch"
KIND_MERGED = "merged"

MERGE_PREPARED = "PREPARED"
MERGE_COMMITTED = "COMMITTED"
MERGE_FAILED = "FAILED"

SWAP_PREPARED = "PREPARED"
SWAP_COMMITTED = "COMMITTED"

MAX_ZOOM = 30

Coord = tuple[int, int, int]


class StoreError(Exception):
    """Base class for store errors."""


class NotFoundError(StoreError):
    """Requested segment or merge does not exist."""


class ConflictError(StoreError):
    """Optimistic-concurrency conflict (e.g. segment layout changed)."""


class ValidationError(StoreError):
    """Invalid request parameters."""


class CoverageGapError(StoreError):
    """A swap commit found an uncovered z=30 cell; the batch was not applied."""

    def __init__(self, swap_id: str, coord: Coord):
        self.swap_id = swap_id
        self.coord = coord
        z, x, y = coord
        super().__init__(
            f"swap {swap_id!r} rejected: region not fully covered at the "
            f"required zoom; z=30 cell {z}/{x}/{y} is uncovered"
        )


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class Segment:
    id: int
    file: str  # file name relative to the segments directory
    kind: str  # KIND_BATCH | KIND_MERGED
    created_at: str
    records: dict[Coord, dict[str, Any]]
    merged_from: list[int] | None = None

    @property
    def puts(self) -> int:
        return sum(1 for r in self.records.values() if r["op"] == OP_PUT)

    @property
    def dels(self) -> int:
        return sum(1 for r in self.records.values() if r["op"] == OP_DEL)


@dataclass
class Merge:
    id: str
    first_segment_id: int
    last_segment_id: int
    replaced_segment_ids: list[int]
    state: str
    created_at: str
    merged_segment_id: int | None = None
    merged_file: str | None = None
    records: int = 0
    tombstones_kept: int = 0
    tombstones_dropped: int = 0
    error: str | None = None
    committed_at: str | None = None


@dataclass
class Swap:
    id: str
    region: Coord  # tile whose subtree must stay covered
    min_zoom: int  # only in-use tiles at zoom >= min_zoom count as coverage
    publish: list[dict[str, Any]]  # tile dicts (z/x/y/summary) to publish
    unpublish: list[Coord]  # coordinates to unpublish
    state: str  # SWAP_PREPARED | SWAP_COMMITTED
    created_at: str
    precheck_covered: bool  # advisory check at registration time
    precheck_gap: Coord | None  # first uncovered z=30 cell at registration
    segment_id: int | None = None  # batch segment appended on commit
    last_gap: Coord | None = None  # gap from the most recent evaluation
    committed_at: str | None = None


def find_coverage_gap(
    region: Coord,
    min_zoom: int,
    by_zoom: dict[int, set[tuple[int, int]]],
) -> Coord | None:
    """First uncovered z=30 cell under ``region``, or None if fully covered.

    ``by_zoom`` maps zoom level -> {(x, y)} of in-use tiles; only levels
    >= min_zoom are consulted.  The region quadtree is descended depth-first
    and any node already contained in an in-use tile is pruned, so covered
    parts of the region are never expanded towards z=30.  A gap is reported
    as soon as the descent reaches an uncovered z=30 cell.
    """

    zooms = sorted(by_zoom)  # ascending; all >= min_zoom by construction

    def covered(z: int, x: int, y: int) -> bool:
        # An in-use tile contains (z, x, y) iff it sits on its ancestor path.
        for zz in zooms:
            if zz > z:
                break
            shift = z - zz
            if (x >> shift, y >> shift) in by_zoom[zz]:
                return True
        return False

    def visit(z: int, x: int, y: int) -> Coord | None:
        if covered(z, x, y):
            return None
        if z == MAX_ZOOM:
            return (z, x, y)
        z2, x2, y2 = z + 1, x * 2, y * 2
        return (
            visit(z2, x2, y2)
            or visit(z2, x2 + 1, y2)
            or visit(z2, x2, y2 + 1)
            or visit(z2, x2 + 1, y2 + 1)
        )

    rz, rx, ry = region
    return visit(rz, rx, ry)


class TileStore:
    """Single-writer store.  All public methods are guarded by one lock."""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.segments_dir = self.data_dir / "segments"
        self.manifest_path = self.data_dir / "manifest.json"
        self._lock = RLock()
        self._segments: list[Segment] = []  # priority order: oldest .. newest
        self._merges: dict[str, Merge] = {}
        self._swaps: dict[str, Swap] = {}
        self._next_segment_id = 1
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        self._load()

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------

    def lookup(self, z: int, x: int, y: int) -> dict[str, Any]:
        """Resolve one coordinate; the last operation across segments wins."""
        key = (z, x, y)
        with self._lock:
            for seg in reversed(self._segments):
                rec = seg.records.get(key)
                if rec is not None:
                    state = "unpublished" if rec["op"] == OP_DEL else "found"
                    return {"state": state, "record": rec, "segment_id": seg.id}
        return {"state": "missing", "record": None, "segment_id": None}

    def list_segments(self) -> list[Segment]:
        with self._lock:
            return list(self._segments)

    def list_merges(self) -> list[Merge]:
        with self._lock:
            return sorted(self._merges.values(), key=lambda m: m.created_at)

    def get_merge(self, merge_id: str) -> Merge:
        with self._lock:
            merge = self._merges.get(merge_id)
            if merge is None:
                raise NotFoundError(f"merge {merge_id!r} not found")
            return merge

    def list_swaps(self) -> list[Swap]:
        with self._lock:
            return sorted(self._swaps.values(), key=lambda s: s.created_at)

    def get_swap(self, swap_id: str) -> Swap:
        with self._lock:
            swap = self._swaps.get(swap_id)
            if swap is None:
                raise NotFoundError(f"swap {swap_id!r} not found")
            return swap

    # ------------------------------------------------------------------
    # batch appends
    # ------------------------------------------------------------------

    def publish(self, tiles: Iterable[dict[str, Any]]) -> Segment:
        ts = _utcnow()
        records: dict[Coord, dict[str, Any]] = {}
        for t in tiles:
            rec = {
                "z": t["z"],
                "x": t["x"],
                "y": t["y"],
                "op": OP_PUT,
                "summary": t.get("summary", {}),
                "ts": ts,
            }
            records[(rec["z"], rec["x"], rec["y"])] = rec
        return self._append_segment(records, KIND_BATCH, None, ts)

    def unpublish(self, coords: Iterable[dict[str, Any]]) -> Segment:
        ts = _utcnow()
        records: dict[Coord, dict[str, Any]] = {}
        for c in coords:
            rec = {"z": c["z"], "x": c["x"], "y": c["y"], "op": OP_DEL, "ts": ts}
            records[(rec["z"], rec["x"], rec["y"])] = rec
        return self._append_segment(records, KIND_BATCH, None, ts)

    def _append_segment(
        self,
        records: dict[Coord, dict[str, Any]],
        kind: str,
        merged_from: list[int] | None,
        created_at: str,
    ) -> Segment:
        with self._lock:
            sid = self._next_segment_id
            fname = self._write_segment_file(
                segment_id=sid,
                kind=kind,
                records=records,
                merged_from=merged_from,
                created_at=created_at,
            )
            seg = Segment(
                id=sid,
                file=fname,
                kind=kind,
                created_at=created_at,
                records=records,
                merged_from=merged_from,
            )
            self._segments.append(seg)
            self._next_segment_id = sid + 1
            try:
                self._write_manifest()
            except OSError:
                # Roll back so memory, manifest and disk stay consistent.
                self._segments.pop()
                self._next_segment_id = sid
                self._unlink_quietly(self.segments_dir / fname)
                raise
            return seg

    # ------------------------------------------------------------------
    # merges
    # ------------------------------------------------------------------

    def prepare_merge(self, first_segment_id: int, last_segment_id: int) -> Merge:
        """Write the merged file but do not swap it in yet.

        The merge stays PREPARED (paused) until ``commit_merge``.  If writing
        the merged file fails, the merge is FAILED and queries keep using the
        original segments.
        """
        with self._lock:
            first_idx, last_idx = self._find_range(first_segment_id, last_segment_id)
            selected = self._segments[first_idx : last_idx + 1]
            if len(selected) < 2:
                raise ValidationError("need at least two adjacent segments to merge")

            # Last record per coordinate wins inside the merged range.
            merged: dict[Coord, dict[str, Any]] = {}
            for seg in selected:
                merged.update(seg.records)

            # Keep a tombstone only if an earlier live segment still has the tile.
            earlier = self._segments[:first_idx]
            final: dict[Coord, dict[str, Any]] = {}
            kept = dropped = 0
            for coord, rec in merged.items():
                if rec["op"] == OP_DEL:
                    if any(coord in s.records for s in earlier):
                        kept += 1
                    else:
                        dropped += 1
                        continue
                final[coord] = rec

            merge = Merge(
                id=uuid.uuid4().hex[:12],
                first_segment_id=first_segment_id,
                last_segment_id=last_segment_id,
                replaced_segment_ids=[s.id for s in selected],
                state=MERGE_PREPARED,
                created_at=_utcnow(),
                records=len(final),
                tombstones_kept=kept,
                tombstones_dropped=dropped,
            )
            self._merges[merge.id] = merge

            sid = self._next_segment_id
            try:
                fname = self._write_segment_file(
                    segment_id=sid,
                    kind=KIND_MERGED,
                    records=final,
                    merged_from=merge.replaced_segment_ids,
                    created_at=merge.created_at,
                )
            except OSError as exc:
                merge.state = MERGE_FAILED
                merge.error = f"merged file write failed: {exc}"
                log.warning("merge %s: %s", merge.id, merge.error)
                return merge

            merge.merged_segment_id = sid
            merge.merged_file = fname
            self._next_segment_id = sid + 1
            log.info(
                "merge %s prepared: segments %s -> %s "
                "(%d records, %d tombstones kept, %d dropped)",
                merge.id,
                merge.replaced_segment_ids,
                fname,
                len(final),
                kept,
                dropped,
            )
            return merge

    def commit_merge(self, merge_id: str) -> Merge:
        """Swap a PREPARED merge into the live set and reclaim old files."""
        with self._lock:
            merge = self.get_merge(merge_id)
            if merge.state == MERGE_COMMITTED:
                return merge  # idempotent
            if merge.state != MERGE_PREPARED:
                raise ConflictError(
                    f"merge {merge_id} is {merge.state}, cannot commit"
                )

            # Re-validate the live layout: batches appended while paused sit
            # after the prepared range, so the range itself must be unchanged.
            pos = {s.id: i for i, s in enumerate(self._segments)}
            first_idx = pos.get(merge.first_segment_id)
            expected = merge.replaced_segment_ids
            actual = (
                [s.id for s in self._segments[first_idx : first_idx + len(expected)]]
                if first_idx is not None
                else None
            )
            if actual != expected:
                merge.state = MERGE_FAILED
                merge.error = "segment layout changed since prepare; aborting commit"
                raise ConflictError(merge.error)

            # Read the merged records back from disk so the live set reflects
            # exactly what is persisted.
            header, records = self._read_segment_file(merge.merged_file)
            merged_seg = Segment(
                id=merge.merged_segment_id,
                file=merge.merged_file,
                kind=KIND_MERGED,
                created_at=header.get("created_at", merge.created_at),
                records=records,
                merged_from=list(expected),
            )

            replaced = self._segments[first_idx : first_idx + len(expected)]
            old_segments = self._segments
            self._segments = (
                self._segments[:first_idx]
                + [merged_seg]
                + self._segments[first_idx + len(expected) :]
            )
            try:
                self._write_manifest()
            except OSError as exc:
                self._segments = old_segments
                merge.state = MERGE_FAILED
                merge.error = f"manifest swap failed: {exc}"
                log.warning("merge %s: %s", merge.id, merge.error)
                return merge

            # Swap done -> reclaim the replaced segment files (best effort).
            for seg in replaced:
                self._unlink_quietly(self.segments_dir / seg.file)
            merge.state = MERGE_COMMITTED
            merge.committed_at = _utcnow()
            log.info(
                "merge %s committed: reclaimed %d segment file(s)",
                merge.id,
                len(replaced),
            )
            return merge

    def merge(
        self, first_segment_id: int, last_segment_id: int, pause_before_swap: bool
    ) -> Merge:
        merge = self.prepare_merge(first_segment_id, last_segment_id)
        if not pause_before_swap and merge.state == MERGE_PREPARED:
            merge = self.commit_merge(merge.id)
        return merge

    def _find_range(self, first_id: int, last_id: int) -> tuple[int, int]:
        pos = {s.id: i for i, s in enumerate(self._segments)}
        if first_id not in pos:
            raise NotFoundError(f"segment {first_id} not found")
        if last_id not in pos:
            raise NotFoundError(f"segment {last_id} not found")
        i, j = pos[first_id], pos[last_id]
        if i > j:
            raise ValidationError(
                "first_segment_id must refer to an older segment than last_segment_id"
            )
        return i, j

    # ------------------------------------------------------------------
    # swaps (coverage-gated batch commits)
    # ------------------------------------------------------------------

    def create_swap(
        self,
        region: Coord,
        min_zoom: int,
        publish: Iterable[dict[str, Any]],
        unpublish: Iterable[Coord],
    ) -> Swap:
        """Register a swap batch and run an advisory coverage precheck.

        Nothing is applied yet; the batch takes effect only in
        ``commit_swap``.  Normal publish/unpublish/merges keep working while
        the swap sits PREPARED.
        """
        publish = [dict(t) for t in publish]
        unpublish = [tuple(c) for c in unpublish]
        self._validate_swap(region, min_zoom, publish, unpublish)
        with self._lock:
            swap = Swap(
                id=uuid.uuid4().hex[:12],
                region=region,
                min_zoom=min_zoom,
                publish=publish,
                unpublish=unpublish,
                state=SWAP_PREPARED,
                created_at=_utcnow(),
                precheck_covered=False,
                precheck_gap=None,
            )
            gap = self._coverage_gap_after_batch(swap)
            swap.precheck_gap = gap
            swap.precheck_covered = gap is None
            swap.last_gap = gap
            self._swaps[swap.id] = swap
            log.info(
                "swap %s prepared: region=%d/%d/%d min_zoom=%d "
                "(%d publishes, %d unpublishes), precheck %s",
                swap.id,
                *region,
                min_zoom,
                len(swap.publish),
                len(swap.unpublish),
                "covered" if swap.precheck_covered else f"gap at {gap}",
            )
            return swap

    def commit_swap(self, swap_id: str) -> Swap:
        """Commit a PREPARED swap iff the region stays fully covered.

        Coverage is evaluated against the live tiles *at commit time* plus
        this swap's batch.  On full coverage the whole batch is appended as
        one segment (atomic with the check); on a gap nothing is applied and
        a CoverageGapError reports one uncovered z=30 coordinate.  The swap
        stays PREPARED so it can be retried after the gap is filled.
        """
        with self._lock:
            swap = self.get_swap(swap_id)
            if swap.state == SWAP_COMMITTED:
                return swap  # idempotent
            gap = self._coverage_gap_after_batch(swap)
            if gap is not None:
                swap.last_gap = gap
                log.warning(
                    "swap %s rejected: uncovered z=30 cell %d/%d/%d",
                    swap.id,
                    *gap,
                )
                raise CoverageGapError(swap.id, gap)
            records = self._swap_records(swap)
            if records:
                seg = self._append_segment(records, KIND_BATCH, None, _utcnow())
                swap.segment_id = seg.id
            swap.state = SWAP_COMMITTED
            swap.committed_at = _utcnow()
            swap.last_gap = None
            log.info(
                "swap %s committed as segment %s (%d records)",
                swap.id,
                swap.segment_id,
                len(records),
            )
            return swap

    def swap(
        self,
        region: Coord,
        min_zoom: int,
        publish: Iterable[dict[str, Any]],
        unpublish: Iterable[Coord],
    ) -> Swap:
        """One-shot swap: register and immediately commit."""
        prepared = self.create_swap(region, min_zoom, publish, unpublish)
        return self.commit_swap(prepared.id)

    @staticmethod
    def _validate_swap(
        region: Coord,
        min_zoom: int,
        publish: Iterable[dict[str, Any]],
        unpublish: Iterable[Coord],
    ) -> None:
        rz, rx, ry = region
        if not (0 <= rz <= MAX_ZOOM and 0 <= rx < (1 << rz) and 0 <= ry < (1 << rz)):
            raise ValidationError(f"invalid region tile: {region}")
        if not 0 <= min_zoom <= MAX_ZOOM:
            raise ValidationError(f"min_zoom must be within [0, {MAX_ZOOM}]")
        puts = {(t["z"], t["x"], t["y"]) for t in publish}
        dels = set(unpublish)
        both = puts & dels
        if both:
            raise ValidationError(
                f"coordinates in both publish and unpublish: {sorted(both)}"
            )

    @staticmethod
    def _swap_records(swap: Swap) -> dict[Coord, dict[str, Any]]:
        ts = _utcnow()
        records: dict[Coord, dict[str, Any]] = {}
        for z, x, y in swap.unpublish:
            records[(z, x, y)] = {"z": z, "x": x, "y": y, "op": OP_DEL, "ts": ts}
        for t in swap.publish:
            rec = {
                "z": t["z"],
                "x": t["x"],
                "y": t["y"],
                "op": OP_PUT,
                "summary": t.get("summary", {}),
                "ts": ts,
            }
            records[(rec["z"], rec["x"], rec["y"])] = rec
        return records

    def _coverage_gap_after_batch(self, swap: Swap) -> Coord | None:
        """First uncovered z=30 cell in the region, or None if fully covered.

        The view under evaluation is the resolved live index with this
        swap's whole batch applied on top.
        """
        view: dict[Coord, str] = {}
        for seg in self._segments:
            for coord, rec in seg.records.items():
                view[coord] = rec["op"]
        for coord in swap.unpublish:
            view[coord] = OP_DEL
        for t in swap.publish:
            view[(t["z"], t["x"], t["y"])] = OP_PUT
        by_zoom: dict[int, set[tuple[int, int]]] = {}
        for (z, x, y), op in view.items():
            if op == OP_PUT and z >= swap.min_zoom:
                by_zoom.setdefault(z, set()).add((x, y))
        return find_coverage_gap(swap.region, swap.min_zoom, by_zoom)

    # ------------------------------------------------------------------
    # persistence
    # ------------------------------------------------------------------

    def _load(self) -> None:
        with self._lock:
            if self.manifest_path.exists():
                payload = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                self._next_segment_id = payload["next_segment_id"]
                for meta in payload["segments"]:
                    _, records = self._read_segment_file(meta["file"])
                    self._segments.append(
                        Segment(
                            id=meta["id"],
                            file=meta["file"],
                            kind=meta["kind"],
                            created_at=meta["created_at"],
                            records=records,
                            merged_from=meta.get("merged_from"),
                        )
                    )
            else:
                self._adopt_segment_files()
            self._gc_unreferenced_files()

    def _adopt_segment_files(self) -> None:
        """No manifest (fresh dir or lost manifest): rebuild from seg files."""
        found = []
        for path in sorted(self.segments_dir.glob("seg-*.jsonl")):
            header, records = self._read_segment_file(path.name)
            found.append(
                Segment(
                    id=int(header["segment_id"]),
                    file=path.name,
                    kind=header.get("kind", KIND_BATCH),
                    created_at=header.get("created_at", _utcnow()),
                    records=records,
                    merged_from=header.get("merged_from"),
                )
            )
        if found:
            found.sort(key=lambda s: s.id)
            self._segments = found
            self._next_segment_id = max(s.id for s in found) + 1
            self._write_manifest()
            log.warning("manifest missing; adopted %d segment file(s)", len(found))

    def _gc_unreferenced_files(self) -> None:
        referenced = {s.file for s in self._segments}
        for path in self.segments_dir.iterdir():
            if path.name not in referenced and (
                path.suffix in {".jsonl", ".tmp"} or path.name.startswith(".")
            ):
                log.info("removing unreferenced file %s", path.name)
                self._unlink_quietly(path)

    def _write_segment_file(
        self,
        *,
        segment_id: int,
        kind: str,
        records: dict[Coord, dict[str, Any]],
        merged_from: list[int] | None,
        created_at: str,
    ) -> str:
        name = f"seg-{segment_id:06d}.jsonl"
        tmp = self.segments_dir / f".{name}.{uuid.uuid4().hex[:8]}.tmp"
        header = {
            "type": "header",
            "segment_id": segment_id,
            "kind": kind,
            "created_at": created_at,
            "merged_from": merged_from,
        }
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(header, separators=(",", ":")) + "\n")
                for coord in sorted(records):
                    fh.write(
                        json.dumps(records[coord], separators=(",", ":")) + "\n"
                    )
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.segments_dir / name)
            self._fsync_dir(self.segments_dir)
        except BaseException:
            self._unlink_quietly(tmp)
            raise
        return name

    def _read_segment_file(
        self, name: str
    ) -> tuple[dict[str, Any], dict[Coord, dict[str, Any]]]:
        header: dict[str, Any] = {}
        records: dict[Coord, dict[str, Any]] = {}
        with open(self.segments_dir / name, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("type") == "header":
                    header = obj
                else:
                    records[(obj["z"], obj["x"], obj["y"])] = obj
        return header, records

    def _write_manifest(self) -> None:
        payload = {
            "version": 1,
            "next_segment_id": self._next_segment_id,
            "segments": [
                {
                    "id": s.id,
                    "file": s.file,
                    "kind": s.kind,
                    "created_at": s.created_at,
                    "merged_from": s.merged_from,
                    "records": len(s.records),
                    "puts": s.puts,
                    "dels": s.dels,
                }
                for s in self._segments
            ],
        }
        tmp = self.data_dir / ".manifest.json.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.manifest_path)
        self._fsync_dir(self.data_dir)

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("could not remove %s: %s", path, exc)
