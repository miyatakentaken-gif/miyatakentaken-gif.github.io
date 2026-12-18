"""One-off: navigate to the Canton Supercharger (car preconditions the battery on the way)."""
import asyncio

import aiohttp

from climate import nav_to_supercharger, send, wake
from common import find_vin, make_client


async def main() -> None:
    async with aiohttp.ClientSession() as session:
        api = await make_client(session)
        vin = await find_vin(api)
        car = api.vehicles.createSigned(vin)
        await wake(api, session, vin)
        await send(api, session, vin, "handshake", car.handshakeInfotainment)
        await nav_to_supercharger(api, car, session, vin)


if __name__ == "__main__":
    asyncio.run(main())
