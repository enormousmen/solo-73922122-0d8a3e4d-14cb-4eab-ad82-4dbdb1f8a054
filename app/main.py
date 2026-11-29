"""FastAPI surface for the edge tile index."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse

from .models import (
    BatchResponse,
    MergeInfo,
    MergeRequest,
    PublishRequest,
    SegmentInfo,
    SwapInfo,
    SwapRequest,
    TileCoord,
    TileResponse,
    UnpublishRequest,
)
from .store import (
    ConflictError,
    CoverageGapError,
    Merge,
    NotFoundError,
    Segment,
    Swap,
    TileStore,
    ValidationError,
)

MAX_ZOOM = 30


def _segment_info(s: Segment) -> SegmentInfo:
    return SegmentInfo(
        id=s.id,
        file=s.file,
        kind=s.kind,
        records=len(s.records),
        puts=s.puts,
        dels=s.dels,
        merged_from=s.merged_from,
        created_at=s.created_at,
    )


def _merge_info(m: Merge) -> MergeInfo:
    return MergeInfo(
        id=m.id,
        state=m.state,
        first_segment_id=m.first_segment_id,
        last_segment_id=m.last_segment_id,
        replaced_segment_ids=m.replaced_segment_ids,
        merged_segment_id=m.merged_segment_id,
        merged_file=m.merged_file,
        records=m.records,
        tombstones_kept=m.tombstones_kept,
        tombstones_dropped=m.tombstones_dropped,
        error=m.error,
        created_at=m.created_at,
        committed_at=m.committed_at,
    )


def _coord_model(c: tuple[int, int, int]) -> TileCoord:
    return TileCoord(z=c[0], x=c[1], y=c[2])


def _swap_info(s: Swap) -> SwapInfo:
    return SwapInfo(
        id=s.id,
        state=s.state,
        region=_coord_model(s.region),
        min_zoom=s.min_zoom,
        publishes=len(s.publish),
        unpublishes=len(s.unpublish),
        precheck_covered=s.precheck_covered,
        precheck_uncovered=(
            _coord_model(s.precheck_gap) if s.precheck_gap is not None else None
        ),
        last_uncovered=(
            _coord_model(s.last_gap) if s.last_gap is not None else None
        ),
        segment_id=s.segment_id,
        created_at=s.created_at,
        committed_at=s.committed_at,
    )


def create_app(data_dir: str | Path) -> FastAPI:
    store = TileStore(data_dir)
    app = FastAPI(
        title="Edge Tile Index",
        version="1.0.0",
        description=(
            "Append-only on-disk index of map tile summaries, keyed by z/x/y. "
            "Each publish/unpublish batch appends a segment; adjacent segments "
            "can be merged two-phase (prepare, optionally paused, then commit). "
            "Swaps commit a batch only when a key region stays fully covered "
            "by in-use tiles at a minimum zoom."
        ),
    )
    app.state.store = store

    @app.exception_handler(NotFoundError)
    async def _not_found(_: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def _conflict(_: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ValidationError)
    async def _invalid(_: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(CoverageGapError)
    async def _coverage_gap(_: Request, exc: CoverageGapError) -> JSONResponse:
        z, x, y = exc.coord
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "swap_id": exc.swap_id,
                "uncovered": {"z": z, "x": x, "y": y},
            },
        )

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "live_segments": len(store.list_segments())}

    @app.post("/tiles/publish", status_code=201, response_model=BatchResponse)
    def publish(req: PublishRequest) -> BatchResponse:
        seg = store.publish(t.model_dump() for t in req.tiles)
        return BatchResponse(
            segment_id=seg.id, segment_file=seg.file, puts=seg.puts, dels=seg.dels
        )

    @app.post("/tiles/unpublish", status_code=201, response_model=BatchResponse)
    def unpublish(req: UnpublishRequest) -> BatchResponse:
        seg = store.unpublish(t.model_dump() for t in req.tiles)
        return BatchResponse(
            segment_id=seg.id, segment_file=seg.file, puts=seg.puts, dels=seg.dels
        )

    @app.get("/tiles/{z}/{x}/{y}", response_model=TileResponse)
    def get_tile(
        z: int = PathParam(ge=0, le=MAX_ZOOM),
        x: int = PathParam(ge=0),
        y: int = PathParam(ge=0),
    ) -> TileResponse:
        if x >= (1 << z) or y >= (1 << z):
            raise HTTPException(
                status_code=422,
                detail=f"coordinate out of range for zoom {z}: x={x}, y={y}",
            )
        hit = store.lookup(z, x, y)
        if hit["state"] != "found":
            detail = (
                "tile is unpublished"
                if hit["state"] == "unpublished"
                else "tile not found"
            )
            raise HTTPException(status_code=404, detail=detail)
        rec = hit["record"]
        return TileResponse(
            z=z,
            x=x,
            y=y,
            summary=rec["summary"],
            segment_id=hit["segment_id"],
            updated_at=rec["ts"],
        )

    @app.get("/segments", response_model=list[SegmentInfo])
    def list_segments() -> list[SegmentInfo]:
        """Live segments in priority order (oldest first, newest last)."""
        return [_segment_info(s) for s in store.list_segments()]

    @app.post("/merges", response_model=MergeInfo)
    def create_merge(req: MergeRequest) -> MergeInfo:
        """Merge adjacent segments [first..last] into one.

        With pause_before_swap=true the merge stops after writing the merged
        file (state PREPARED) and must be finished via /merges/{id}/commit.
        """
        merge = store.merge(
            req.first_segment_id, req.last_segment_id, req.pause_before_swap
        )
        return _merge_info(merge)

    @app.get("/merges", response_model=list[MergeInfo])
    def list_merges() -> list[MergeInfo]:
        return [_merge_info(m) for m in store.list_merges()]

    @app.get("/merges/{merge_id}", response_model=MergeInfo)
    def get_merge(merge_id: str) -> MergeInfo:
        return _merge_info(store.get_merge(merge_id))

    @app.post("/merges/{merge_id}/commit", response_model=MergeInfo)
    def commit_merge(merge_id: str) -> MergeInfo:
        return _merge_info(store.commit_merge(merge_id))

    @app.post("/swaps", status_code=201, response_model=SwapInfo)
    def create_swap(req: SwapRequest) -> SwapInfo:
        """Coverage-gated tile swap for a key region.

        The batch (publish + unpublish) is committed as one segment only if,
        after applying it, every z=30 cell under ``region`` is covered by
        in-use tiles at zoom >= min_zoom (stitched across levels).  On a gap
        the batch is not applied and the response is 409 with one uncovered
        z=30 coordinate.  With commit=false the swap stays PREPARED and is
        finished via POST /swaps/{id}/commit; normal publish/unpublish keep
        working meanwhile, and coverage is judged on the live tiles at
        commit time plus this batch.
        """
        region = (req.region.z, req.region.x, req.region.y)
        publish = [t.model_dump() for t in req.publish]
        unpublish = [(t.z, t.x, t.y) for t in req.unpublish]
        if req.commit:
            swap = store.swap(region, req.min_zoom, publish, unpublish)
        else:
            swap = store.create_swap(region, req.min_zoom, publish, unpublish)
        return _swap_info(swap)

    @app.get("/swaps", response_model=list[SwapInfo])
    def list_swaps() -> list[SwapInfo]:
        return [_swap_info(s) for s in store.list_swaps()]

    @app.get("/swaps/{swap_id}", response_model=SwapInfo)
    def get_swap(swap_id: str) -> SwapInfo:
        return _swap_info(store.get_swap(swap_id))

    @app.post("/swaps/{swap_id}/commit", response_model=SwapInfo)
    def commit_swap(swap_id: str) -> SwapInfo:
        return _swap_info(store.commit_swap(swap_id))

    return app


app = create_app(os.environ.get("TILE_INDEX_DATA_DIR", "./data"))
