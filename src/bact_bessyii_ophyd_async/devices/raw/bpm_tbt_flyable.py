"""Flyable extension for the BPM turn-by-turn device — DRAFT FOR DISCUSSION

Todo:
    merge it with bpm_tbt.py to a single implementation
    review how much can be simlified if using the device as flyable is the
    first target
"""

import asyncio
import time
from typing import Annotated as A, AsyncGenerator

import numpy as np
from bluesky.protocols import Flyable, Preparable, Reading, Triggerable
from event_model import DataKey
from ophyd_async.core import (
    Array1D,
    AsyncStatus,
    CALCULATE_TIMEOUT,
    CalculatableTimeout,
    ConfinedModel,
    FlyerController,
    SignalR,
    SignalRW,
    SignalDatatypeT,
    StandardFlyer,
    StandardReadable,
    StandardReadableFormat as Format,
    SubsetEnum,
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
# Fly-scan parameters
# ---------------------------------------------------------------------------
class BpmTbtFlyInfo(ConfinedModel):
    """Per-scan info passed to ``prepare()`` for a BPM turn-by-turn fly scan.

    OQ1: is the fly count-based (num_turns) or external (collect until the
    beam stops / operator disarms)? If external, num_turns is dropped and
    complete() watches a stop condition instead.
    """

    num_turns: int = Field(gt=0, frozen=True)
    """Number of turn buffers the fly scan must collect before complete() finishes."""

    min_event_time: float = Field(default=1.0, gt=0, frozen=True)
    """Minimum seconds between two buffers.

    The driver docstring says a new trigger needs >= 1 s after waiting for new
    data (non-conformity under investigation), so 1.0 s is the safe default.
    """

    timeout: CalculatableTimeout = Field(default=CALCULATE_TIMEOUT, frozen=True)
    """Total timeout for the whole fly scan.

    CALCULATE_TIMEOUT -> num_turns * min_event_time + 10 s margin.
    """


# ---------------------------------------------------------------------------
# Fly controller: the four hooks
# ---------------------------------------------------------------------------
class BPMTurnByTurnFlyController(FlyerController[BpmTbtFlyInfo]):
    """Fly logic for :class:`BPMTurnByTurnData`.

    Todo:
        * add checks that iterator collecting data is properly defined
        * transfer data as soon as MT finished to get other data (x and y)
          and store them locally or yield them
          Need to check with bluesky run engine requirements
    """

    # extra margin added on top of num_turns * min_event_time, in seconds
    TIMEOUT_MARGIN_S = 10.0

    def __init__(self, device: "BPMTurnByTurnData") -> None:
        self.device = device
        self._info: BpmTbtFlyInfo | None = None
        self._turns: int = 0
        self._mt_data_watcher : AsyncGenerator[SignalDatatypeT, None] | None = None
    # -- device-facing helpers ---------------------------------------------
    @property
    def flying(self) -> bool:
        """True between kickoff() and complete()/stop()."""
        return self._mt_data_watcher is not None

    # -- FlyerController hooks ----------------------------------------------
    async def prepare(self, value: BpmTbtFlyInfo) -> None:
        dev = self.device
        scan = await dev.scan.get_value()
        # Todo: these checks should be in stage
        # move them there
        if scan != EpicsScanMode.IO_INTR:
            raise RuntimeError(
                f"{dev.name}: fly scan requires scan in I/O Intr mode, got {scan}"
            )
        acqm = await dev.acqm.get_value()
        if acqm != AcquisitionMode.EVENT:
            raise RuntimeError(
                f"{dev.name}: fly scan requires acquisition in Event mode, got {acqm}"
            )
        self._info = value
        self._turns = 0
        self._done = asyncio.Event()
        dev._dt_diff = LocalClockLMTDifferenceCalculator(1 / (123 * 10000))

        # observe value makes connection available and returns first value
        # as soon this arrived callback connections should be installed
        # then should be ready to get data
        self._mt_data_watcher = observe_value(dev.mt)

        try:
            last_mt = await asyncio.wait_for(await anext(self._mt_data_watcher), timeout=10.0)
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"{dev.name}: kickoff timed out: no new machine time within 10 s "
                f"(beam off, or wrong scan/acqm mode)"
            ) # from None

        # Todo: check that last_mt matches expect value
        #       log it if it is not the case
        #       useful for debug info

    async def kickoff(self) -> None:
        """ready for new data as soon as first data arrived"""

        # Todo: check that self._mt_data_watcher is not set (check for None) ?
        dev = self.device
        if self._info is None or self._done is None:
            raise RuntimeError(f"{dev.name}: prepare() must run before kickoff()")

        assert self._mt_data_watcher is not None

        if self.flying and self._turns > 0:
            self.device.log.warning("Call to kickoff, but alread in flyable mode")
            # data already flowing (e.g. back-to-back prepare/kickoff)
            return

        # todo: check that last_val matches the last read value
        #       log warning if it does not match

    async def complete(self) -> None:
        dev = self.device
        # Todo: check that self._mt_data_watcher is properly defined
        if self._info is None or self._done is None:
            raise RuntimeError(f"{dev.name}: kickoff() must run before complete()")
        info = self._info

        if info.timeout == CALCULATE_TIMEOUT or info.timeout is None:
            timeout = info.num_turns * info.min_event_time + self.TIMEOUT_MARGIN_S
        else:
            timeout = info.timeout

        self.device.log.info(
            "Waiting {timeout} seconds for measurement completion for a burst of length {self.n_turns}"
        )
        await asyncio.wait_for(self._done.wait(), timeout=timeout)

    async def collect(self) -> None:
        """ready when n readings were made

        Todo:
            check that method complies to protocol!
        """
        info = self._info

        async def collect_inner():
            # complete checks that all data arrive within expected time
            # range.
            # Todo check if this double check is good
            for turn in range(info.num_turns):
                # Each datapoint shall return within some time
                # allow rather ample timeout: but not necessarily all the time
                # of the whole process
                mt = await asyncio.wait_for(
                    anext(self._mt_data_watcher), timeout=info.min_event_time + self.TIMEOUT_MARGIN_S
                )
                self.device.log.debug(
                    f"{self.device.name}: fly scan {turn}/{self._info.num_turns} turns"
                )
                # get other data (x,y what else ?) and return it to the stream

        try:
            await collect_inner()
            # disarm bookkeeping so a stray read() can't complete twice
        except Exception as e:
            # todo: how is complete informed that an exception occurred here?
            #       is it required?
            self._done.set()
        else:
            self._done.set()

    async def stop(self) -> None:
        """ensure that next run is clean

        Called by device unstage

        Todo:
            need to check how it interacts with bluesky plan
            can be that the flyable calls are made more than once
        """
        self._info = None
        self._done = None
        self._turns = 0
        self._mt_data_watcher = None
        self.device.last_mt = None


