import asyncio
import aioca
import aioca.types

from bact_bessyii_ophyd_async.devices.raw.bpm_tbt import EpicsScanMode
from bact_bessyii_ophyd_async.utils.utils import wait_for_new_value, aenumerate


async def test_aioca_read(prefix: str):
    aioca.camonitor
    r = await aioca.caget(f"{prefix}", format=2)
    assert len(r) == 1024 * 1024, f"returned array with length {len(r)}"
    return r

async def libera_config(prefix: str):
    # Event driven
    await aioca.caput(f"{prefix}.ACQM", 2)
    # I/ Intr
    await aioca.caput(f"{prefix}.SCAN", EpicsScanMode.IO_INTR)


async def libera_trigger_pulse(prefix: str):
    """Send a single pulse"""
    await aioca.caput(f"{prefix}:triggers:t2:source_sp", 3)


async def test_aioca(prefix: str):

    prefix_tbt = f"{prefix}:signals:tdp_synth_long"
    await libera_config(prefix_tbt)
    await libera_trigger_pulse(prefix)
    for i in range(2):
        await libera_trigger_pulse(prefix)
        print("t: ", end="")
        for cnt in range(2):
            print(".", end="")
            r = await test_aioca_read(prefix_tbt)
            if cnt >= 2:
                break
        print(f" {r=}")


if __name__ == "__main__":

    prefix = "BPMZ5D1R"
    prefix = "libera"
    asyncio.run(test_aioca(prefix))
