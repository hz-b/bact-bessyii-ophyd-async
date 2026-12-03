import asyncio
from typing import Dict

from bluesky.protocols import Reading

from bact_bessyii_ophyd_async.devices.raw.bpm_tbt import BPMTurnByTurnData, EpicsScanMode, AcquisitionMode, PulseType, \
    BPMTurnByTurnDataTrigger


def show_time_diff(r: Dict[str, Reading], t_ref:float, info:str):
    dt_x= r["libera-x"]["timestamp"] - t_ref
    dt_y= r["libera-y"]["timestamp"] - t_ref
    dt_lmt= r["libera-lmt"]["timestamp"] - t_ref
    txt = f"{dt_lmt=}, {dt_x=}, {dt_y=}"
    print(f'{info}: {txt} ')


async def run_bpm():
    t_bpm = BPMTurnByTurnData("libera", name="libera")
    pulse = BPMTurnByTurnDataTrigger(prefix="libera", name="pulse")
    await asyncio.wait_for(
        asyncio.gather(t_bpm.connect(), pulse.connect()),
        timeout=5.0
    )
    await t_bpm.acqm.set(AcquisitionMode.EVENT)
    await t_bpm.scan.set(EpicsScanMode.IO_INTR)
    c = await t_bpm.read_configuration()
    print(f"{c=}")
    # await asyncio.sleep(3.0)
    pulse_st = pulse.trg.set(PulseType.PULSE)
    await t_bpm.trigger()
    await pulse_st
    d = await t_bpm.describe()
    print(d)
    r = await t_bpm.read()

    tref = r["libera-lmt"]["timestamp"]
    show_time_diff(r, tref, "start")

    for cnt in range(3):
        data_ready =  t_bpm.trigger()
        print("waiting for new data... sending pulse")
        await pulse.trg.set(PulseType.PULSE)
        print("waiting for data available")
        await data_ready
        r = await t_bpm.read()
        show_time_diff(r, tref, f"{cnt}")
        # await asyncio.sleep(3.0)

    return
    await asyncio.sleep(3.0)


    await t_bpm.trigger()


if __name__ == "__main__":
    asyncio.run(run_bpm())
