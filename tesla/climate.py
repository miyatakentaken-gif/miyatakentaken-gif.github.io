"""Warm up the Tesla based on the outdoor feels-like temperature.

Tiers (feels-like, deg F):
  < 20    morning: defrost 3 min | 72F | driver seat HIGH
  20-32   morning: defrost 2 min | 70F | driver seat MED
  32-45   70F | driver seat LOW
  45-60   68F
  > 60    do nothing (hot-weather rules not set yet)
"Morning" = 3:00-8:59 AM Boston time. Defrost only runs in the morning.

Run modes (MODE env): auto (default), dry-run (decide only, send nothing),
test (just turn climate on at 70F so you can check the car responds).
"""
import asyncio
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp

from common import find_vin, make_client

TZ = ZoneInfo("America/New_York")
PLACES = {
    "home": (42.3576, -71.1610),  # Brighton, MA
    "work": (42.1584, -71.1448),  # Canton, MA
}
FRONT_LEFT, FRONT_RIGHT = 0, 1
OFF, LOW, MED, HIGH = 0, 1, 2, 3


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """n-th given weekday of a month (n=-1 for the last one). Monday=0."""
    if n > 0:
        d = date(year, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


# Extra days off to skip (YYYY-MM-DD), e.g. PTO or company holidays.
EXTRA_SKIP_DATES: set[str] = set()


def holiday_name(d: date) -> str | None:
    y = d.year
    days = {
        _observed(date(y, 1, 1)): "New Year's Day",
        _observed(date(y + 1, 1, 1)): "New Year's Day",
        _nth_weekday(y, 5, 0, -1): "Memorial Day",
        _observed(date(y, 7, 4)): "Independence Day",
        _nth_weekday(y, 9, 0, 1): "Labor Day",
        _nth_weekday(y, 11, 3, 4): "Thanksgiving",
        _observed(date(y, 12, 25)): "Christmas",
    }
    # Second Christmas day off: Christmas Eve (only matters when it's a weekday).
    days.setdefault(date(y, 12, 24), "Christmas Eve")
    if d.isoformat() in EXTRA_SKIP_DATES:
        return "day off"
    return days.get(d)


async def wake(api, session: aiohttp.ClientSession, vin: str, timeout: int = 90) -> None:
    """Wake the car and wait until it is online (sends a JSON body, which Tesla requires)."""
    base = f"{api.server}/api/1/vehicles/{vin}"
    headers = {"Authorization": f"Bearer {api._access_token}", "Content-Type": "application/json"}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        async with session.post(f"{base}/wake_up", json={}, headers=headers) as r:
            data = await r.json(content_type=None)
        state = (data.get("response") or {}).get("state")
        print("Car state:", state or data.get("error"))
        if state == "online":
            return
        if loop.time() > deadline:
            raise SystemExit("Car did not wake up in time.")
        await asyncio.sleep(5)


def f_to_c(f: float) -> float:
    return round((f - 32) * 5 / 9, 1)


async def feels_like(session: aiohttp.ClientSession, place: str) -> float:
    lat, lon = PLACES.get(place, PLACES["home"])
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,apparent_temperature&temperature_unit=fahrenheit"
    )
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
        r.raise_for_status()
        data = await r.json()
    cur = data["current"]
    print(f"Outdoor at {place}: {cur['temperature_2m']}F, feels like {cur['apparent_temperature']}F")
    return float(cur["apparent_temperature"])


def decide(feels: float, hour: int) -> dict | None:
    morning = 3 <= hour <= 8
    if feels < 20:
        plan = {"temp_f": 72, "seat": HIGH, "defrost_s": 180 if morning else 0}
    elif feels < 32:
        plan = {"temp_f": 70, "seat": MED, "defrost_s": 120 if morning else 0}
    elif feels < 45:
        plan = {"temp_f": 70, "seat": LOW, "defrost_s": 0}
    elif feels <= 60:
        plan = {"temp_f": 68, "seat": OFF, "defrost_s": 0}
    else:
        return None
    return plan


LATE_BATTERY_PCT = 60          # at or above this, warm for the later departure
LATE_READY = (6, 10)           # ready by 6:10 when battery is high
WARMUP_MINUTES = 20            # 20 min incl. defrost


async def battery_level(api, session: aiohttp.ClientSession, vin: str) -> int | None:
    url = f"{api.server}/api/1/vehicles/{vin}/vehicle_data?endpoints=charge_state"
    headers = {"Authorization": f"Bearer {api._access_token}"}
    async with session.get(url, headers=headers) as r:
        data = await r.json(content_type=None)
    level = ((data.get("response") or {}).get("charge_state") or {}).get("battery_level")
    return int(level) if level is not None else None


async def main() -> None:
    mode = os.environ.get("MODE", "auto").strip() or "auto"
    place = os.environ.get("PLACE", "home").strip() or "home"
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    now = datetime.now(TZ)
    print(f"Mode: {mode} | place: {place} | time: {now:%a %Y-%m-%d %H:%M} Boston")
    if scheduled and now.hour != 5:
        print("Scheduled run outside the 5 AM Boston window (daylight-saving twin) - skipping.")
        return
    if scheduled and holiday_name(now.date()):
        print(f"Holiday ({holiday_name(now.date())}) - no warm-up today.")
        return

    async with aiohttp.ClientSession() as session:
        api = car = vin = None
        if mode != "dry-run":
            api = await make_client(session)
            vin = await find_vin(api)
            car = api.vehicles.createSigned(vin)

        if mode == "battery":
            await wake(api, session, vin)
            print(f"Battery: {await battery_level(api, session, vin)}%")
            return

        # Scheduled mornings: battery >= 60% means I can leave later, so warm for 6:10.
        if scheduled and api is not None:
            await wake(api, session, vin)
            level = await battery_level(api, session, vin)
            print(f"Battery: {level}%")
            if level is not None and level >= LATE_BATTERY_PCT:
                start = now.replace(hour=LATE_READY[0], minute=LATE_READY[1], second=0, microsecond=0)
                start = start - timedelta(minutes=WARMUP_MINUTES)
                wait_s = (start - datetime.now(TZ)).total_seconds()
                if wait_s > 0:
                    print(f"Battery high - waiting until {start:%H:%M} to be warm by 6:10.")
                    await asyncio.sleep(wait_s)
            else:
                print("Battery below 60% - warming now to be ready by 5:40.")

        now = datetime.now(TZ)
        if mode == "test":
            plan = {"temp_f": 70, "seat": OFF, "defrost_s": 0}
        else:
            plan = decide(await feels_like(session, place), now.hour)
        if plan is None:
            print("Warm enough outside - nothing to do.")
            return
        print(f"Plan: cabin {plan['temp_f']}F, seats level {plan['seat']}, defrost {plan['defrost_s']}s")
        if mode == "dry-run":
            print("Dry run - no commands sent.")
            return

        print("Waking the car...")
        await wake(api, session, vin)
        await car.handshakeInfotainment()

        temp_c = f_to_c(plan["temp_f"])
        print(await car.set_temps(temp_c, temp_c))

        if plan["defrost_s"]:
            print("Defrost ON")
            print(await car.set_preconditioning_max(True, False))
            await asyncio.sleep(plan["defrost_s"])
            print("Defrost OFF -> normal climate")
            print(await car.set_preconditioning_max(False, False))

        print(await car.auto_conditioning_start())
        if plan["seat"] != OFF:
            # Driver seat only - passenger seat is left alone.
            print(await car.remote_seat_heater_request(FRONT_LEFT, plan["seat"]))
        print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
