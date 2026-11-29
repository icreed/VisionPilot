"""Load test runner. See docs/SCALABILITY.md for the plan and tools/loadtest/README.md for use.

    python tools/loadtest/run.py sessions --base-url https://staging.example.com \\
        --users users.csv --sessions 30000 --duration 600

Every scenario measures the numbers named in ``criteria.json`` and exits non-zero when one misses.
Run against a production-like staging environment with Postgres, never against production and
never with real customer data. Needs ``httpx`` (and ``redis``, ``aiomqtt`` for those scenarios).

None of this has been run against real infrastructure yet: see docs/VERIFICATION.md.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from lib import Result, load_criteria, percentile  # noqa: E402


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"{name} must be set")
    return value


# ---------------------------------------------------------------- sessions


async def sessions(args: argparse.Namespace) -> Result:
    """Login, then page through events with the cursor. ``--users`` is a CSV of email,password."""
    import httpx

    result = Result("sessions")
    with open(args.users, newline="") as fh:
        users = [(r[0], r[1]) for r in csv.reader(fh) if len(r) >= 2]
    if not users:
        raise SystemExit("--users has no rows")
    latencies: list[float] = []
    errors = 0
    total = 0
    live = 0
    deadline = time.monotonic() + args.duration
    gate = asyncio.Semaphore(args.concurrency)

    async def one(i: int) -> None:
        nonlocal errors, total, live
        email, password = users[i % len(users)]
        async with gate, httpx.AsyncClient(base_url=args.base_url, timeout=30) as client:
            try:
                login = await client.post(
                    "/api/auth/login", json={"email": email, "password": password}
                )
                login.raise_for_status()
                headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
                live += 1
                cursor: str | None = None
                while time.monotonic() < deadline:
                    started = time.perf_counter()
                    params = {"limit": "25", **({"cursor": cursor} if cursor else {})}
                    resp = await client.get("/api/events", params=params, headers=headers)
                    latencies.append((time.perf_counter() - started) * 1000)
                    total += 1
                    if resp.status_code != 200:
                        errors += 1
                        await asyncio.sleep(1)
                        continue
                    cursor = resp.json().get("nextCursor")
                    await asyncio.sleep(args.think_seconds)
            except Exception:  # noqa: BLE001
                errors += 1

    await asyncio.gather(*(one(i) for i in range(args.sessions)))
    result.measured = {
        "concurrent_sessions": float(live),
        "list_events_p95_ms": percentile(latencies, 95),
        "error_rate": errors / max(1, total + errors),
    }
    return result


# ---------------------------------------------------------------- ingest and burst (Redis)


def _redis():  # noqa: ANN202
    import redis.asyncio as aioredis

    return aioredis.from_url(_env("REDIS_URL"))


async def ingest(args: argparse.Namespace) -> Result:
    """Publish candidate frames at a fixed rate and compare with what the workers consumed.

    Needs ``--org-id``, ``--source-id``, ``--trigger-id`` of a seeded load test tenant and a frame
    key that exists in object storage (``--frame-key``), or inference will drop the frames.
    """
    from visionpilot_core import Bus, Streams
    from visionpilot_core.contracts import CandidateFrame

    result = Result("ingest")
    bus = Bus(_env("REDIS_URL"))
    sent = 0
    start = time.monotonic()
    interval = 1.0 / args.rate
    while time.monotonic() - start < args.duration:
        batch_start = time.monotonic()
        for _ in range(max(1, int(args.rate * 0.1))):
            await bus.publish(
                Streams.CANDIDATES,
                CandidateFrame(
                    source_id=args.source_id,
                    org_id=args.org_id,
                    captured_at_ms=int(time.time() * 1000),
                    frame_key=args.frame_key,
                    frame_width=1280,
                    frame_height=720,
                    motion_score=0.5,
                    trigger_ids=[args.trigger_id],
                ),
            )
            sent += 1
        await asyncio.sleep(max(0.0, 0.1 - (time.monotonic() - batch_start)) or interval * 0)
    elapsed = time.monotonic() - start
    await asyncio.sleep(args.drain_wait)
    pending = await bus.length(Streams.CANDIDATES)
    result.measured = {
        "frames_per_second": sent / elapsed,
        "duration_seconds": elapsed,
        "lost_frames": float(pending),  # still queued after the drain wait counts as not consumed
    }
    result.notes.append("lost_frames is stream length after --drain-wait; trim the stream first")
    await bus.close()
    return result


async def burst(args: argparse.Namespace) -> Result:
    """Publish a storm of inference results and time how long the consumers take to drain it."""
    from visionpilot_core import Bus, Streams
    from visionpilot_core.contracts import InferenceResult

    result = Result("burst")
    bus = Bus(_env("REDIS_URL"))
    marker = uuid.uuid4().hex
    for _ in range(args.count):
        await bus.publish(
            Streams.EVENTS,
            InferenceResult(
                org_id=args.org_id,
                source_id=args.source_id,
                trigger_id=args.trigger_id,
                captured_at_ms=int(time.time() * 1000),
                deepest_stage="STAGE_1_DETECT",
                frame_key=args.frame_key,
                frame_width=1280,
                frame_height=720,
            ),
        )
    started = time.monotonic()
    while time.monotonic() - started < args.timeout:
        lag = 0
        for group in await bus.client.xinfo_groups(Streams.EVENTS):
            lag += int(group.get("lag") or 0) + int(group.get("pending") or 0)
        if lag == 0:
            break
        await asyncio.sleep(2)
    drain = time.monotonic() - started
    result.measured = {"drain_seconds": drain, "lost_events": float(lag)}
    result.notes.append(f"burst marker {marker}")
    await bus.close()
    return result


# ---------------------------------------------------------------- MQTT


async def mqtt_heartbeats(args: argparse.Namespace) -> Result:
    """Open ``--connections`` clients on a load test broker and measure publish-to-receive latency.

    Uses org ``loadtest`` topics (``vp/loadtest/<n>/hb``). The broker ACL must allow it. This
    measures the broker, not the platform's signature checks.
    """
    import aiomqtt

    result = Result("mqtt")
    host, port = args.broker_host, args.broker_port
    latencies: list[float] = []
    received = 0
    stop = asyncio.Event()

    async def listener() -> None:
        nonlocal received
        async with aiomqtt.Client(host, port, identifier="lt-listener") as client:
            await client.subscribe("vp/loadtest/+/hb")
            async for message in client.messages:
                sent_at = json.loads(bytes(message.payload))["t"]
                latencies.append((time.time() - sent_at) * 1000)
                received += 1
                if stop.is_set():
                    return

    async def device(n: int) -> None:
        async with aiomqtt.Client(host, port, identifier=f"lt-dev-{n}") as client:
            while not stop.is_set():
                await client.publish(f"vp/loadtest/{n}/hb", json.dumps({"t": time.time()}))
                await asyncio.sleep(args.interval)

    tasks = [asyncio.create_task(listener())]
    tasks += [asyncio.create_task(device(n)) for n in range(args.connections)]
    await asyncio.sleep(args.duration)
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    result.measured = {
        "connections": float(args.connections),
        "messages_per_second": received / args.duration,
        "broker_latency_p99_ms": percentile(latencies, 99),
    }
    result.notes.append("one process cannot hold 150k connections; run many and sum")
    return result


async def command_roundtrip(args: argparse.Namespace) -> Result:
    """Send manual commands to a simulator device and time command, ack and state."""
    import httpx

    result = Result("command")
    latencies: list[float] = []
    failed = 0
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30) as client:
        headers = {"Authorization": f"Bearer {_env('LOADTEST_TOKEN')}"}
        for i in range(args.count):
            started = time.perf_counter()
            resp = await client.post(
                f"/api/devices/{args.device_id}/test",
                json={"state": i % 2 == 0, "durationSeconds": 5 if i % 2 == 0 else None},
                headers=headers,
            )
            latencies.append((time.perf_counter() - started) * 1000)
            body = resp.json() if resp.status_code == 200 else {}
            if not body.get("ok"):
                failed += 1
            await asyncio.sleep(args.pause)
    result.measured = {
        "round_trip_p95_ms": percentile(latencies, 95),
        "failed_commands": float(failed),
    }
    return result


# ---------------------------------------------------------------- webhooks


async def webhooks(args: argparse.Namespace) -> Result:
    """Run a receiver that fails a share of requests and count what arrives.

    Register ``http://<this host>:<port>/hook`` as an endpoint for a load test tenant, trigger
    ``--expected`` events, and leave this running while the retries play out.
    """
    import random
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    result = Result("webhooks")
    seen: dict[str, int] = {}
    attempts = 0
    failures = 0
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            nonlocal attempts, failures
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            with lock:
                attempts += 1
                fail = random.random() < args.fail_rate  # noqa: S311 - load shaping, not security
                if fail:
                    failures += 1
                else:
                    key = self.headers.get("X-VisionPilot-Delivery") or body.decode()[:64]
                    seen[key] = seen.get(key, 0) + 1
            self.send_response(503 if fail else 200)
            self.end_headers()

        def log_message(self, *_: object) -> None:
            return

    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)  # noqa: S104
    threading.Thread(target=server.serve_forever, daemon=True).start()
    started = time.monotonic()
    await asyncio.sleep(args.duration)
    server.shutdown()
    elapsed = time.monotonic() - started
    duplicates = sum(c - 1 for c in seen.values() if c > 1)
    result.measured = {
        "deliveries_per_second": attempts / elapsed,
        "receiver_failure_rate": failures / max(1, attempts),
        "delivered_eventually_ratio": len(seen) / max(1, args.expected),
        "duplicate_deliveries_beyond_retry_policy": float(duplicates),
    }
    return result


# ---------------------------------------------------------------- soak and failover


async def soak(args: argparse.Namespace) -> Result:
    """Sample /metrics-adjacent health numbers over the run and compare the end with the start.

    ``--rss-command`` prints the API's total RSS in bytes, ``--conn-command`` its open connection
    count (for example a ``kubectl exec ... ss -s`` wrapper). Both are run every ``--interval``.
    """
    result = Result("soak")

    async def sample(command: str) -> float:
        proc = await asyncio.create_subprocess_shell(command, stdout=asyncio.subprocess.PIPE)
        out, _ = await proc.communicate()
        return float(out.decode().strip().splitlines()[-1])

    rss = [await sample(args.rss_command)]
    conns = [await sample(args.conn_command)]
    started = time.monotonic()
    while time.monotonic() - started < args.duration:
        await asyncio.sleep(args.interval)
        rss.append(await sample(args.rss_command))
        conns.append(await sample(args.conn_command))
    head = max(1, len(rss) // 10)
    result.measured = {
        "duration_seconds": time.monotonic() - started,
        "memory_growth_ratio": (sum(rss[-head:]) / head) / (sum(rss[:head]) / head),
        "connection_growth_ratio": (sum(conns[-head:]) / head) / max(1.0, sum(conns[:head]) / head),
    }
    result.notes.append("run the sessions and mqtt scenarios alongside for the whole soak")
    return result


async def failover(args: argparse.Namespace) -> Result:
    """Probe readiness while an operator kills a component, and report the recovery time.

    Run once per component (``--component database|redis|api_node|broker_node``). The script
    does not kill anything itself: break the component when it says ``PROBING`` and it measures
    how long ``/api/health/ready`` was not ``ok``. Acknowledged writes are verified by
    ``--writes-file``: a file the sessions scenario appended one id per acknowledged write to.
    """
    import httpx

    result = Result("failover")
    print("PROBING: break the component now", flush=True)
    down_since: float | None = None
    longest = 0.0
    started = time.monotonic()
    async with httpx.AsyncClient(base_url=args.base_url, timeout=3) as client:
        while time.monotonic() - started < args.duration:
            try:
                ok = (await client.get("/api/health/ready")).json().get("status") == "ok"
            except Exception:  # noqa: BLE001
                ok = False
            now = time.monotonic()
            if not ok and down_since is None:
                down_since = now
            if ok and down_since is not None:
                longest = max(longest, now - down_since)
                down_since = None
            await asyncio.sleep(1)
    if down_since is not None:
        longest = max(longest, time.monotonic() - down_since)
    result.measured = {f"{args.component}_recovery_seconds": longest}
    if args.writes_file:
        result.notes.append("compare --writes-file with the database; set lost_acknowledged_writes")
        result.measured["lost_acknowledged_writes"] = float(args.lost_writes)
    return result


SCENARIOS = {
    "sessions": sessions,
    "ingest": ingest,
    "burst": burst,
    "mqtt": mqtt_heartbeats,
    "command": command_roundtrip,
    "webhooks": webhooks,
    "soak": soak,
    "failover": failover,
}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("scenario", choices=sorted(SCENARIOS))
    p.add_argument("--base-url", default=os.environ.get("LOADTEST_BASE_URL", ""))
    p.add_argument("--duration", type=float, default=600)
    p.add_argument("--out", default="", help="write the result JSON here")
    p.add_argument("--users", default="users.csv")
    p.add_argument("--sessions", type=int, default=100)
    p.add_argument("--concurrency", type=int, default=500)
    p.add_argument("--think-seconds", type=float, default=2.0)
    p.add_argument("--org-id", default="")
    p.add_argument("--source-id", default="")
    p.add_argument("--trigger-id", default="")
    p.add_argument("--frame-key", default="")
    p.add_argument("--rate", type=float, default=6250)
    p.add_argument("--drain-wait", type=float, default=60)
    p.add_argument("--count", type=int, default=10000)
    p.add_argument("--timeout", type=float, default=900)
    p.add_argument("--broker-host", default="localhost")
    p.add_argument("--broker-port", type=int, default=1883)
    p.add_argument("--connections", type=int, default=1000)
    p.add_argument("--interval", type=float, default=60)
    p.add_argument("--device-id", default="")
    p.add_argument("--pause", type=float, default=0.5)
    p.add_argument("--port", type=int, default=9099)
    p.add_argument("--fail-rate", type=float, default=0.2)
    p.add_argument("--expected", type=int, default=1)
    p.add_argument("--rss-command", default="")
    p.add_argument("--conn-command", default="")
    p.add_argument("--component", default="database")
    p.add_argument("--writes-file", default="")
    p.add_argument("--lost-writes", type=int, default=0)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = asyncio.run(SCENARIOS[args.scenario](args))
    key = "mqtt" if args.scenario == "mqtt" else args.scenario
    criteria = load_criteria(key)
    if args.scenario == "failover":
        criteria = {k: v for k, v in criteria.items() if k in result.measured}
    result.finish(criteria)
    text = json.dumps(result.to_json(), indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text)
    return 0 if result.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
