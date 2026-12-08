"""Tests for the BPM turn-by-turn device (single implementation in bpm_tbt,
ophyd-async 0.22).

Mock-based (``connect(mock=True)`` + ``set_mock_value``): no IOC needed,
unlike the live-IOC tests in this folder. Covers the fly contract from the
design spec:

* prepare arms a burst of N points and caches them locally for collect
* kickoff completes at the first observe_value yield on MT (the baseline,
  excluded from the burst; warning if it differs from the last measurement)
* every new MT during flying is cached as one data point (x, y, mt)
* complete when N points written; per-sample timeout ceil(sample_time) s
* collect drains the cache (bluesky's "written so far" fly idiom)
* stage checks the operator-owned scan/acqm modes (never writes them)

Run:  cd repo && PYTHONPATH=src python -m pytest tests/test_bpm_tbt_flyable.py -v
"""

import asyncio
import logging
import threading
import time as time_mod

import numpy as np
import pytest
import pytest_asyncio
from bluesky import RunEngine
from bluesky import plan_stubs as bps
from bluesky.protocols import (
    Collectable,
    EventPageCollectable,
    Flyable,
    Preparable,
    Readable,
    Triggerable,
)
from bluesky.utils import plan
from ophyd_async.core import set_mock_value

from bact_bessyii_ophyd_async.devices.raw.bpm_tbt import (
    AcquisitionMode,
    BPMTbtFlyCtx,
    BpmTbtFlyInfo,
    EpicsScanMode,
    BPMTurnByTurnData,
)

N = 4096


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture
async def bpm():
    """A fresh mock-connected device with valid measurement modes."""
    dev = BPMTurnByTurnData("TEST:BPM", name="bpm")
    await dev.connect(mock=True)
    set_mock_value(dev.x, np.zeros(N, dtype=np.int32))
    set_mock_value(dev.y, np.arange(N, dtype=np.int32))
    set_mock_value(dev.mt, "100")
    set_mock_value(dev.scan, EpicsScanMode.IO_INTR)
    set_mock_value(dev.acqm, AcquisitionMode.EVENT)
    return dev


async def push_mt(dev, mt, x_val=None, delay=0.15):
    """Push a new machine time (optionally with a tagged x column)."""
    if x_val is not None:
        set_mock_value(dev.x, np.full(N, x_val, dtype=np.int32))
    set_mock_value(dev.mt, str(mt))
    await asyncio.sleep(delay)


async def drain_pages(dev):
    return [page async for page in dev.collect_pages()]


def page_mts(pages):
    return [m for p in pages for m in p["data"]["bpm-mt"]]


# ---------------------------------------------------------------------------
# Unit tests: fly info, protocol conformance, describe
# ---------------------------------------------------------------------------
def test_fly_info_timeout_formula():
    """User spec example: N=5 @ 3.5 s/sample -> 4*5+5 = 25 s total."""
    info = BpmTbtFlyInfo(num_turns=5, sample_time=3.5)
    assert info.per_sample_timeout == 4.0  # ceil(3.5)
    assert info.calculated_timeout == 4.0 * 5 + 5.0
    # explicit override wins
    assert BpmTbtFlyInfo(num_turns=5, sample_time=3.5, timeout=99).calculated_timeout == 99
    # invalid values rejected
    with pytest.raises(Exception):
        BpmTbtFlyInfo(num_turns=0, sample_time=1.0)
    with pytest.raises(Exception):
        BpmTbtFlyInfo(num_turns=1, sample_time=-1.0)


@pytest.mark.asyncio
async def test_protocol_conformance(bpm):
    for proto in (
        Flyable,
        Preparable,
        Triggerable,
        Readable,
        Collectable,
        EventPageCollectable,
    ):
        assert isinstance(bpm, proto), f"device does not satisfy {proto.__name__}"


