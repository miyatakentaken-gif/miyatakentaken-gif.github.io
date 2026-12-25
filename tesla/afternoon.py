"""After-work warm-up (weekdays, no defrost).

Rules:
  * Around 3:00 PM read the car's location and cabin temperature. If the car is
    within 1 mile of work, start heating so it is warm at 3:32.
  * 3:40 - still at work means overtime: turn the climate off.
  * 4:00 - still at work: start heating again.
  * Car not at work at the first check (day off, left early): do nothing.
  * Fridays: also heat the rear-right seat, always level 1, but only when it is
    cold enough that the driver seat gets heat too (feels < 45F, cabin < 55F).

Uses the same comfort tiers as the morning script (cabin temp, driver seat,
steering wheel), minus defrost. Needs the Vehicle Location scope.

Run modes (MODE env): auto (default), where (print car location + distance).
"""
import asyncio
import math
import os
from datetime import datetime, timedelta

import aiohttp

from climate import (
    LOW,
    OFF,
    TZ,
    base_lead_minutes,
    car_state,
    decide,
    holiday_name,
    wake,
    warm_up,
    watch_until,
    load_tune,
    save_tune,
    send,
    wheel_off_when_charging,
    weather,
)
from common import find_vin, make_client
from runlog import already_ran, mark_ran

WORK_ADDRESS = "25 John Rd, Canton, MA 02021"
WORK_FALLBACK = (42.1720, -71.0910)  # used only if the address lookup fails
RADIUS_MILES = 1.0
READY = (15, 32)
OVERTIME_CHECK = (15, 40)
RECHECK = (16, 0)
FRIDAY = 4  # Monday=0
REAR_RIGHT = 5  # seat number in the Fleet API


def miles_between(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(h))


async def work_coords(session: aiohttp.ClientSession) -> tuple[float, float]:
    try:
        async with session.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": WORK_ADDRESS, "format": "json", "limit": 1},
            headers={"User-Agent": "personal-tesla-climate/1.0"},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as r:
            hits = await r.json(content_type=None)
        if hits:
            return float(hits[0]["lat"]), float(hits[0]["lon"])
    except Exception as e:
        print("Address lookup failed, using fallback:", e)
    return WORK_FALLBACK


async def car_location(api, session: aiohttp.ClientSession, vin: str) -> tuple[float, float] | None:
    url = f"{api.server}/api/1/vehicles/{vin}/vehicle_data?endpoints=location_data%3Bdrive_state"
    headers = {"Authorization": f"Bearer {api._access_token}"}
    async with session.get(url, headers=headers) as r:
        data = await r.json(content_type=None)
    drive = (data.get("response") or {}).get("drive_state") or {}
    lat, lon = drive.get("latitude"), drive.get("longitude")
    if lat is None or lon is None:
        print("No location in reply (is the Vehicle Location scope granted?):", data.get("error", ""))
        return None
    return float(lat), float(lon)


async def at_work(api, session, vin, work) -> bool:
    await wake(api, session, vin)
    loc = await car_location(api, session, vin)
    if loc is None:
        return False
    dist = miles_between(loc, work)
    print(f"{datetime.now(TZ):%H:%M} car is {dist:.2f} mi from work")
    return dist <= RADIUS_MILES


def today_at(hm: tuple[int, int]) -> datetime:
    return datetime.now(TZ).replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)


async def sleep_until(when: datetime) -> None:
    wait = (when - datetime.now(TZ)).total_seconds()
    if wait > 0:
        await asyncio.sleep(wait)


def no_defrost_plan(w: dict, cabin_f: float | None = None) -> dict | None:
    """Afternoon plan. The car sits in the sun all day, so go by the cabin, not just the weather."""
    if cabin_f is not None and cabin_f >= 65:
        print(f"Cabin already {cabin_f}F (sun) - no warm-up needed.")
        return None
    plan = decide(w, 15)  # 3 PM is outside the defrost window anyway
    if plan:
        plan["defrost_s"] = 0
        if cabin_f is not None and cabin_f >= 55:
            # mild cabin: just air at 70F, no seat/wheel heat
            plan.update(temp_f=70, seat=OFF, wheel=0)
    return plan


async def cabin_now(api, session, vin) -> float | None:
    try:
        return (await car_state(api, session, vin))["inside_f"]
    except Exception as e:
        print("Cabin read failed:", e)
        return None


def wants_rear_right(plan: dict, day: datetime) -> bool:
    return day.weekday() == FRIDAY and plan["seat"] != OFF


