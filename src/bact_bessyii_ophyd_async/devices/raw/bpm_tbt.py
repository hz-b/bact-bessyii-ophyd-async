import itertools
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
)
from ophyd_async.epics.core import EpicsDevice, PvSuffix

from bact_bessyii_ophyd_async.utils.utils import wait_for_new_value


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


class BPMTurnByTurnData(StandardReadable, Triggerable, EpicsDevice):
    """
    Todo:
        add Triggerable Protocol
    """

    # fmt:off
    x:    A[ SignalR[Array1D[np.int32]] , PvSuffix( ":signals:tdp_synth.X[:4095]" ), Format.UNCACHED_SIGNAL ]
    y:    A[ SignalR[Array1D[np.int32]] , PvSuffix( ":signals:tdp_synth.Y[:4095]" ), Format.UNCACHED_SIGNAL ]
    mt:   A[ SignalR[str]               , PvSuffix( ":signals:tdp_synth.MT"       ), Format.UNCACHED_SIGNAL ]
    acqm: A[ SignalRW[AcquisitionMode]  , PvSuffix( ":signals:tdp_synth.ACQM"     ), Format.CONFIG_SIGNAL   ]
    """Acquisition mode
    
    should be of type event
    """
    scan: A[ SignalRW[EpicsScanMode]    , PvSuffix( ":signals:tdp_synth.SCAN"     ), Format.CONFIG_SIGNAL   ]
    """scan mode to use 

    Should be I/O Intr when meausuring, passive when not
    """
    # attenuation: A[ SignalRW[float], PvSuffix(":att_sp"),  Format.CONFIG_SIGNAL]
    # input_attenuation: A[SignalRW[str], PvSuffix(":input_att_sp"), Format.CONFIG_SIGNAL]
    # saturation: A[SignalR[float], PvSuffix(":max_adc"),  Format.HINTED_UNCACHED_SIGNAL]
    # fmt:on

    async def describe(self) -> dict[str, DataKey]:
         r = await super().describe()
         mt=r.pop(f"{self.name}-mt")
         r.update({f"{self.name}-lmt": dict(source=mt["source"], dtype="integer")})
         return r

    async def read(self) -> dict[str, Reading]:
         r = await super().read()
         lmt = r.pop(f"{self.name}-mt").copy()
         lmt["value"] = int(lmt["value"])
         r.update({f"{self.name}-lmt": lmt})
         return r

    @AsyncStatus.wrap
    async def trigger(self):
          self.log.warning(f"issuing data request")
          await wait_for_new_value(self.mt, timeout=10)
          self.log.warning(f"issuing data request: returning future")


class BPMTurnByTurnDataTrigger(StandardReadable, EpicsDevice):
    trg:  A[ SignalRW[PulseType], PvSuffix( ":triggers:t2:source_sp" ),  Format.UNCACHED_SIGNAL]
    """Default external!
    
    trg single pusle for testing
    """