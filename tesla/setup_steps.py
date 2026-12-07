"""One-time setup steps, run from GitHub Actions.

  python setup_steps.py genkey      make the command-signing key pair
  python setup_steps.py register    register this site with Tesla (partner account)
  python setup_steps.py login-url   print the Tesla sign-in link
  python setup_steps.py exchange    turn the sign-in code into a saved refresh token
  python setup_steps.py status      check the car accepts our key
"""
import asyncio
import os
import sys
from pathlib import Path

import aiohttp
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from tesla_fleet_api import TeslaFleetApi, TeslaFleetOAuth

from common import REGION, env, find_vin, make_client, set_repo_secret

SCOPES = [
    "openid",
    "offline_access",
    "vehicle_device_data",
    "vehicle_cmds",
    "vehicle_location",
]
PUBLIC_KEY_FILE = Path(__file__).resolve().parent.parent / ".well-known/appspecific/com.tesla.3p.public-key.pem"


def domain() -> str:
    owner = env("GITHUB_REPOSITORY_OWNER").lower()
    return f"{owner}.github.io"


def redirect_uri() -> str:
    return f"https://{domain()}/callback.html"


def genkey() -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    set_repo_secret("TESLA_PRIVATE_KEY", private_pem)
    PUBLIC_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    PUBLIC_KEY_FILE.write_text(public_pem)
    print(f"Saved private key as a secret; public key written to {PUBLIC_KEY_FILE.name}")


async def register() -> None:
    async with aiohttp.ClientSession() as session:
        api = TeslaFleetApi(session=session, region=REGION)
        # Partner tokens (client credentials) must not ask for offline_access.
        partner_scopes = [s for s in SCOPES if s != "offline_access"]
        cid, csec = env("TESLA_CLIENT_ID"), env("TESLA_CLIENT_SECRET")
        print(f"Client ID length {len(cid)}, secret length {len(csec)}")
        async with session.post(
            "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token",
            data={
                "grant_type": "client_credentials",
                "client_id": cid,
                "client_secret": csec,
                "audience": "https://fleet-api.prd.na.vn.cloud.tesla.com",
                "scope": " ".join(partner_scopes),
            },
        ) as resp:
            body = await resp.json(content_type=None)
            if not resp.ok:
                sys.exit(f"Tesla token error {resp.status}: {body.get('error')} - {body.get('error_description')}")
            api._access_token = body["access_token"]
        result = await api.partner.register(domain())
        print("Registered domain:", result.get("response", {}).get("domain", domain()))


def login_url() -> None:
    from urllib.parse import urlencode

    url = "https://auth.tesla.com/oauth2/v3/authorize?" + urlencode(
        {
            "response_type": "code",
            "client_id": env("TESLA_CLIENT_ID"),
            "redirect_uri": redirect_uri(),
            "scope": " ".join(SCOPES),
            "state": "setup",
            "prompt_missing_scopes": "true",
        }
    )
    print("Open this link to sign in to Tesla:\n" + url)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(f"### Tesla sign-in link\n\n[Sign in to Tesla]({url})\n")


async def exchange() -> None:
    code = env("TESLA_AUTH_CODE")
    form = {
        "grant_type": "authorization_code",
        "client_id": env("TESLA_CLIENT_ID"),
        "client_secret": env("TESLA_CLIENT_SECRET"),
        "code": code,
        "audience": "https://fleet-api.prd.na.vn.cloud.tesla.com",
        "redirect_uri": redirect_uri(),
    }
    body: dict = {}
    async with aiohttp.ClientSession() as session:
        # The code is issued by auth.tesla.com; try that token endpoint first.
        for url in (
            "https://auth.tesla.com/oauth2/v3/token",
            "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token",
        ):
            async with session.post(url, data=form) as resp:
                body = await resp.json(content_type=None)
            if resp.ok:
                print("Token endpoint used:", url)
                break
            print(f"{url} -> {resp.status}: {body.get('error')} - {body.get('error_description')}")
        else:
            sys.exit("Both Tesla token endpoints refused the code. Get a fresh code and run again right away.")
        token = body.get("refresh_token")
        if not token:
            sys.exit("Tesla returned no refresh token (offline_access scope missing?).")
        set_repo_secret("TESLA_REFRESH_TOKEN", token)
        print("Saved refresh token. Scopes granted:", body.get("scope", "?"))


async def status() -> None:
    async with aiohttp.ClientSession() as session:
        api = await make_client(session)
        vin = await find_vin(api)
        print("Vehicle found (VIN ends in", vin[-4:] + ")")
        car = api.vehicles.createFleet(vin)
        result = await car.fleet_status([vin])
        resp = result.get("response", {})
        paired = vin in resp.get("key_paired_vins", [])
        print("Virtual key paired:", "YES" if paired else "NO")
        if not paired:
            print(f"Pair it: open https://tesla.com/_ak/{domain()} on your phone (Tesla app installed).")


def main() -> None:
    step = sys.argv[1] if len(sys.argv) > 1 else ""
    if step == "genkey":
        genkey()
    elif step == "register":
        asyncio.run(register())
    elif step == "login-url":
        login_url()
    elif step == "exchange":
        asyncio.run(exchange())
    elif step == "status":
        asyncio.run(status())
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