@pytest.mark.asyncio
async def test_describe_and_describe_collect(bpm):
    """mt DataKey keeps its required fields (incl. shape) with dtype integer;
    describe_collect is the flat new-style dict (= describe output)."""
    d = await bpm.describe()
    mt = d["bpm-mt"]
    assert mt["dtype"] == "integer"
    assert "shape" in mt, "describe() must keep the DataKey's shape field"
    assert d["bpm-x"]["dtype"] == "array"
    assert await bpm.describe_collect() == d


# ---------------------------------------------------------------------------
# Fly behaviour (direct protocol)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_happy_fly_baseline_excluded(bpm):
    await bpm.stage().task
    await bpm.prepare(BpmTbtFlyInfo(num_turns=3, sample_time=0.2)).task
    kick = bpm.kickoff()
    await asyncio.sleep(0.15)  # kickoff is immediate (baseline = current MT)
    await kick.task

    for mt in (200, 210, 220):
        await push_mt(bpm, mt, x_val=mt)
    await bpm.complete().task

    pages = await drain_pages(bpm)
    assert len(pages) == 1
    assert page_mts(pages) == [200, 210, 220]  # baseline 100 excluded
    for col_x, m in zip(pages[0]["data"]["bpm-x"], [200, 210, 220]):
        assert np.all(col_x == m), f"x column not tagged with mt {m}"
    assert len(pages[0]["time"]) == 3  # per-event times list
    assert bpm.last_mt == 220
    await bpm.unstage().task


@pytest.mark.asyncio
async def test_kickoff_baseline_warning_and_repeated_mt_skip(bpm, caplog):
    """A baseline differing from the last measurement only WARNS; a repeated
    MT (no new buffer) must not be counted as a sample."""
    bpm.last_mt = 220  # the "value returned last during the last measurement"
    await bpm.stage().task
    set_mock_value(bpm.mt, "500")  # data flowed while not measuring
    await bpm.prepare(BpmTbtFlyInfo(num_turns=3, sample_time=0.2)).task

    caplog.set_level(logging.WARNING, logger="ophyd_async.devices")
    kick = bpm.kickoff()
    await asyncio.sleep(0.15)
    await kick.task
    for mt in (510, 530, 530, 520):  # 530 twice: second push is a skip
        await push_mt(bpm, mt, x_val=mt)
    await bpm.complete().task

    warnings = [r.getMessage() for r in caplog.records if "baseline machine time" in r.getMessage()]
    assert len(warnings) == 1, warnings
    assert "500" in warnings[0] and "220" in warnings[0]

    assert page_mts(await drain_pages(bpm)) == [510, 530, 520]
    await bpm.unstage().task


@pytest.mark.asyncio
async def test_per_sample_timeout(bpm):
    """A stalled stream fails the fly after ceil(sample_time) s per sample."""
    await bpm.stage().task
    await bpm.prepare(BpmTbtFlyInfo(num_turns=5, sample_time=0.2)).task
    kick = bpm.kickoff()
    await asyncio.sleep(0.15)
    await kick.task
    await push_mt(bpm, 610)  # one point in, then the stream stalls

    comp = bpm.complete()
    with pytest.raises(RuntimeError, match="per-sample timeout"):
        await comp.task
    await bpm.unstage().task


@pytest.mark.asyncio
async def test_collect_drains_incrementally(bpm):
    """collect_pages() returns only the points written since the last collect."""
    await bpm.stage().task
    await bpm.prepare(BpmTbtFlyInfo(num_turns=3, sample_time=0.2)).task
    kick = bpm.kickoff()
    await asyncio.sleep(0.15)
    await kick.task

    await push_mt(bpm, 700, x_val=700)
    assert page_mts(await drain_pages(bpm)) == [700]

    for mt in (710, 720):
        await push_mt(bpm, mt, x_val=mt)
    await bpm.complete().task
    assert page_mts(await drain_pages(bpm)) == [710, 720]
    assert await drain_pages(bpm) == []  # nothing left
    await bpm.unstage().task


