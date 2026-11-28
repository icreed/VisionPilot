"""CLI: ``visionpilot-connector claim <token>`` once, then ``visionpilot-connector run``."""

from __future__ import annotations

import asyncio
import logging
import sys

from visionpilot_core import connector as proto

from .agent import Agent
from .cloud import CloudClient, CloudError, claim
from .config import Settings, load_credential, save_credential
from .state_queue import StateQueue


async def _claim(settings: Settings, token: str) -> int:
    try:
        credential = await claim(settings.API_URL, token)
    except CloudError as exc:
        print(f"claim failed: {exc}", file=sys.stderr)
        return 1
    save_credential(settings, credential)
    print(f"connector {credential.connector_id} registered")
    return 0


async def _run(settings: Settings) -> int:
    credential = load_credential(settings)
    cloud = CloudClient(settings.API_URL, credential)
    capabilities: list[proto.Capability] = ["rtsp_relay"]
    agent = Agent(cloud, StateQueue(settings.STATE_QUEUE_MAX), capabilities)
    stop = asyncio.Event()
    try:
        await agent.run(stop)
    finally:
        await cloud.aclose()
    return 0


def run(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    args = argv if argv is not None else sys.argv[1:]
    settings = Settings()
    if len(args) == 2 and args[0] == "claim":
        raise SystemExit(asyncio.run(_claim(settings, args[1])))
    if args == ["run"]:
        raise SystemExit(asyncio.run(_run(settings)))
    print("usage: visionpilot-connector claim <token> | run", file=sys.stderr)
    raise SystemExit(2)