async def after_work_warm_up(api, car, session, vin, plan: dict) -> None:
    await warm_up(api, car, session, vin, plan)
    if wants_rear_right(plan, datetime.now(TZ)):
        try:
            await send(api, session, vin, "rear-right seat (Friday)", car.remote_seat_heater_request, REAR_RIGHT, LOW)
        except Exception as e:  # an extra: never let it break the rest of the run
            print("Rear-right seat heat failed:", e)


async def main() -> None:
    mode = os.environ.get("MODE", "auto").strip() or "auto"
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    now = datetime.now(TZ)
    print(f"Afternoon | mode {mode} | {now:%a %Y-%m-%d %H:%M} Boston")
    if holiday_name(now.date()):
        print(f"Holiday ({holiday_name(now.date())}) - nothing today.")
        return
    if scheduled:
        minutes = now.hour * 60 + now.minute
        if not (13 * 60 + 15 <= minutes <= 15 * 60 + 25):
            print("Outside the 1:15-3:25 PM Boston window (daylight-saving twin) - skipping.")
            return
        if already_ran("afternoon", now.date()):
            print("After-work warm-up already handled today - skipping duplicate run.")
            return
        mark_ran("afternoon", now.date())

    async with aiohttp.ClientSession() as session:
        work = await work_coords(session)
        print(f"Work at {work[0]:.5f}, {work[1]:.5f}")
        api = await make_client(session)
        vin = await find_vin(api)
        car = api.vehicles.createSigned(vin)

        if mode == "where":
            await at_work(api, session, vin, work)
            return

        # 1) Decide when to start so the cabin is warm at 3:32.
        if not await at_work(api, session, vin, work):
            print("Car is not at work - no after-work warm-up today.")
            return
        st = await car_state(api, session, vin)
        w = await weather(session, "work")
        cabin = st["inside_f"] if st["inside_f"] is not None else w["temp"]
        tune = load_tune()
        off = int(tune.get("afternoon_offset_min", -4))  # self-tuned, like the morning one
        lead = max(5, min(45, base_lead_minutes(cabin) + off))
        ready = today_at(READY)
        start = ready - timedelta(minutes=lead)
        print(f"Cabin {cabin}F -> lead {lead} min (tune offset {off}) -> start {start:%H:%M}")
        await sleep_until(start)

        # Re-check right before starting, in case I left early.
        if not await at_work(api, session, vin, work):
            print("Left work before start time - skipping.")
            return
        plan = no_defrost_plan(await weather(session, "work"), await cabin_now(api, session, vin))
        if plan is None:
            print("Warm enough - nothing to do.")
            return
        started = datetime.now(TZ)
        await after_work_warm_up(api, car, session, vin, plan)

        # Self-tuning: was it warm right around 3:32?
        reached, final = await watch_until(api, session, vin, ready, plan["temp_f"])
        if (started - start) > timedelta(minutes=3):
            verdict = "skipped tuning (run started late)"
        elif reached is None or reached > ready:
            off = min(20, off + 3)
            verdict = "late - starting 3 min earlier next time"
        elif (ready - reached) >= timedelta(minutes=6):
            early = int((ready - reached).total_seconds() // 60)
            off = max(-15, off - (early - 3))
            verdict = f"early by {early} min - starting {early - 3} min later next time"
        else:
            verdict = "on time"
        print("Afternoon tuning:", verdict)
        tune["afternoon_offset_min"] = off
        tune.setdefault("afternoon_history", []).append({
            "date": started.date().isoformat(), "start": f"{started:%H:%M}", "cabin_start_f": cabin,
            "warm_at": f"{reached:%H:%M}" if reached else None, "cabin_ready_f": final, "verdict": verdict,
        })
        tune["afternoon_history"] = tune["afternoon_history"][-40:]
        try:
            save_tune(tune)
        except Exception as e:
            print("Saving tune failed:", e)

        # 2) 3:40 - still at work means overtime: turn it off.
        await sleep_until(today_at(OVERTIME_CHECK))
        if not await at_work(api, session, vin, work):
            print("Left on time.")
            if plan["wheel"]:
                await wheel_off_when_charging(api, car, session, vin)
            return
        print("Still at work at 3:40 (overtime) - climate OFF.")
        print(await car.auto_conditioning_stop())

        # 3) 4:00 - still at work: heat again.
        await sleep_until(today_at(RECHECK))
        if not await at_work(api, session, vin, work):
            print("Left between 3:40 and 4:00 - done.")
            return
        print("Still at work at 4:00 - heating again.")
        plan = no_defrost_plan(await weather(session, "work"), await cabin_now(api, session, vin))
        if plan:
            await after_work_warm_up(api, car, session, vin, plan)
            if plan["wheel"]:
                await wheel_off_when_charging(api, car, session, vin)
        print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
