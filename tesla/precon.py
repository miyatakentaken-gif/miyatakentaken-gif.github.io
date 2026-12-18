"""One-off: start battery preconditioning for fast charging."""
import asyncio

import aiohttp

from climate import send, wake
from common import find_vin, make_client


async def main() -> None:
    async with aiohttp.ClientSession() as session:
        api = await make_client(session)
        vin = await find_vin(api)
        car = api.vehicles.createSigned(vin)
        await wake(api, session, vin)
        await send(api, session, vin, "handshake", car.handshakeInfotainment)
        await send(api, session, vin, "battery precondition", car.manual_preconditioning_start, tries=2)


if __name__ == "__main__":
    asyncio.run(main())
