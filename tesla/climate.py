"""Warm up the Tesla before the morning commute.

Comfort tiers (outdoor feels-like, deg F):
  < 20    72F | driver seat MED  | steering wheel HIGH
  20-32   72F | driver seat MED  | steering wheel LOW
  32-45   72F | driver seat LOW  | steering wheel LOW
  45-60   70F | steering wheel LOW
  > 60    do nothing (hot-weather rules not set yet)

Defrost (mornings 3:00-8:59 only): when it is at/below freezing, when frost is
likely (<= 38F with the air close to its dew point), or when it is snowing /
freezing-raining. 2 min normally, 3 min below 20F, 5 min in snow or ice.

Scheduled weekday runs: start at 5:00, read battery + cabin temperature, pick
the ready time (5:35, or 6:10 when battery >= 60%; always 5:35 plus Supercharger
navigation on the last workday of the week), start early enough for the
cabin temperature, then watch the cabin warm up and self-tune the lead time.

Manual runs with LEAVE_AT (HH:MM): from 30 min after sunrise, no defrost and the
climate starts 5 min before leaving; earlier (dark) times keep the old rules.

Run modes (MODE env): auto (default), dry-run (decide only, send nothing),
test (climate on at 70F), off (climate off), battery (print battery level and cabin temp).
"""
import asyncio
import json
import os
import subprocess
from pathlib import Path
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp

from common import find_vin, make_client
from runlog import already_ran, mark_ran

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
EXTRA_SKIP_DATES: set[str] = {"2026-12-15", "2026-12-28", "2026-12-31", "2027-01-01"}  # PTO / days off (YYYY-MM-DD)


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


def is_workday(d: date) -> bool:
    return d.weekday() < 5 and holiday_name(d) is None


def is_last_workday_of_week(d: date) -> bool:
    """Usually Friday; earlier when the rest of the week is off (e.g. Wed Dec 30, 2026)."""
    return is_workday(d) and not any(is_workday(d + timedelta(days=i)) for i in range(1, 5 - d.weekday()))


async def wake(api, session: aiohttp.ClientSession, vin: str, timeout: int = 150) -> None:
    """Wake the car and wait until it is online.

    Tolerates empty / non-JSON replies and an expired access token (refreshes it),
    which happened when the car had gone back to deep sleep.
    """
    base = f"{api.server}/api/1/vehicles/{vin}"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        headers = {"Authorization": f"Bearer {api._access_token}", "Content-Type": "application/json"}
        state, note = None, ""
        try:
            async with session.post(f"{base}/wake_up", json={}, headers=headers) as r:
                status = r.status
                text = await r.text()
            if status == 401:
                note = "token expired - refreshing"
                await api.refresh_access_token()
            else:
                try:
                    data = json.loads(text) if text.strip() else {}
                except ValueError:
                    data = {}
                state = (data.get("response") or {}).get("state")
                note = state or data.get("error") or f"HTTP {status}, empty reply"
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            note = f"network error: {e}"
        print("Car state:", note)
        if state == "online":
            await asyncio.sleep(4)  # let it settle; commands sent instantly can still bounce as offline
            return
        if loop.time() > deadline:
            raise SystemExit("Car did not wake up in time.")
        # back off harder when Tesla rate-limits us (HTTP 429)
        await asyncio.sleep(15 if "429" in note else 5)


async def send(api, session, vin, label, fn, *args, tries: int = 4):
    """Send one command; if the car drops back to 'offline', wake it and retry."""
    for i in range(1, tries + 1):
        try:
            res = await fn(*args)
            print(label, "->", res)
            return res
        except Exception as e:
            if i == tries:
                raise
            print(f"{label} failed ({type(e).__name__}: {e}) - waking and retrying ({i}/{tries - 1})")
            await wake(api, session, vin)


def f_to_c(f: float) -> float:
    return round((f - 32) * 5 / 9, 1)


def c_to_f(c: float | None) -> float | None:
    return None if c is None else round(c * 9 / 5 + 32, 1)


# ---------- weather ----------
SNOW_ICE_CODES = {56, 57, 66, 67, 71, 73, 75, 77, 85, 86}