@pytest.mark.asyncio
async def test_collect_outside_fly_yields_nothing(bpm):
    """No armed burst (or only config-signal staging) -> empty collect."""
    pages = [page async for page in bpm.collect_pages()]
    assert pages == []


@pytest.mark.asyncio
async def test_stage_checks_modes(bpm):
    """Mode checks live in stage() (snapshot todo #5), not prepare — and the
    device never WRITES the modes (operator-owned)."""
    set_mock_value(bpm.scan, EpicsScanMode.PASSIVE)  # operator has it wrong
    with pytest.raises(AssertionError):
        await bpm.stage().task
    # the device never wrote the mode back: still what the operator set
    assert await bpm.scan.get_value() == EpicsScanMode.PASSIVE
    # restore: staging with valid modes works, and prepare no longer checks
    set_mock_value(bpm.scan, EpicsScanMode.IO_INTR)
    await bpm.stage().task
    await bpm.prepare(BpmTbtFlyInfo(num_turns=1, sample_time=1.0)).task
    await bpm.unstage().task


@pytest.mark.asyncio
async def test_step_scan_unchanged(bpm, caplog):
    """The original step-scan surface (trigger wait-for-new-MT + read) works,
    and an MT mismatch now logs an error instead of asserting (upstream 0a387f4)."""
    await bpm.stage().task
    trig = bpm.trigger()
    await asyncio.sleep(0.15)
    set_mock_value(bpm.mt, "900")
    set_mock_value(bpm.x, np.full(N, 900, dtype=np.int32))
    await trig.task
    r = await bpm.read()
    assert r["bpm-mt"]["value"] == 900
    assert np.all(r["bpm-x"]["value"] == 900)

    # mismatch: read sees a different MT than the last trigger -> error, no crash
    set_mock_value(bpm.mt, "910")
    with caplog.at_level(logging.ERROR, logger="ophyd_async.devices"):
        r2 = await bpm.read()
    assert r2["bpm-mt"]["value"] == 910
    assert any("expected machine time" in m.getMessage() for m in caplog.records)
    await bpm.unstage().task


@pytest.mark.asyncio
async def test_unstage_cancels_in_flight_fly(bpm):
    """unstage cancels a running fly without hanging; device is reusable."""
    await bpm.stage().task
    await bpm.prepare(BpmTbtFlyInfo(num_turns=10, sample_time=0.5)).task
    kick = bpm.kickoff()
    await asyncio.sleep(0.15)
    await kick.task
    await push_mt(bpm, 1000)
    # bounded wait: a broken cancel would hang the test
    await asyncio.wait_for(bpm.unstage().task, timeout=5)

    # recover: one more small fly
    await bpm.stage().task
    await bpm.prepare(BpmTbtFlyInfo(num_turns=2, sample_time=0.2)).task
    kick = bpm.kickoff()
    await asyncio.sleep(0.15)
    await kick.task
    for mt in (1100, 1110):
        await push_mt(bpm, mt)
    await bpm.complete().task
    assert page_mts(await drain_pages(bpm)) == [1100, 1110]
    await bpm.unstage().task


# ---------------------------------------------------------------------------
# RunEngine integration: the real collect contract
# ---------------------------------------------------------------------------
@plan
def bpm_fly_plan(dev, info):
    # stage(wait=True): bps.stage alone returns before staging finishes,
    # which would race prepare() against the STAGING state
    yield from bps.stage(dev, wait=True)
    yield from bps.open_run()
    yield from bps.prepare(dev, info, group="prep")
    yield from bps.wait("prep")
    # fly_stub: declare_stream(collect=True) -> kickoff ->
    # collect_while_completing(flush 50 ms) -> complete (inside)
    yield from bps.fly_stub(
        [dev], stream_name="primary", collect=True, collect_flush_period=0.05
    )
    yield from bps.close_run()
    yield from bps.unstage(dev, wait=True)