# ---------------------------------------------------------------------------
# The device: existing code + StandardFlyer mixin + fly hooks
# ---------------------------------------------------------------------------
class BPMTurnByTurnData(StandardReadable, StandardFlyer, Triggerable, EpicsDevice):
    """Turn by turn data of libera sparks

    Warning:
        After waiting for new data the application needs to wait at least
        for a second before any new trigger is issued

        Non conformities of driver and hardware are still being investigate

    Flyable:
        Implements Preparable + Flyable via :class:`StandardFlyer` and
        :class:`BPMTurnByTurnFlyController`. In a fly scan the plan loop
        calls trigger() (waits for the next new machine time) and read()
        (emits one turn buffer) until the complete() status is done.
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
        EpicsDevice.__init__(self, *args, **kwargs)
        self._dt_diff = LocalClockLMTDifferenceCalculator(1 / (123 * 10000))
        self.last_mt = None
        # StandardFlyer.prepare/kickoff/complete delegate to this controller;
        # its __init__ is intentionally not called (it takes (trigger_logic, name))
        self._trigger_logic = BPMTurnByTurnFlyController(self)

    @property
    def fly_controller(self) -> BPMTurnByTurnFlyController:
        """The fly logic, for plans/tests that want to inspect progress."""
        return self._trigger_logic  # type: ignore[return-value]

    # -- staging: compose readable-staging with flyer-stop -------------------
    @AsyncStatus.wrap
    async def stage(self) -> None:
        assert (
            await self.scan.get_value() == EpicsScanMode.IO_INTR
        ), f"{self.name}: turn by turn data scan must be in I/O Intr mode"
        assert (
            await self.acqm.get_value() == AcquisitionMode.EVENT
        ), f"{self.name}: turn by turn data acquisition must be in Event mode"
        self.last_mt = None
        # flyer side of stage (what StandardFlyer.stage() would do)
        await self._trigger_logic.stop()
        r = await super().stage()

    @AsyncStatus.wrap
    async def unstage(self) -> None:
        await self._trigger_logic.stop()  # flyer side (disarm)
        self.last_mt = None
        return await super().unstage()

    # -- readable (unchanged, plus the fly progress hook in trigger) --------
    async def describe(self) -> dict[str, DataKey]:
        r = await super().describe()
        mt = r.pop(f"{self.name}-mt")
        r.update({f"{self.name}-mt": dict(source=mt["source"], dtype="integer")})
        return r

    async def read(self) -> dict[str, Reading]:
        r = await super().read()
        mt = r.pop(f"{self.name}-mt").copy()
        v = int(mt["value"])
        if self.last_mt is not None:
            assert (
                v == self.last_mt
            ), f"expected machine time f{self.last_mt}, got machine time {v}"
        mt["value"] = v
        r.update({f"{self.name}-mt": mt})
        return r

    @AsyncStatus.wrap
    async def trigger(self):
        """
        Todo:
            review if it should stay
        """
        self.log.debug(f"{self.name}.trigger: issuing data request")

        def show_progress(mt, cnt):
            if self._dt_diff.is_set():
                dmt, dt = self._dt_diff.diff(mt)
                if self.last_mt:
                    last_mt = self._dt_diff.mt_to_dt(self.last_mt)
                else:
                    last_mt = -1e-6
                self.log.warning(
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
        # fly progress: one new turn buffer is one collected turn (OQ3)
        self._trigger_logic.count_turn()
        self.log.debug(f"issuing data request: returning future")


class BPMTurnByTurnDataTrigger(StandardReadable, EpicsDevice):
    trg: A[
        SignalRW[PulseType], PvSuffix(":triggers:t2:source_sp"), Format.UNCACHED_SIGNAL
    ]
    """Default external!

    trg single pulse for testing
    """


__all__ = ["BPMTurnByTurnData"]