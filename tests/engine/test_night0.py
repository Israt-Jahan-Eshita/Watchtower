"""End-to-end replay test for tests/nights/Night_0.json (including OOO wave [4, 3])."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.main import create_app

NIGHT_0_PATH = Path(__file__).resolve().parent.parent / "nights" / "Night_0.json"


def _assert_delivery_matches(got_status: int, got_body: dict[str, Any], expected: dict[str, Any]) -> None:
    exp_status = expected["status"]
    exp_body = expected["body"]
    seq = expected["event"]["seq"]

    assert got_status == exp_status, f"seq {seq}: expected status {exp_status}, got {got_status} ({got_body})"
    for field in ("decision", "reason_codes", "matched_rules", "actions", "balance_after"):
        if field in exp_body:
            assert got_body.get(field) == exp_body[field], (
                f"seq {seq} field {field}: expected {exp_body[field]!r}, got {got_body.get(field)!r}"
            )
    if "facts" in exp_body:
        assert got_body.get("facts") == exp_body["facts"], (
            f"seq {seq} facts: expected {exp_body['facts']!r}, got {got_body.get('facts')!r}"
        )
    if "explanation" in exp_body:
        assert isinstance(got_body.get("explanation"), str) and len(got_body["explanation"]) > 0


@pytest.mark.asyncio
async def test_night0_replay_with_ooo_wave() -> None:
    data = json.loads(NIGHT_0_PATH.read_text(encoding="utf-8"))
    deliveries: list[dict[str, Any]] = data["deliveries"]
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Check /health first
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        idx = 0
        while idx < len(deliveries):
            item = deliveries[idx]
            if item.get("wave") == "ooo":
                block_id = item.get("block")
                block_items: list[dict[str, Any]] = []
                while (
                    idx < len(deliveries)
                    and deliveries[idx].get("wave") == "ooo"
                    and deliveries[idx].get("block") == block_id
                ):
                    block_items.append(deliveries[idx])
                    idx += 1

                # Night 0 specifies wave order [4, 3]: send seq 4 first, then seq 3 ~50ms later.
                by_seq = {d["event"]["seq"]: d for d in block_items}
                wave_order = [4, 3] if set(by_seq.keys()) == {3, 4} else [d["event"]["seq"] for d in block_items]

                async def _send_delayed(ev: dict[str, Any], delay_s: float) -> httpx.Response:
                    if delay_s > 0:
                        await asyncio.sleep(delay_s)
                    return await client.post("/decide", json=ev)

                tasks = [
                    asyncio.create_task(_send_delayed(by_seq[s]["event"], i * 0.05))
                    for i, s in enumerate(wave_order)
                ]
                responses = await asyncio.gather(*tasks)
                for s, resp in zip(wave_order, responses):
                    _assert_delivery_matches(resp.status_code, resp.json(), by_seq[s])
            else:
                resp = await client.post("/decide", json=item["event"])
                _assert_delivery_matches(resp.status_code, resp.json(), item)
                idx += 1