def _build_device():
    async def _build():
        dev = BPMTurnByTurnData("TEST:BPM", name="bpm")
        await dev.connect(mock=True)
        set_mock_value(dev.x, np.zeros(N, dtype=np.int32))
        set_mock_value(dev.y, np.arange(N, dtype=np.int32))
        set_mock_value(dev.mt, "800")
        set_mock_value(dev.scan, EpicsScanMode.IO_INTR)
        set_mock_value(dev.acqm, AcquisitionMode.EVENT)
        return dev

    return asyncio.run(_build())


def test_runengine_fly_stub():
    """A full RunEngine fly: start, descriptor (from describe_collect),
    event pages (mt column + paired x columns + contiguous seq_num), stop."""
    dev = _build_device()
    re = RunEngine(md={"model": "bpm-tbt-fly-test"})
    docs = []
    re.subscribe(lambda name, doc: docs.append((name, doc)))

    def push(mt):
        x = np.full(N, mt, dtype=np.int32)

        def _push():
            set_mock_value(dev.x, x)
            set_mock_value(dev.mt, str(mt))

        # The RE loop runs on its own thread; call_soon_threadsafe is the
        # thread-safe way to push mock values while the plan runs.
        re.loop.call_soon_threadsafe(_push)

    # The RunEngine must run in the MAIN thread (it installs a SIGINT
    # handler); the mock machine times are fed from a worker thread.
    def feeder():
        time_mod.sleep(0.6)  # stage/open_run/prepare/declare/kickoff are fast
        for mt in (800, 810, 820):
            push(mt)
            time_mod.sleep(0.4)

    ft = threading.Thread(target=feeder, daemon=True)
    ft.start()
    re(bpm_fly_plan(dev, BpmTbtFlyInfo(num_turns=3, sample_time=0.3)))
    ft.join(timeout=5)

    by_name = {}
    for name, doc in docs:
        by_name.setdefault(name, []).append(doc)
    for expected in ("start", "descriptor", "event_page", "stop"):
        assert expected in by_name, f"missing {expected} doc; got {list(by_name)}"

    desc = by_name["descriptor"][0]
    assert desc["name"] == "primary"
    assert set(desc["data_keys"]) == {"bpm-x", "bpm-y", "bpm-mt"}
    assert desc["data_keys"]["bpm-mt"]["dtype"] == "integer"
    assert desc["data_keys"]["bpm-x"]["dtype"] == "array"

    mts = [m for p in by_name["event_page"] for m in p["data"]["bpm-mt"]]
    assert mts == [800, 810, 820]
    seqs = [s for p in by_name["event_page"] for s in p["seq_num"]]
    assert seqs == [1, 2, 3]
    for p in by_name["event_page"]:
        for col_x, m in zip(p["data"]["bpm-x"], p["data"]["bpm-mt"]):
            assert np.all(col_x == m), f"x column not tagged with mt {m}"

    stop = by_name["stop"][0]
    assert stop["exit_status"] == "success"
    assert stop["num_events"] == {"primary": 3}


# ---------------------------------------------------------------------------
# Sanity: the ctx helper used across the tests
# ---------------------------------------------------------------------------
def test_ctx_drain_is_atomic_and_counts():
    ctx = BPMTbtFlyCtx(info=BpmTbtFlyInfo(num_turns=2, sample_time=1.0))
    p = lambda v: {"data": {"bpm-mt": v}, "timestamps": {"bpm-mt": 0.0}, "time": 0.0}  # noqa: E731
    ctx.add_point(p(1))
    assert ctx.drain() == [p(1)]
    assert ctx.pending == []
    assert ctx.written == 1
    ctx.add_point(p(2))
    assert ctx.drain()[0]["data"]["bpm-mt"] == 2
    assert ctx.written == 2