async def weather(session: aiohttp.ClientSession, place: str) -> dict:
    lat, lon = PLACES.get(place, PLACES["home"])
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lon}&temperature_unit=fahrenheit"
        "&current=temperature_2m,apparent_temperature,dew_point_2m,relative_humidity_2m,weather_code,snowfall,precipitation"
        "&daily=sunrise&timezone=America%2FNew_York&forecast_days=1"
    )
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
        r.raise_for_status()
        data = await r.json()
        cur = data["current"]
    try:
        sunrise = datetime.fromisoformat(data["daily"]["sunrise"][0]).replace(tzinfo=TZ)
    except Exception:
        sunrise = None
    w = {
        "sunrise": sunrise,
        "temp": float(cur["temperature_2m"]),
        "feels": float(cur["apparent_temperature"]),
        "dew": float(cur["dew_point_2m"]),
        "code": int(cur.get("weather_code") or 0),
        "snow": float(cur.get("snowfall") or 0),
        "rh": float(cur.get("relative_humidity_2m") or 0),
        "precip": float(cur.get("precipitation") or 0),
    }
    print(f"Weather at {place}: {w['temp']}F, feels {w['feels']}F, dew point {w['dew']}F, humidity {w['rh']}%, code {w['code']}")
    return w


# ---------- car ----------
async def car_state(api, session: aiohttp.ClientSession, vin: str) -> dict:
    url = f"{api.server}/api/1/vehicles/{vin}/vehicle_data?endpoints=charge_state%3Bclimate_state"
    headers = {"Authorization": f"Bearer {api._access_token}"}
    async with session.get(url, headers=headers) as r:
        data = await r.json(content_type=None)
    resp = data.get("response") or {}
    charge, climate = resp.get("charge_state") or {}, resp.get("climate_state") or {}
    return {
        "battery": charge.get("battery_level"),
        "inside_f": c_to_f(climate.get("inside_temp")),
        "outside_f": c_to_f(climate.get("outside_temp")),
        "climate_on": climate.get("is_climate_on"),
    }


async def wheel_off_when_charging(api, car, session, vin, minutes: int = 150) -> None:
    """After a warm-up, watch (without waking the car) for charging to start, then turn the wheel heat off."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + minutes * 60
    print(f"Watching up to {minutes} min for charging to start (then steering wheel heat OFF)")
    while loop.time() < deadline:
        await asyncio.sleep(120)
        headers = {"Authorization": f"Bearer {api._access_token}"}
        try:
            async with session.get(f"{api.server}/api/1/vehicles/{vin}", headers=headers) as r:
                if r.status == 401:
                    await api.refresh_access_token()
                    continue
                state = ((await r.json(content_type=None)).get("response") or {}).get("state")
            if state != "online":
                continue  # asleep/offline: don't wake it just to check
            url = f"{api.server}/api/1/vehicles/{vin}/vehicle_data?endpoints=charge_state"
            async with session.get(url, headers=headers) as r:
                charging = (((await r.json(content_type=None)).get("response") or {}).get("charge_state") or {}).get("charging_state")
        except Exception as e:
            print("Charge check failed:", e)
            continue
        if charging in ("Charging", "Starting"):
            print(f"{datetime.now(TZ):%H:%M} charging started -> steering wheel heat OFF")
            try:
                await send(api, session, vin, "wheel off", car.remote_steering_wheel_heat_level_request, 0)
            except Exception as e:
                print("Wheel off failed:", e)
            return
    print("No charging seen - stopped watching.")


SUPERCHARGER_NAME = "Tesla Supercharger, 100 Royall St, Canton, MA 02021"
SUPERCHARGER_GPS = (42.206309, -71.121143)  # Canton, MA (Trillium)


async def nav_to_supercharger(api, car, session, vin) -> None:
    try:
        await send(api, session, vin, "nav to Supercharger", car.navigation_request, SUPERCHARGER_NAME, tries=2)
    except Exception as e:
        print("Nav by name failed, trying GPS:", e)
        try:
            await send(api, session, vin, "nav to Supercharger (GPS)", car.navigation_gps_request, *SUPERCHARGER_GPS, tries=2)
        except Exception as e2:
            print("Nav to Supercharger failed:", e2)


# ---------- decisions ----------
# fog (45, 48), drizzle (51-57), rain (61-67), showers (80-82)
FOG_WET_CODES = {45, 48, 51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82}


DAYLIGHT_AFTER_SUNRISE_MIN = 30   # this long after sunrise counts as daylight
DAYLIGHT_LEAD_MIN = 5             # daylight trips: start the climate 5 min before leaving


def is_daylight(w: dict, when: datetime) -> bool:
    """True from 30 min after today's sunrise on (no defrost, 5-min warm-up)."""
    sr = w.get("sunrise")
    return sr is not None and when >= sr + timedelta(minutes=DAYLIGHT_AFTER_SUNRISE_MIN)


