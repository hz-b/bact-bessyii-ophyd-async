import asyncio
import logging
from typing import Dict, Sequence

from bluesky.protocols import Reading

import numpy as np
from bact_bessyii_ophyd_async.devices.raw.bpm_tbt import (
    AcquisitionMode,
    BPMTurnByTurnData,
    BPMTurnByTurnDataTrigger,
    EpicsScanMode,
    PulseType,
)

logger = logging.getLogger("bpm-tbt-simple-example")


def extract_dts(r: Dict[str, Reading], prefix: str, t_ref: float):
    dt_x = r[f"{prefix}-x"]["timestamp"] - t_ref
    dt_y = r[f"{prefix}-y"]["timestamp"] - t_ref
    dt_lmt = r[f"{prefix}-mt"]["timestamp"] - t_ref
    return dt_x, dt_y, dt_lmt


def show_time_diff(result: Sequence[Dict[str, Reading]], prefixes: Sequence[str], t_ref: float, info: str):
    mt_scale = 1. / (123 * 10000)
    tmp = [
        extract_dts(r, prefix, t_ref) for r, prefix in zip(result, prefixes)
    ]
    tmp = np.array(tmp).ravel()
    mts = np.array([r[f"{p}-mt"]["value"] for r, p in zip(result, prefixes)]) * mt_scale
    txt = f"ts: {tmp.mean():8.3f} +/- {tmp.std():8.3f}: {tmp.min():8.3f} ... {tmp.max():8.3f} "
    logger.warning(f"{info}: {txt}")
    txt = f"mt: {mts.mean():8.3f} +/- {mts.std():8.3f}: {mts.min():8.3f} ... {mts.max():8.3f} "
    logger.warning(f"{info}: {txt}")


async def run_bpm_inner(t_bpms, pulses, names):
    logger.warning("Starting evaluation... sending pulse in 2 seconds")
    data_ready = asyncio.gather(*[t_bpm.trigger() for t_bpm in t_bpms])
    pulse_ready = asyncio.gather(*[pulse.trg.set(PulseType.PULSE) for pulse in pulses])
    await pulse_ready
    await data_ready
    r = await asyncio.gather(*[t_bpm.read() for t_bpm in t_bpms])
    tref = r[0]["BPMZ1D1R-mt"]["timestamp"]
    show_time_diff(r, names, tref, "start  ")

    for cnt in range(100 * 100):
        logger.warning(f"Round {cnt}")
        await asyncio.sleep(.1)
        data_ready = asyncio.gather(*[t_bpm.trigger() for t_bpm in t_bpms])
        await asyncio.sleep(.1)
        await asyncio.gather(*[pulse.trg.set(PulseType.PULSE) for pulse in pulses])
        await data_ready
        r = await asyncio.gather(*[t_bpm.read() for t_bpm in t_bpms])
        show_time_diff(r, names, tref, f"      {cnt}")
        # show_time_diff(r, tref, f"{cnt}")
        # await asyncio.sleep(3.0)


def bpm_name_gen():
    for sector in range(1, 8+1):
        for sector_type in ["D", "T"]:
            for bpm_num in range(1, 7+1):
                if sector == 6 and sector_type == "D" and bpm_num == 5:
                    continue
                yield f"BPMZ{bpm_num}{sector_type}{sector}R"


bpm_names = [bpm_name for bpm_name in bpm_name_gen()]

async def run_bpm_all():

    t_bpms = [
        BPMTurnByTurnData(f"{name}:signals:tdp_synth", name=name, trigger_timeout=15)
        for name in bpm_names
    ]
    pulses = [
        BPMTurnByTurnDataTrigger(f"{name}", name=name)
        for name in bpm_names
    ]
    await asyncio.gather(
        *(
        [t_bpm.connect(timeout=10) for t_bpm in t_bpms] +
        [t_pulse.connect(timeout=10) for t_pulse in pulses]
            )
    )
    # await asyncio.wait_for(
    #    asyncio.gather(t_bpm.connect(), pulse.connect()), timeout=5.0
    # )
    await asyncio.gather(
        *(
        [t_bpm.acqm.set(AcquisitionMode.EVENT) for t_bpm in t_bpms] +
        [t_bpm.scan.set(EpicsScanMode.IO_INTR) for t_bpm in t_bpms]
            )
    )
    # Some delay so that the box can setup itself
    await asyncio.sleep(2)
    # await asyncio.sleep(3.0)

    try:
        await asyncio.gather(*[t_bpm.stage() for t_bpm in t_bpms])
        await run_bpm_inner(t_bpms, pulses, bpm_names)
    finally:
        await asyncio.gather(*[t_bpm.unstage() for t_bpm in t_bpms])

if __name__ == "__main__":
    asyncio.run(run_bpm_all())
