"""Shared helpers: Tesla client setup and refresh-token rotation.

Secrets come from environment variables that GitHub Actions fills from
repository secrets. Nothing secret is ever printed.
"""
import os
import subprocess
import sys

import aiohttp
from tesla_fleet_api import TeslaFleetOAuth

REGION = "na"
PRIVATE_KEY_PATH = "/tmp/tesla_private_key.pem"


def env(name: str, required: bool = True) -> str:
    value = os.environ.get(name, "").strip()
    if required and not value:
        sys.exit(f"Missing required setting: {name}")
    return value


def set_repo_secret(name: str, value: str) -> None:
    """Save a value as a GitHub Actions secret (needs GH_TOKEN with secrets:write)."""
    repo = env("GITHUB_REPOSITORY")
    subprocess.run(
        ["gh", "secret", "set", name, "--repo", repo],
        input=value.encode(),
        check=True,
        stdout=subprocess.DEVNULL,
    )


def write_private_key() -> None:
    pem = env("TESLA_PRIVATE_KEY")
    fd = os.open(PRIVATE_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(pem if pem.endswith("\n") else pem + "\n")


async def make_client(session: aiohttp.ClientSession) -> TeslaFleetOAuth:
    """Return a logged-in client. Rotates and re-saves the refresh token."""
    api = TeslaFleetOAuth(
        session=session,
        region=REGION,
        client_id=env("TESLA_CLIENT_ID"),
        client_secret=env("TESLA_CLIENT_SECRET"),
        refresh_token=env("TESLA_REFRESH_TOKEN"),
    )
    old = api.refresh_token
    await api.refresh_access_token()
    # Tesla issues a new refresh token on each refresh; keep the newest one.
    if api.refresh_token and api.refresh_token != old:
        set_repo_secret("TESLA_REFRESH_TOKEN", api.refresh_token)
    if os.environ.get("TESLA_PRIVATE_KEY"):
        write_private_key()
        await api.get_private_key(PRIVATE_KEY_PATH)
    return api


async def find_vin(api: TeslaFleetOAuth) -> str:
    vin = os.environ.get("TESLA_VIN", "").strip()
    if vin:
        return vin
    products = await api.products()
    for item in products.get("response", []):
        if item.get("vin"):
            return item["vin"]
    sys.exit("No vehicle found on this Tesla account.")
