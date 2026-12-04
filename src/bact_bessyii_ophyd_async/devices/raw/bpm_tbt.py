import time
from typing import Annotated as A

import numpy as np
from bluesky.protocols import Reading, Triggerable
from event_model import DataKey
from ophyd_async.core import (
    Array1D,
    AsyncStatus,
    SignalR,
    SignalRW,
    StandardReadable,
    StandardReadableFormat as Format,
    SubsetEnum,
    observe_value,
)
from ophyd_async.epics.core import EpicsDevice, PvSuffix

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


class BPMTurnByTurnData(StandardReadable, Triggerable, EpicsDevice):
    """Turn by turn data of libera sparks

    Warning:
        After waiting for new data the application needs to wait at least
        for a second before any new trigger is issued

        Non conformities of driver and hardware are still being investigate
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

    # attenuation: A[ SignalRW[float], PvSuffix(":att_sp"),  Format.CONFIG_SIGNAL]
    # input_attenuation: A[SignalRW[str], PvSuffix(":input_att_sp"), Format.CONFIG_SIGNAL]
    # saturation: A[SignalR[float], PvSuffix(":max_adc"),  Format.HINTED_UNCACHED_SIGNAL]
    # fmt:on

    def __init__(self, *args, trigger_timeout: float, **kwargs) -> None:
        assert trigger_timeout > 0, "{trigger_timout} must be >0"
        EpicsDevice.__init__(self, *args, **kwargs)
        self._dt_diff = LocalClockLMTDifferenceCalculator(1 / (123 * 10000))
        self.trigger_timeout = trigger_timeout
        self.last_mt = None

    @AsyncStatus.wrap
    async def stage(self) -> None:
        assert (
            await self.scan.get_value() == EpicsScanMode.IO_INTR
        ), f"{self.name}: turn by turn data scan must be in I/O Intr mode"
        assert (
            await self.acqm.get_value() == AcquisitionMode.EVENT
        ), f"{self.name}: turn by turn data acquisition must be in Event mode"
        self.last_mt = None
        r = await super().stage()

    @AsyncStatus.wrap
    async def unstage(self) -> None:
        self.last_mt = None
        return await super().unstage()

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
        if self.last_mt is not None:
            if not  v == self.last_mt:
                self.log.error(
                    f"{self.name}: expected machine time {self.last_mt}, got machine time {v}"
                )
        mt["value"] = v
        r.update({f"{self.name}-mt": mt})
        return r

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
            async for cnt, value in aenumerate(observe_value(self.mt, done_timeout=self.trigger_timeout)):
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
