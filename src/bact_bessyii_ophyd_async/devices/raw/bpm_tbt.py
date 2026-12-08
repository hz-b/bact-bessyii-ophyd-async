"""BPM turn-by-turn device with flyable support — ophyd-async 0.22.

SINGLE IMPLEMENTATION (snapshot todo #1/#2): the flyable device IS
bpm_tbt.py — no parallel copy of BPMTurnByTurnData. The fly logic stays a
separate class (BPMTbtFlyLogic, ophyd-async house style, cf. SimMotorLogic).

Design spec (user, 2026-12-03):

    prepare  -> arm a burst of N points; the device caches the burst locally
                for collect. Modes are operator-configured; the device never
                writes them (checked in stage, not prepare — todo #5).
    kickoff  -> observe_value on MT. The FIRST observe yield is the baseline:
                it is the MT returned last during the last measurement; if it
                differs, log a warning (data flowed while not measuring).
                The baseline does NOT belong to the burst data.
    flying   -> every NEW MT arrival: read all non-config signals (x, y, mt)
                via the device's own signal reads and cache the point locally.
    complete -> done when N points have been written (or timeout).
    collect  -> returns the points written so far since the last collect
                (the local cache drains as data is collected).

Snapshot todos (819c81b) resolved by this implementation:
    #3/#7/#9 (watcher definition checks): not needed by design — the
        observe_value generator is created AND closed inside fly()
        (contextlib.aclosing); StandardFlyable's state machine rejects
        out-of-order prepare/kickoff/complete calls.
    #4 (transfer x/y as soon as MT arrived, store locally, check RunEngine
        requirements): read_fly_point() per new MT into the BPMTbtFlyCtx
        cache; collect compliance proven by test_runengine_fly_stub (real
        RunEngine, fly_stub + declare_stream + collect_while_completing).
    #5 (mode checks in stage): prepare_to_fly no longer checks scan/acqm;
        stage() asserts them.
    #6/#8 (baseline vs last measured, warn): done in fly() phase 1.
    #10 (collect complies to protocol): EventPageCollectable with flat
        describe_collect() (= describe()) and draining collect_pages();
        RunBundler emits pages as-is for single objects, so the device
        implements "since last collect" by draining.
    #11 (double timeout check): per-sample timeout via
        observe_value(timeout=ceil(sample_time)) detects a stalled stream;
        the total deadline (ceil(sample_time)*N+5 s) bounds the whole burst.
        Both kept on purpose.
    #12 (how does complete learn about exceptions): in the 0.22 API the
        fly() generator IS the complete — an exception raised in it fails
        the complete() status directly (see test_per_sample_timeout).
    #13 (stop/unstage interaction, repeated calls): unstage() cancels a
        running fly before ensure_stopped(); the state machine (STAGED ->
        PREPARED -> FLYING -> FLOWN) makes repeated/misordered calls raise
        TransitionError instead of corrupting state
        (see test_unstage_cancels_in_flight_fly).
    #14 (should trigger stay): yes — trigger() is the step-scan surface
        (wait-for-new-MT) and stays unchanged; the fly loop does not use it.

Cross-checked against the bluesky/ophyd-async references (v0.22.0 / 1.16.0):
  - bluesky plans.py ``fly(flyers, stream_name=..., collect=True,
    collect_flush_period=...)`` -> fly_stub: declare_stream(collect=True)
    (data keys from describe_collect) -> kickoff_all(wait) -> either
    collect_while_completing (incremental, flush period) or complete_all +
    one collect_all (whole burst at the end). A draining collect_pages()
    satisfies BOTH modes. stage/open_run/prepare are the plan's job, not
    fly()'s.
  - bluesky tests/test_external_assets_and_paging.py: new-style
    (singly nested) describe_collect is a FLAT {f"{name}-{pv}": DataKey};
    collect_pages yields PartialEventPage(data={k: [..]},
    timestamps={k: [..]}, time=[per-event times]) — ``time`` is a LIST.
  - ophyd-async StandardDetector: its collect path is asset-based (files on
    disk via collect_asset_docs). Our spec caches in memory, so the
    in-memory EventPageCollectable path is the right model.

Timeouts (user spec): the user supplies the expected per-sample time
(``sample_time``, e.g. 3.5 s). The per-sample (per-MT-update) observation
timeout is ``ceil(sample_time)``; the total fly timeout is
``ceil(sample_time) * N + 5 s`` — e.g. N=5 @ 3.5 s -> 4*5+5 = 25 s. An
explicit ``timeout`` overrides the total.

v0.22 flyer API notes (verified against tag v0.22.0):
    - FlyableLogic[PrepareT, CtxT] hooks: prepare_to_fly(name, value,
      previous_ctx) (async generator, first yield = context), fly(ctx)
      (async generator, first yield must be KICKED_OFF), ensure_ready()
      (stage, default ensure_stopped), ensure_stopped() (unstage).
      Defining ``stop()`` or the old ``on_*`` names raises TypeError.
    - StandardFlyable keeps the prepared context in self._ctx; unstage()
      cancels a running prepare()/fly() BEFORE running ensure_stopped().
    - Triggerable/EventPageCollectable protocols must stay AFTER EpicsDevice
      in the base list (non-cooperative __init__ breaks the super() chain).

The step-scan interface (stage asserts / trigger() wait-for-new-data /
read() logging MT mismatch) is the original device behavior.
"""