# Paused Dec 25, 2026: small windshield chip, sudden heat could spread it.
# Set back to True once the glass is repaired.
DEFROST_ENABLED = False


def defrost_seconds(w: dict, hour: int, when: datetime | None = None) -> int:
    """Defrost time to actually use (always 0 while defrost is paused)."""
    return defrost_needed_seconds(w, hour, when) if DEFROST_ENABLED else 0


def defrost_needed_seconds(w: dict, hour: int, when: datetime | None = None) -> int:
    if not 3 <= hour <= 8:
        return 0
    if when is not None and is_daylight(w, when):
        return 0
    snowy = w["code"] in SNOW_ICE_CODES or w["snow"] > 0
    if snowy:
        return 180
    frost_likely = w["temp"] <= 38 and (w["temp"] - w["dew"]) <= 4
    if w["temp"] <= 32 or frost_likely:
        return 180
    # Morning dew / fog / mist: wet glass blocks the FSD cameras.
    foggy = w["code"] in FOG_WET_CODES
    damp = w.get("rh", 0) >= 85 or (w["temp"] - w["dew"]) <= 5 or w.get("precip", 0) > 0
    if foggy or damp:
        return 120
    return 0


def decide(w: dict, hour: int, when: datetime | None = None) -> dict | None:
    feels = w["feels"]
    if feels < 20:
        plan = {"temp_f": 72, "seat": MED, "wheel": 3}  # seat capped at MED by request
    elif feels < 32:
        plan = {"temp_f": 72, "seat": MED, "wheel": 1}
    elif feels < 45:
        plan = {"temp_f": 72, "seat": LOW, "wheel": 1}
    elif feels <= 60:
        plan = {"temp_f": 70, "seat": OFF, "wheel": 1}
    else:
        return None
    plan["defrost_s"] = defrost_seconds(w, hour, when)
    return plan


# ---------- lead time + self-tuning ----------
TUNE_FILE = Path(__file__).with_name("tune.json")
LATE_BATTERY_PCT = 60          # at or above this, warm for the later departure
EARLY_READY = (5, 35)
LATE_READY = (6, 10)


def load_tune() -> dict:
    try:
        return json.loads(TUNE_FILE.read_text())
    except Exception:
        return {"offset_min": 0, "history": []}


def base_lead_minutes(cabin_f: float) -> int:
    if cabin_f >= 50:
        return 10
    if cabin_f >= 40:
        return 15
    if cabin_f >= 32:
        return 20
    if cabin_f >= 20:
        return 25
    return 30


def save_tune(tune: dict) -> None:
    tune["history"] = tune["history"][-40:]
    TUNE_FILE.write_text(json.dumps(tune, indent=2) + "\n")
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    git = ["git", "-c", "user.name=github-actions", "-c", "user.email=github-actions@users.noreply.github.com"]
    subprocess.run(git + ["add", str(TUNE_FILE)], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "Warm-up log + tuning"], check=True)
    subprocess.run(["git", "pull", "-q", "--rebase"], check=True)
    subprocess.run(["git", "push", "-q"], check=True)


# ---------- actions ----------
async def warm_up(api, car, session, vin, plan: dict) -> None:
    print(f"Plan: cabin {plan['temp_f']}F, driver seat {plan['seat']}, wheel {plan['wheel']}, defrost {plan['defrost_s']}s")
    await wake(api, session, vin)
    await send(api, session, vin, "handshake", car.handshakeInfotainment)
    temp_c = f_to_c(plan["temp_f"])
    await send(api, session, vin, "set_temps", car.set_temps, temp_c, temp_c)
    if plan["defrost_s"]:
        await send(api, session, vin, "Defrost ON", car.set_preconditioning_max, True, False)
        await asyncio.sleep(plan["defrost_s"])
        await send(api, session, vin, "Defrost OFF -> normal climate", car.set_preconditioning_max, False, False)
    await send(api, session, vin, "climate start", car.auto_conditioning_start)
    if plan["defrost_s"]:
        # Defrost mode switches every seat/wheel heater to Auto; turn the passenger seat back off.
        await send(api, session, vin, "passenger seat off", car.remote_seat_heater_request, FRONT_RIGHT, OFF)
    if plan["seat"] != OFF:
        # Driver seat only.
        await send(api, session, vin, "driver seat", car.remote_seat_heater_request, FRONT_LEFT, plan["seat"])
    if plan["wheel"]:
        try:
            await send(api, session, vin, "wheel", car.remote_steering_wheel_heat_level_request, plan["wheel"])
        except Exception as e:  # not every car has a heated wheel
            print("Steering wheel heat not available:", e)


