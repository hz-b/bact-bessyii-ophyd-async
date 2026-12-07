import asyncio
import logging
from typing import Dict

from bluesky.protocols import Reading

from bact_bessyii_ophyd_async.devices.raw.bpm_tbt import (
    AcquisitionMode,
    BPMTurnByTurnData,
    BPMTurnByTurnDataTrigger,
    EpicsScanMode,
    PulseType,
)

logger = logging.getLogger("bpm-tbt-simple-example")

def show_time_diff(r: Dict[str, Reading], t_ref: float, info: str):
    dt_x = r["libera-x"]["timestamp"] - t_ref
    dt_y = r["libera-y"]["timestamp"] - t_ref
    dt_lmt = r["libera-mt"]["timestamp"] - t_ref
    txt = f"{dt_lmt=:.3f}, {dt_x=:.3f}, {dt_y=:.3f}"
    logger.warning(f"{info}: {txt}")


async def run_bpm_inner(t_bpm, pulse):
    logger.warning("Starting evaluation... sending pulse in 2 seconds")
    data_st = t_bpm.trigger()
    pulse_st = pulse.trg.set(PulseType.PULSE)
    await pulse_st
    await data_st
    r = await t_bpm.read()
    tref = r["libera-mt"]["timestamp"]
    show_time_diff(r, tref, "start")

    for cnt in range(100 * 100):
        logger.warning(f"Round {cnt}")
        await asyncio.sleep(.1)
        data_ready = t_bpm.trigger()
        await asyncio.sleep(.1)
        await pulse.trg.set(PulseType.PULSE)
        await data_ready
        r = await t_bpm.read()
        show_time_diff(r, tref, f"{cnt}")
        # await asyncio.sleep(3.0)


async def run_bpm(prefix="libera"):

    t_bpm = BPMTurnByTurnData(f"{prefix}:signals:tdp_synth", name="libera", trigger_timeout=6)
    # t_bpm = BPMTurnByTurnData("libera:signals:tdp_synth_long", name="libera", trigger_timeout=10)
    pulse = BPMTurnByTurnDataTrigger(prefix=prefix, name="pulse")
    await t_bpm.connect()
    await pulse.connect()
    # await asyncio.wait_for(
    #    asyncio.gather(t_bpm.connect(), pulse.connect()), timeout=5.0
    # )
    await t_bpm.acqm.set(AcquisitionMode.EVENT)
    await t_bpm.scan.set(EpicsScanMode.IO_INTR)
    # Some delay so that the box can setup itself
    await asyncio.sleep(2)
    c = await t_bpm.read_configuration()
    logger.warning(f"{c=}")
    # await asyncio.sleep(3.0)

    try:
        await t_bpm.stage()
        await run_bpm_inner(t_bpm, pulse)
    finally:
        await t_bpm.unstage()

if __name__ == "__main__":
    prefix="BPMZ4T2R"
    asyncio.run(run_bpm(prefix))