import asyncio
import contextlib
import math
import time
from dataclasses import dataclass, field
from functools import cached_property
from typing import Annotated as A, Any, AsyncGenerator

import numpy as np
from bluesky.protocols import EventPageCollectable, Reading, Triggerable
from event_model import DataKey
from ophyd_async.core import (
    Array1D,
    AsyncStatus,
    CALCULATE_TIMEOUT,
    CalculatableTimeout,
    ConfinedModel,
    FlyableLogic,
    KICKED_OFF,
    SignalR,
    SignalRW,
    StandardFlyable,
    StandardReadable,
    StandardReadableFormat as Format,
    SubsetEnum,
    WatcherUpdate,
    observe_value,
)
from ophyd_async.epics.core import EpicsDevice, PvSuffix
from pydantic import Field

from ...utils.utils import aenumerate


class EpicsScanMode(SubsetEnum):
    IO_INTR = "I/O Intr"
    EVENT = "Event"
    PASSIVE = "Passive"


class PulseType(SubsetEnum):
    OFF = "Off"
    INTERNAL = "Internal"
    PULSE = "Pulse"


class AcquisitionMode(SubsetEnum):
    EVENT = "Event"


class LocalClockLMTDifferenceCalculator:
    """Difference between libera clock and local clock

    Currently only used for debugging
    """

    def __init__(self, lmt_to_seconds: float) -> None:
        self.mt_ref = None
        self.t_ref = None
        self.lmt_to_seconds = lmt_to_seconds

    def is_set(self) -> bool:
        return self.mt_ref is not None and self.t_ref is not None

    def set_ref(self, mt_ref: int):
        self.mt_ref = mt_ref
        self.t_ref = time.time()

    def raw_diff(self, mt: int):
        assert self.is_set(), "was set_ref called before?"
        dmt = mt - self.mt_ref
        dt = time.time() - self.t_ref
        return dmt, dt

    def diff(self, mt: int):
        dmt, dt = self.raw_diff(mt)
        return dmt * self.lmt_to_seconds, dt

    def mt_to_dt(self, mt: int):
        dmt = mt - self.mt_ref
        return dmt * self.lmt_to_seconds