async def watch_until(api, session, vin, ready: datetime, target_f: float) -> tuple[datetime | None, float | None]:
    """Poll the cabin temperature until the ready time; return when it got warm and the final temp."""
    reached, last = None, None
    while True:
        try:
            st = await car_state(api, session, vin)
            last = st["inside_f"]
        except Exception as e:
            print("Cabin read failed:", e)
        now = datetime.now(TZ)
        print(f"{now:%H:%M} cabin {last}F")
        if reached is None and last is not None and last >= target_f - 2:
            reached = now
        if now >= ready:
            return reached, last
        await asyncio.sleep(min(120, max(5, (ready - now).total_seconds())))


async def scheduled_morning(api, car, session, vin, now: datetime) -> None:
    await wake(api, session, vin)
    st = await car_state(api, session, vin)
    w = await weather(session, "home")
    print(f"Car: battery {st['battery']}%, cabin {st['inside_f']}F, outside sensor {st['outside_f']}F")

    # Last workday of the week is always a Supercharger morning, whatever the battery level.
    last_workday = is_last_workday_of_week(now.date())
    if last_workday:
        print("Last workday of the week -> charging morning (early ready time + Supercharger nav).")
    hm = LATE_READY if (st["battery"] or 0) >= LATE_BATTERY_PCT and not last_workday else EARLY_READY
    ready = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    cabin = st["inside_f"] if st["inside_f"] is not None else w["temp"]
    tune = load_tune()
    lead = base_lead_minutes(cabin) + int(tune.get("offset_min", 0))
    if defrost_needed_seconds(w, now.hour) >= 300:
        lead += 5  # snow/ice: extra time for the longer defrost
    lead = max(8, min(45, lead))
    start = ready - timedelta(minutes=lead)
    print(f"Ready by {ready:%H:%M} (battery rule), lead {lead} min (cabin {cabin}F, tune offset {tune.get('offset_min', 0)}) -> start {start:%H:%M}")

    wait_s = (start - datetime.now(TZ)).total_seconds()
    if wait_s > 0:
        await asyncio.sleep(wait_s)

    w = await weather(session, "home")
    plan = decide(w, datetime.now(TZ).hour)
    if plan is None:
        print("Warm enough outside - no heat needed.")
        if last_workday:
            wait_s = (ready - datetime.now(TZ)).total_seconds()
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            await wake(api, session, vin)
            await nav_to_supercharger(api, car, session, vin)
        return
    started = datetime.now(TZ)
    started_late = (started - start) > timedelta(minutes=3)
    if started_late:
        print(f"GitHub started this run late ({started:%H:%M} vs planned {start:%H:%M}) - won't tune on today's result.")
    await warm_up(api, car, session, vin, plan)

    reached, final = await watch_until(api, session, vin, ready, plan["temp_f"])
    if last_workday or (st["battery"] is not None and st["battery"] < LATE_BATTERY_PCT):
        # Low battery = Supercharger day: navigate to the Canton Supercharger so the car
        # preconditions the battery on the way (direct precondition command isn't allowed for us).
        await nav_to_supercharger(api, car, session, vin)
    offset = int(tune.get("offset_min", 0))
    if started_late:
        verdict = "skipped tuning (run started late)"
    elif reached is None or reached > ready:
        offset = min(20, offset + 3)
        verdict = "late - starting 3 min earlier next time"
    elif (ready - reached) >= timedelta(minutes=6):
        # aim for "warm ~3 min before ready": shift by the whole surplus, not a fixed step
        early = int((ready - reached).total_seconds() // 60)
        shift = early - 3
        offset = max(-15, offset - shift)
        verdict = f"early by {early} min - starting {shift} min later next time"
    else:
        verdict = "on time"
    print(f"Cabin {final}F at {ready:%H:%M}; warm at {reached:%H:%M}" if reached else f"Cabin {final}F at {ready:%H:%M}; never reached target")
    print("Tuning:", verdict)
    tune["offset_min"] = offset
    tune["history"].append({
        "date": started.date().isoformat(), "start": f"{started:%H:%M}", "ready": f"{ready:%H:%M}",
        "battery": st["battery"], "cabin_start_f": st["inside_f"], "outside_f": w["temp"], "feels_f": w["feels"],
        "defrost_s": plan["defrost_s"], "warm_at": f"{reached:%H:%M}" if reached else None,
        "cabin_ready_f": final, "verdict": verdict,
    })
    save_tune(tune)
    if plan["wheel"]:
        await wheel_off_when_charging(api, car, session, vin)


async def wait_for_departure(session, place: str, leave_at: str) -> None:
    """Manual trips with a departure time (HH:MM, today): wait so the car is warm when he leaves.
    From 30 min after sunrise: start 5 min before. Before that (dark mornings): the old cabin-based lead."""
    h, m = (int(x) for x in leave_at.split(":"))
    now = datetime.now(TZ)
    leave = now.replace(hour=h, minute=m, second=0, microsecond=0)
    w = await weather(session, place)
    if is_daylight(w, leave):
        lead = DAYLIGHT_LEAD_MIN
        why = "daylight"
    else:
        lead = base_lead_minutes(w["temp"])
        why = f"before sunrise+{DAYLIGHT_AFTER_SUNRISE_MIN}min (sunrise {w['sunrise']:%H:%M})" if w.get("sunrise") else "no sunrise data"
    start = leave - timedelta(minutes=lead)
    print(f"Leaving at {leave:%H:%M}: {why} -> lead {lead} min -> start {start:%H:%M}")
    wait_s = (start - now).total_seconds()
    if wait_s > 0:
        await asyncio.sleep(wait_s)


async def main() -> None:
    mode = os.environ.get("MODE", "auto").strip() or "auto"
    place = os.environ.get("PLACE", "home").strip() or "home"
    scheduled = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    now = datetime.now(TZ)
    print(f"Mode: {mode} | place: {place} | time: {now:%a %Y-%m-%d %H:%M} Boston")
    if scheduled:
        minutes = now.hour * 60 + now.minute
        if not (3 * 60 + 15 <= minutes <= 5 * 60 + 50):
            print("Scheduled run outside the 3:15-5:50 AM Boston window (daylight-saving twin) - skipping.")
            return
        if holiday_name(now.date()):
            print(f"Holiday ({holiday_name(now.date())}) - no warm-up today.")
            return
        if already_ran("morning", now.date()):
            print("Morning warm-up already handled today - skipping duplicate run.")
            return
        mark_ran("morning", now.date())

    async with aiohttp.ClientSession() as session:
        if mode == "dry-run":
            w = await weather(session, place)
            plan = decide(w, now.hour, now)
            print("Plan:", plan, "| lead at this temp:", base_lead_minutes(w["temp"]), "min (before tuning)")
            return

        api = await make_client(session)
        vin = await find_vin(api)
        car = api.vehicles.createSigned(vin)

        if mode == "battery":
            await wake(api, session, vin)
            print(await car_state(api, session, vin))
            return
        if mode == "off":
            # Turn climate off; no point waking a sleeping car (climate is already off then).
            await send(api, session, vin, "handshake", car.handshakeInfotainment)
            await send(api, session, vin, "climate stop", car.auto_conditioning_stop)
            print("Climate off.")
            return
        if scheduled:
            await scheduled_morning(api, car, session, vin, now)
            return
        if mode == "test":
            plan = {"temp_f": 70, "seat": OFF, "wheel": 0, "defrost_s": 0}
        else:
            leave_at = os.environ.get("LEAVE_AT", "").strip()
            if leave_at:
                await wait_for_departure(session, place, leave_at)
            now = datetime.now(TZ)
            plan = decide(await weather(session, place), now.hour, now)
            if plan is None:
                print("Warm enough outside - nothing to do.")
                return
        await warm_up(api, car, session, vin, plan)
        print("Done.")


if __name__ == "__main__":
    asyncio.run(main())
