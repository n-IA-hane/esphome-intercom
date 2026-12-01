#!/usr/bin/env python3
"""Run answered SIP calls through HA with caller and callee BYE ownership."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from ha_softphone_matrix import BareSip  # noqa: E402
from ha_voip_lab.auth import lab_token  # noqa: E402
from qualification_paths import lab_path  # noqa: E402
from live_voip_qualification import HaWs, candidate_revision  # noqa: E402


async def runtime_quiescence(base_url: str, token: str) -> dict[str, object]:
    deadline = time.monotonic() + 5
    snapshot: dict = {}
    resources: dict = {}
    async with HaWs(base_url, token) as websocket:
        while time.monotonic() < deadline:
            snapshot = await websocket.softphone_state()
            resources = dict(
                snapshot.get("runtime_resources")
                or (snapshot.get("media_debug") or {}).get("runtime_resources")
                or {}
            )
            if (
                snapshot.get("state") == "idle"
                and int(snapshot.get("active_dialogs") or 0) == 0
                and not snapshot.get("pending_call_ids")
                and resources.get("call_scoped_quiescent") is True
            ):
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError(
                "Home Assistant call resources did not quiesce: "
                + json.dumps(
                    {
                        "state": snapshot.get("state"),
                        "active_dialogs": snapshot.get("active_dialogs"),
                        "pending_call_ids": snapshot.get("pending_call_ids"),
                        "runtime_resources": resources,
                    },
                    sort_keys=True,
                )
            )
    return {
        "state": snapshot.get("state"),
        "active_dialogs": int(snapshot.get("active_dialogs") or 0),
        "call_scoped_quiescent": resources.get("call_scoped_quiescent"),
        "resource_counts": resources.get("resource_counts") or {},
    }


def run_answered_case(
    name: str,
    scenario: Path,
    *,
    target_host: str,
    target_port: int,
    extension: str,
    local_port: int,
    callee_config: Path,
    capture_dir: Path,
    ha_url: str,
    token: str,
) -> dict[str, object]:
    callee = None
    process = None
    started = time.monotonic()
    command = [
        "sipp",
        f"{target_host}:{target_port}",
        "-sf",
        str(scenario),
        "-s",
        extension,
        "-i",
        "127.0.0.1",
        "-p",
        str(local_port),
        "-m",
        "1",
        "-timeout",
        "15s",
        "-trace_msg",
        "-trace_err",
        "-trace_stat",
        "-nostdin",
    ]
    try:
        callee = BareSip(callee_config, headless_audio=True)
        process = subprocess.Popen(
            command,
            cwd=capture_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        state = callee.wait_for_any(("Incoming call", "Call established"), 8)
        if "call established" not in state.lower():
            callee.command("/accept")
            callee.wait_for("Call established", 8)
        if name == "callee_bye":
            time.sleep(0.25)
            callee.hangup()
        output, _ = process.communicate(timeout=12)
        if process.returncode != 0:
            raise RuntimeError(
                f"SIPp failed with {process.returncode}: {output[-2000:]}"
            )
        if name == "callee_bye":
            callee.wait_for("terminate call", 5)
        else:
            callee.wait_for_any(("call closed", "session closed"), 5)
        cleanup = asyncio.run(runtime_quiescence(ha_url, token))
        return {
            "scenario": name,
            "status": "passed",
            "duration_s": round(time.monotonic() - started, 3),
            "cleanup": cleanup,
        }
    finally:
        try:
            if process is not None:
                try:
                    if process.poll() is None:
                        try:
                            process.terminate()
                        finally:
                            try:
                                process.communicate(timeout=3)
                            except subprocess.TimeoutExpired:
                                try:
                                    process.kill()
                                finally:
                                    process.communicate(timeout=3)
                finally:
                    if process.stdout is not None:
                        process.stdout.close()
        finally:
            if callee is not None:
                callee.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=15060)
    parser.add_argument("--extension", default="2502")
    parser.add_argument("--ha-url", default="http://127.0.0.1:18123")
    parser.add_argument(
        "--credentials",
        type=Path,
        default=lab_path("HA_LAB_CREDENTIALS", ".credentials"),
        help="private credentials path, or HA_LAB_CREDENTIALS / HA_LAB_ROOT",
    )
    parser.add_argument(
        "--callee-config",
        type=Path,
        default=lab_path("HA_LAB_CALLEE_CONFIG", "baresip-sink"),
        help="bareSIP sink profile, or HA_LAB_CALLEE_CONFIG / HA_LAB_ROOT",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=ROOT / "test_captures" / "sipp-answered-lab",
    )
    parser.add_argument(
        "--quiescence-only",
        action="store_true",
        help="check that HA has no call-scoped resources and exit",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    token = lab_token(args.ha_url, args.credentials)
    if args.quiescence_only:
        print(json.dumps(asyncio.run(runtime_quiescence(args.ha_url, token))))
        return 0
    cases = (
        ("caller_bye", ROOT / "tests/sipp/answered-local-bye.xml", 16062),
        ("callee_bye", ROOT / "tests/sipp/answered-remote-bye.xml", 16064),
    )
    results: list[dict[str, object]] = []
    failed_case: str | None = None
    for name, scenario, local_port in cases:
        if failed_case is not None:
            results.append({
                "scenario": name,
                "status": "not_run",
                "reason": "previous_case_failed",
                "blocked_by": failed_case,
            })
            print(f"NOT_RUN {name}")
            continue
        try:
            result = run_answered_case(
                name,
                scenario,
                target_host=args.host,
                target_port=args.port,
                extension=args.extension,
                local_port=local_port,
                callee_config=args.callee_config,
                capture_dir=args.out_dir,
                ha_url=args.ha_url,
                token=token,
            )
        except Exception as error:  # noqa: BLE001 - preserve all case evidence.
            result = {"scenario": name, "status": "failed", "error": str(error)}
        results.append(result)
        print(f"{result['status'].upper()} {name}")
        if result["status"] != "passed":
            failed_case = name
    artifact = {
        "schema_version": 2,
        "created_at": datetime.now(UTC).isoformat(),
        "candidate": candidate_revision(),
        "results": results,
        "aborted_after": failed_case,
    }
    (args.out_dir / "summary.json").write_text(
        json.dumps(artifact, indent=2), encoding="utf-8"
    )
    return 1 if any(item["status"] != "passed" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