# ---------------------------------------------------------------------------
# Fly-scan parameters and per-scan context
# ---------------------------------------------------------------------------
class BpmTbtFlyInfo(ConfinedModel):
    """Per-scan info passed to ``prepare()`` for a BPM turn-by-turn fly scan."""

    num_turns: int = Field(gt=0, frozen=True)
    """Burst length N: number of turn buffers (new machine times) to collect."""

    sample_time: float = Field(gt=0, frozen=True)
    """Expected seconds per sample, supplied by the user (e.g. 3.5).

    Drives the timeouts: per-sample observation timeout = ceil(sample_time),
    total fly timeout = ceil(sample_time) * num_turns + 5 s (unless ``timeout``
    is given explicitly). Example: N=5, sample_time=3.5 -> 4*5+5 = 25 s.
    """

    timeout: CalculatableTimeout = Field(default=CALCULATE_TIMEOUT, frozen=True)
    """Optional explicit total timeout for the whole fly scan (seconds)."""

    @property
    def per_sample_timeout(self) -> float:
        """Per-MT-update observation timeout, in seconds (ceil of sample_time)."""
        return float(math.ceil(self.sample_time))

    @property
    def calculated_timeout(self) -> float:
        """Total fly timeout: explicit ``timeout`` or the calculated formula."""
        if self.timeout not in (CALCULATE_TIMEOUT, None):
            return self.timeout
        return self.per_sample_timeout * self.num_turns + BPMTbtFlyLogic.EXTRA_TIMEOUT_S


@dataclass
class _FlyPoint:
    """One cached burst point: the non-config readings at one machine time."""

    data: dict[str, Any]
    timestamps: dict[str, float]
    time: float


@dataclass
class BPMTbtFlyCtx:
    """Per-scan context threaded prepare_to_fly -> fly -> collect_pages.

    The ``pending`` list is the local burst cache: fly() appends points as
    they arrive, collect_pages() drains them (atomic swap, no await between
    pop and clear, so the two tasks on the same loop never interleave).
    Memory is bounded by the collect cadence, not by N.
    """

    info: BpmTbtFlyInfo
    flying: bool = False
    written: int = 0  # points written so far (monotonic, 0..num_turns)
    pending: list[_FlyPoint] = field(default_factory=list)

    def add_point(self, point: _FlyPoint) -> None:
        self.pending.append(point)
        self.written += 1

    def drain(self) -> list[_FlyPoint]:
        out, self.pending = self.pending, []
        return out


