"""One-off: send a destination (address text) to the car's navigation."""
import asyncio
import os

import aiohttp

from climate import send, wake
from common import find_vin, make_client


async def main() -> None:
    dest = os.environ["DEST"].strip()
    async with aiohttp.ClientSession() as session:
        api = await make_client(session)
        vin = await find_vin(api)
        car = api.vehicles.createSigned(vin)
        await wake(api, session, vin)
        await send(api, session, vin, "handshake", car.handshakeInfotainment)
        await send(api, session, vin, f"navigate to {dest}", car.navigation_request, dest, tries=2)


if __name__ == "__main__":
    asyncio.run(main())
