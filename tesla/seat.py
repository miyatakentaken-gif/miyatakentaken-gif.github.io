"""One-off seat heater command: SEAT (0 FL, 1 FR, 2 RL, 4 RC, 5 RR) at LEVEL (0-3)."""
import asyncio
import os

import aiohttp

from climate import car_state, send, wake
from common import find_vin, make_client


async def main() -> None:
    seat, level = int(os.environ["SEAT"]), int(os.environ["LEVEL"])
    async with aiohttp.ClientSession() as session:
        api = await make_client(session)
        vin = await find_vin(api)
        car = api.vehicles.createSigned(vin)
        await wake(api, session, vin)
        await send(api, session, vin, "handshake", car.handshakeInfotainment)
        st = await car_state(api, session, vin)
        print("Car:", st)
        if level and not st.get("climate_on"):
            # seat heaters need climate on
            await send(api, session, vin, "climate start", car.auto_conditioning_start)
        await send(api, session, vin, f"seat {seat} -> {level}", car.remote_seat_heater_request, seat, level)


if __name__ == "__main__":
    asyncio.run(main())