# ---------------------------------------------------------------------------
# Fly logic (split variant: separate class, ophyd-async house style)
# ---------------------------------------------------------------------------
class BPMTbtFlyLogic(FlyableLogic[BpmTbtFlyInfo, BPMTbtFlyCtx]):
    """Fly logic for one :class:`BPMTurnByTurnData`.

    The fly loop owns the MT observation: kickoff returns at the first
    observe yield (baseline, excluded from the burst), then every new MT
    yields one cached data point until num_turns are written.
    """

    #: extra seconds added on top of per_sample_timeout * N for the total
    #: fly timeout ("only a few seconds" per spec)
    EXTRA_TIMEOUT_S = 5.0

    def __init__(self, device: "BPMTurnByTurnData") -> None:
        self.device = device

    async def ensure_stopped(self) -> None:
        """Runs on unstage() (after the fly task is cancelled) and, via the
        default ensure_ready(), on stage().

        Pure software: modes are operator-owned (the device never writes
        scan/acqm), and last_mt is intentionally KEPT — it is the "value
        returned last during the last measurement" that the kickoff baseline
        is compared against. StandardFlyable cancels the fly task itself.
        """
        self.device.log.debug(f"{self.device.name}.ensure_stopped: fly disarmed")

    async def prepare_to_fly(
        self, name: str, value: BpmTbtFlyInfo, previous_ctx: BPMTbtFlyCtx | None
    ) -> AsyncGenerator[BPMTbtFlyCtx, None]:
        """Arm a burst of value.num_turns points; yield a fresh cache context.

        Mode validation (scan/acqm) deliberately happens in stage(), not
        here (snapshot todo #5: operator-configured, checked once when the
        device is taken into use). previous_ctx is intentionally not
        reused: every burst starts empty.
        """
        dev = self.device
        # fresh timing reference per fly scan (debug helper, used by trigger())
        dev._dt_diff = LocalClockLMTDifferenceCalculator(1 / (123 * 10000))
        yield BPMTbtFlyCtx(info=value)

    async def fly(self, ctx: BPMTbtFlyCtx) -> AsyncGenerator[WatcherUpdate, None]:
        """Run the burst: observe MT, cache one point per new machine time.

        Phase 1 (before KICKED_OFF): the first observe_value yield is the
        baseline MT (the value from the last measurement). It does not belong
        to the burst; if it differs from the last measured MT, log a warning.

        Phase 2 (after KICKED_OFF): every new MT -> read all non-config
        signals -> cache the point. Repeated MTs (no new buffer) are skipped.
        Finishes when num_turns points are written; a per-sample timeout of
        ceil(sample_time) s fails the fly if the stream stalls, and the total
        timeout (per_sample * N + 5 s) bounds the whole burst.
        """
        dev = self.device
        per_sample = ctx.info.per_sample_timeout
        total = ctx.info.calculated_timeout
        loop = asyncio.get_running_loop()
        deadline = loop.time() + total

        observe = observe_value(dev.mt, timeout=per_sample)
        async with contextlib.aclosing(observe):
            baseline = int(await anext(observe))
            if dev.last_mt is not None and baseline != dev.last_mt:
                dev.log.warning(
                    f"{dev.name}: kickoff baseline machine time {baseline} != "
                    f"last measured {dev.last_mt} (new data arrived while not "
                    f"measuring?); baseline excluded from burst data"
                )
            else:
                dev.log.debug(
                    f"{dev.name}: kickoff baseline machine time {baseline} "
                    f"(excluded from burst data)"
                )
            ctx.flying = True
            try:
                yield KICKED_OFF
                try:
                    async for mt_str in observe:
                        mt = int(mt_str)
                        if mt == dev.last_mt:
                            # monitor update without a new buffer: not a sample
                            dev.log.debug(f"{dev.name}: repeated MT {mt}, skipping")
                            continue
                        if loop.time() > deadline:
                            raise RuntimeError(
                                f"{dev.name}: fly scan timed out after {total:.1f}s "
                                f"with {ctx.written}/{ctx.info.num_turns} points written"
                            )
                        dev.last_mt = mt
                        ctx.add_point(await dev.read_fly_point())
                        if ctx.written >= ctx.info.num_turns:
                            break
                        yield WatcherUpdate(
                            current=ctx.written,
                            initial=0,
                            target=ctx.info.num_turns,
                        )
                except asyncio.TimeoutError:
                    raise RuntimeError(
                        f"{dev.name}: no new machine time within "
                        f"{per_sample:.0f}s (per-sample timeout) at point "
                        f"{ctx.written}/{ctx.info.num_turns}"
                    ) from None
            finally:
                ctx.flying = False


# ---------------------------------------------------------------------------
# The device: original step-scan surface + StandardFlyable + collect
# ---------------------------------------------------------------------------
class BPMTurnByTurnData(
    StandardReadable,
    StandardFlyable[BpmTbtFlyInfo, BPMTbtFlyCtx],
    EpicsDevice,
    Triggerable,
    EventPageCollectable,
):
    """Turn by turn data of libera sparks

    Warning:
        After waiting for new data the application needs to wait at least
        for a second before any new trigger is issued

        Non conformities of driver and hardware are still being investigate

    Flyable (ophyd-async 0.22):
        Implements Preparable + Flyable (StandardFlyable + BPMTbtFlyLogic)
        and EventPageCollectable. Canonical fly plan:

            RE(fly([bpm], stream_name="primary", collect=True,
                   collect_flush_period=0.1))

        or, with explicit steps (stage/open_run/prepare are the plan's job):

            yield from bps.stage(bpm)
            yield from bps.open_run()
            yield from bps.prepare(bpm, BpmTbtFlyInfo(num_turns=N, sample_time=t))
            yield from bps.fly_stub(
                [bpm], stream_name="primary", collect=True,
                collect_flush_period=0.1,   # omit for: collect the whole
            )                               # burst once, after completion
            yield from bps.close_run()
            yield from bps.unstage(bpm)

        Each collected point carries the non-config signals (x, y, mt) read
        at one machine time.
    """

    # fmt:off
    x:    A[ SignalR [ Array1D[np.int32] ] , PvSuffix( ".X[:4095]" ), Format.UNCACHED_SIGNAL ]
    y:    A[ SignalR [ Array1D[np.int32] ] , PvSuffix( ".Y[:4095]" ), Format.UNCACHED_SIGNAL ]
    mt:   A[ SignalR [ str               ] , PvSuffix( ".MT"       ), Format.UNCACHED_SIGNAL ]
    acqm: A[ SignalRW[ AcquisitionMode   ] , PvSuffix( ".ACQM"     ), Format.CONFIG_SIGNAL   ]
    """Acquisition mode

    should be of type event
    """
    scan: A[ SignalRW[ EpicsScanMode     ] , PvSuffix( ".SCAN"     ), Format.CONFIG_SIGNAL   ]
    """scan mode to use

    Should be I/O Intr when measuring, passive when not
    """
    # fmt:on

    def __init__(self, *args, **kwargs) -> None:
        # MRO: StandardFlyable.__init__ forwards (prefix, name) to
        # EpicsDevice.__init__ -> Device.__init__ (which does not chain
        # further). Triggerable/EventPageCollectable must stay AFTER
        # EpicsDevice: bluesky protocol classes have a non-cooperative
        # __init__ that would break the super().__init__ chain (same
        # pattern as DemoPointDetector).
        super().__init__(*args, **kwargs)
        self._dt_diff = LocalClockLMTDifferenceCalculator(1 / (123 * 10000))
        self.last_mt = None

    @cached_property
    def logic(self) -> BPMTbtFlyLogic:
        """The fly logic; built lazily once the signals exist."""
        return BPMTbtFlyLogic(self)

    # -- staging: the device only CHECKS the modes (operator-owned) ---------
    # super().stage() -> _StandardBase.stage: state transition + runs ALL
    # _stage_funcs (StandardReadable child staging AND the flyer's
    # ensure_ready hook); unstage() additionally cancels a running
    # prepare()/fly() first. Note: last_mt is deliberately NOT reset here —
    # it is the kickoff baseline reference ("last measurement").
    @AsyncStatus.wrap
    async def stage(self) -> None:
        assert (
            await self.scan.get_value() == EpicsScanMode.IO_INTR
        ), f"{self.name}: turn by turn data scan must be in I/O Intr mode"
        assert (
            await self.acqm.get_value() == AcquisitionMode.EVENT
        ), f"{self.name}: turn by turn data acquisition must be in Event mode"
        await super().stage()

    @AsyncStatus.wrap
    async def unstage(self) -> None:
        await super().unstage()

    # -- fly data point: all non-config signals at one machine time ---------
    async def read_fly_point(self) -> _FlyPoint:
        """Read x, y, mt (the non-config signals) as one burst point.

        ``Signal.read()`` returns ``{signal_name: Reading}``; the machine
        time is converted to int (matching the describe() dtype fix).
        """
        reads = await asyncio.gather(self.x.read(), self.y.read(), self.mt.read())
        data: dict[str, Any] = {}
        timestamps: dict[str, float] = {}
        for r in reads:
            for key, reading in r.items():
                if key.endswith("-mt"):
                    reading = dict(reading, value=int(reading["value"]))
                data[key] = reading["value"]
                timestamps[key] = reading["timestamp"]
        return _FlyPoint(
            data=data,
            timestamps=timestamps,
            time=timestamps[f"{self.name}-mt"],
        )

    # -- collect (EventPageCollectable) -------------------------------------
    async def describe_collect(self) -> dict[str, DataKey]:
        """Flat (singly nested) data keys = the describe() output
        (bluesky's new-style collectable; the stream must be pre-declared
        with declare_stream(..., collect=True), which fly(collect=True) does).
        """
        return await self.describe()

    async def collect_pages(self) -> AsyncGenerator[dict[str, Any], None]:
        """Yield one event page per call with the points written since the
        last collect (the local burst cache drains as data is collected).

        Singly nested devices are emitted as-is by the RunBundler (no index
        diffing), so the device itself must implement "since last collect".
        ``time`` is a list with one entry per event in the page.
        Yields nothing when there is no armed burst or nothing is pending.
        """
        ctx = self._ctx
        if not isinstance(ctx, BPMTbtFlyCtx):
            return
        points = ctx.drain()
        if not points:
            return
        keys = list(points[0].data.keys())
        yield {
            "time": [p.time for p in points],
            "data": {k: [p.data[k] for p in points] for k in keys},
            "timestamps": {k: [p.timestamps[k] for p in points] for k in keys},
        }

    # -- readable (unchanged step-scan surface) -----------------------------
    async def describe(self) -> dict[str, DataKey]:
        r = await super().describe()
        # Keep the full DataKey (source, shape, units, ...) and only
        # override the dtype: rebuilding it as dict(source=..., dtype=...)
        # drops 'shape' and fails event-model descriptor validation.
        r[f"{self.name}-mt"] = dict(r[f"{self.name}-mt"], dtype="integer")
        return r

    async def read(self) -> dict[str, Reading]:
        r = await super().read()
        mt = r.pop(f"{self.name}-mt").copy()
        v = int(mt["value"])
        if self.last_mt is not None and v != self.last_mt:
            # log, don't crash (same policy as upstream bpm_tbt.py, 0a387f4)
            self.log.error(
                f"{self.name}: expected machine time {self.last_mt}, got machine time {v}"
            )
        mt["value"] = v
        r.update({f"{self.name}-mt": mt})
        return r

    # -- trigger (step-scan only; the fly loop does not use it) -------------
    @AsyncStatus.wrap
    async def trigger(self):
        self.log.debug(f"{self.name}.trigger: issuing data request")

        def show_progress(mt, cnt):
            if self._dt_diff.is_set():
                dmt, dt = self._dt_diff.diff(mt)
                if self.last_mt:
                    last_mt = self._dt_diff.mt_to_dt(self.last_mt)
                else:
                    last_mt = -1e-6
                self.log.debug(
                    f"{self.name}.trigger round {cnt} waiting for new data: {last_mt=:.3f} {dmt=:.3f} {dt=:.3f} {mt=}"
                )

        async def wait_for_new_data() -> int:
            first = True
            async for cnt, value in aenumerate(observe_value(self.mt, done_timeout=8)):
                mt = int(value)
                if not self._dt_diff.is_set() and not first:
                    # good chances that lmt and timestamp correspond
                    # as this is new data
                    self._dt_diff.set_ref(mt)

                show_progress(mt, cnt)
                if not first:
                    return mt
                else:
                    # observe_value yields the CURRENT value first
                    first = False
                    # need to remove it! mt can overflow:
                    # then this check will not work!
                    # if self.last_mt and mt > self.last_mt:
                    #    self.log.warning(
                    #        f"{self.name}.trigger round seems I got new data in first round, breaking out"
                    #    )
                    #    return mt
            else:
                raise ValueError("should not end up here")

        mt = await wait_for_new_data()
        assert mt is not None
        self.last_mt = mt
        self.log.debug(f"issuing data request: returning future")


class BPMTurnByTurnDataTrigger(StandardReadable, EpicsDevice):
    trg: A[
        SignalRW[PulseType], PvSuffix(":triggers:t2:source_sp"), Format.UNCACHED_SIGNAL
    ]
    """Default external!

    trg single pulse for testing
    """


__all__ = [
    "AcquisitionMode",
    "EpicsScanMode",
    "PulseType",
    "BPMTurnByTurnData",
    "BPMTurnByTurnDataTrigger",
    "BpmTbtFlyInfo",
    "BPMTbtFlyCtx",
    "BPMTbtFlyLogic",
    "LocalClockLMTDifferenceCalculator",
]
