"""WS2B live evaluation: real LLM calls against the goldens and Night 0.

Run from the repo root with the venv active and .env filled in:

    python -m tests.compiler.ws2b_live_eval                      # all goldens, rulesets of 4 rules
    python -m tests.compiler.ws2b_live_eval --provider gemini    # force one provider
    python -m tests.compiler.ws2b_live_eval --batch 1            # one rule per call (slower)
    python -m tests.compiler.ws2b_live_eval --only b-003 b-021   # a few goldens
    python -m tests.compiler.ws2b_live_eval --night0             # Night 0 end to end through the engine
    python -m tests.compiler.ws2b_live_eval --repeat 2           # check answers are stable

It prints every failure as expected vs got, then accuracy and latency. A JSON report
is written to .pytest_cache/ws2b_last_report.json (git-ignored; it has no keys).

This file also holds the helpers the unit tests and the Swagger playground use:
canonical() for comparing conditions, adapter_compile_ruleset() (a TEST-ONLY stand-in
for WS2C's compile_ruleset so the engine can run on real LLM output before WS2C merges),
and replay_night().
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
GOLDENS_DIR = Path(__file__).resolve().parent / "goldens"
NIGHT0 = ROOT / "tests" / "nights" / "Night_0.json"
REPORT = ROOT / ".pytest_cache" / "ws2b_last_report.json"  # .pytest_cache/ is git-ignored

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from compiler import llm  # noqa: E402

PROVIDERS = ("gemini",)


def load_env(path: str) -> None:
    """Read .env (comments and CRLF allowed); real environment variables win."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k and " " not in k:
                    os.environ.setdefault(k, v.strip().strip('"').strip("'"))
    except OSError:
        pass


def describe_config() -> dict[str, Any]:
    """Safe summary (never the keys)."""
    return {"models": llm._models(), "keys": len(llm._api_keys()), "base_url": llm._base_url()}


# ---------------------------------------------------------------------------
# Comparing conditions by meaning
# ---------------------------------------------------------------------------

def _canon(cond: Any) -> Any:
    """Canonical form: unknown.* facts merged, single-child and same-kind groups flattened,
    children of all/any sorted. These changes never change what the engine decides."""
    if not isinstance(cond, dict):
        return cond
    if "fact" in cond:
        fact = cond.get("fact")
        if isinstance(fact, str) and fact.startswith("unknown."):
            fact = "unknown.*"  # the engine treats every unknown.* as missing
        return {"fact": fact, "op": cond.get("op"), "value": cond.get("value")}
    if len(cond) == 1:
        (k, v), = cond.items()
        if k in ("all", "any") and isinstance(v, list):
            kids = []
            for c in (_canon(x) for x in v):
                if isinstance(c, dict) and set(c) == {k}:
                    kids.extend(c[k])  # all inside all == one all
                else:
                    kids.append(c)
            if len(kids) == 1:
                return kids[0]
            return {k: sorted(kids, key=lambda c: json.dumps(c, sort_keys=True, ensure_ascii=False))}
        if k == "not":
            return {"not": _canon(v)}
    return cond


def canonical(cond: Any) -> str:
    """Type-exact canonical JSON (true and 1 stay different, unlike Python ==)."""
    return json.dumps(_canon(cond), sort_keys=True, ensure_ascii=False)


def same_json(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True, ensure_ascii=False) == json.dumps(b, sort_keys=True, ensure_ascii=False)


def rules_json(user_message: str) -> list[dict[str, Any]]:
    """The rule list inside a user message built by compiler.prompt.build_user_message."""
    body = user_message.split("RULES (JSON):\n", 1)[1]
    body = body.split("\n\nYOUR PREVIOUS ANSWER", 1)[0]
    return json.loads(body)


def load_goldens(names: list[str] | None = None) -> list[dict[str, Any]]:
    files = sorted(GOLDENS_DIR.glob("*.json")) if not names else [GOLDENS_DIR / n for n in names]
    out: list[dict[str, Any]] = []
    for f in files:
        for g in json.loads(f.read_text(encoding="utf-8")):
            g = dict(g)
            g["_file"] = f.name
            out.append(g)
    return out


def judge(golden: dict[str, Any], got: dict[str, Any] | None) -> list[str]:
    """Empty list = pass. Otherwise human-readable differences."""
    if got is None:
        return ["no rule returned"]
    problems = []
    if canonical(got.get("when")) != canonical(golden["expected_when"]):
        problems.append("when")
    if not same_json(got.get("then"), golden["expected_then"]):
        problems.append("then")
    if not same_json(got.get("stop"), golden["expected_stop"]):
        problems.append("stop")
    return problems


async def eval_goldens(goldens: list[dict[str, Any]], provider: str | None, batch: int,
                       budget_s: float) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    latencies: list[float] = []
    calls = 0
    for i in range(0, len(goldens), max(1, batch)):
        chunk = goldens[i:i + max(1, batch)]
        items = [{"id": g["id"], "text": g["text"]} for g in chunk]
        res = await llm.llm_compile(items, budget_s, provider=provider)
        calls += 1
        latencies.append(res["latency_s"])
        for g in chunk:
            got = res["rules"].get(g["id"])
            problems = judge(g, got)
            results.append({"id": g["id"], "file": g["_file"], "pass": not problems, "problems": problems,
                            "provider": res["provider"], "errors": res["errors"],
                            "text": g["text"], "expected": {"when": g["expected_when"], "then": g["expected_then"],
                                                           "stop": g["expected_stop"]},
                            "got": got})
    passed = sum(r["pass"] for r in results)
    return {
        "passed": passed, "total": len(results), "calls": calls,
        "avg_latency_s": round(statistics.mean(latencies), 2) if latencies else None,
        "max_latency_s": round(max(latencies), 2) if latencies else None,
        "results": results,
    }


# ---------------------------------------------------------------------------
# TEST-ONLY adapter: lets the engine run on real LLM output before WS2C merges.
# WS2C's real compile_ruleset adds the cache, the regex outcome parser and the validator.
# ---------------------------------------------------------------------------

async def adapter_compile_ruleset(ruleset: dict[str, Any], budget_s: float = 5.0) -> dict[str, Any]:
    rules_in = ruleset.get("rules", []) if isinstance(ruleset, dict) else []
    enabled = [r for r in rules_in if isinstance(r, dict) and r.get("enabled", True)]
    res = await llm.llm_compile([{"id": r["id"], "text": r["text"]} for r in enabled], budget_s)
    out, warnings = [], list(res["errors"])
    for r in rules_in:
        if not isinstance(r, dict):
            continue
        if not r.get("enabled", True):
            out.append({"id": r["id"], "priority": r["priority"], "enabled": False, "when": {"all": []},
                        "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}, "stop": False})
            continue
        got = res["rules"].get(str(r["id"]))
        if not got:
            warnings.append(f"rule {r['id']} not compiled")
            continue
        then = got.get("then") if isinstance(got.get("then"), dict) else {}
        out.append({"id": r["id"], "priority": r["priority"], "enabled": True, "when": got["when"],
                    "then": {"decision": then.get("decision", "APPROVE"), "reason": then.get("reason", "NONE"),
                             "freeze": bool(then.get("freeze", False))},
                    "stop": bool(got.get("stop", False))})
    return {"ok": len(out) == len(rules_in),
            "compiled": {"version": ruleset.get("version", ""), "default": copy.deepcopy(ruleset.get("default")),
                         "rules": out},
            "warnings": warnings}


GRADED = ("decision", "reason_codes", "matched_rules", "actions", "balance_after")


def compare_delivery(status: int, body: Any, expected: dict[str, Any]) -> list[str]:
    diffs = []
    if status != expected["status"]:
        diffs.append(f"status: expected {expected['status']}, got {status}")
    exp = expected.get("body") or {}
    if not isinstance(body, dict):
        return diffs + [f"body is not an object: {body!r}"]
    if "error" in exp:
        if body.get("error") != exp["error"]:
            diffs.append(f"error: expected {exp['error']}, got {body.get('error')}")
        return diffs
    for f in GRADED:
        if f in exp and not same_json(body.get(f), exp[f]):
            diffs.append(f"{f}: expected {exp[f]!r}, got {body.get(f)!r}")
    for k, v in (exp.get("facts") or {}).items():
        got = (body.get("facts") or {}).get(k, "<absent>")
        if not same_json(got, v):
            diffs.append(f"facts.{k}: expected {v!r}, got {got!r}")
    return diffs


async def replay_night(path: Path = NIGHT0, use_llm: bool = True) -> dict[str, Any]:
    """Replay a night file through the real engine in-process (no server needed)."""
    import httpx

    from app import rules_loader
    from app.main import create_app

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    orig = rules_loader.get_compiler
    if use_llm:
        rules_loader.get_compiler = lambda: adapter_compile_ruleset  # type: ignore[assignment]
    sid_suffix = f"-ws2b-{int(time.time() * 1000)}"
    report: list[dict[str, Any]] = []
    try:
        app = create_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=10) as client:
            deliveries = data["deliveries"]
            orders = [w.get("order") for w in data.get("waves", [])]
            i = 0
            while i < len(deliveries):
                d = deliveries[i]
                if d.get("wave") in ("ooo", "rush"):
                    block, group = d.get("block"), []
                    while i < len(deliveries) and deliveries[i].get("wave") == d.get("wave") \
                            and deliveries[i].get("block") == block:
                        group.append(deliveries[i])
                        i += 1
                    by_seq = {g["event"]["seq"]: g for g in group}
                    order = orders[block] if isinstance(block, int) and block < len(orders) and orders[block] \
                        else [g["event"]["seq"] for g in group]

                    async def send(ev: dict[str, Any], delay: float) -> httpx.Response:
                        await asyncio.sleep(delay)
                        return await client.post("/decide", json=ev)

                    evs = []
                    for s in order:
                        ev = copy.deepcopy(by_seq[s]["event"])
                        ev["session_id"] = str(ev["session_id"]) + sid_suffix
                        evs.append(ev)
                    step = 0.05 if d.get("wave") == "ooo" else 0.0
                    resps = await asyncio.gather(*(send(ev, k * step) for k, ev in enumerate(evs)))
                    for s, r in zip(order, resps):
                        report.append({"seq": s, "diffs": compare_delivery(r.status_code, r.json(), by_seq[s])})
                    continue
                if d.get("wave") == "lost":
                    i += 1
                    continue
                ev = copy.deepcopy(d["event"])
                if isinstance(ev, dict) and "session_id" in ev:
                    ev["session_id"] = str(ev["session_id"]) + sid_suffix
                r = await client.post("/decide", json=ev)
                report.append({"seq": d["event"].get("seq"), "diffs": compare_delivery(r.status_code, r.json(), d)})
                i += 1
    finally:
        rules_loader.get_compiler = orig  # type: ignore[assignment]
    return {"night": data.get("night"), "passed": sum(not r["diffs"] for r in report), "total": len(report),
            "deliveries": report}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_report(rep: dict[str, Any], provider_note: str) -> None:
    for r in rep["results"]:
        if r["pass"]:
            continue
        print(f"\nFAIL {r['id']} ({', '.join(r['problems'])})  provider={r['provider']}")
        print(f"  text:     {r['text']}")
        print(f"  expected: {json.dumps(r['expected'], ensure_ascii=False)}")
        print(f"  got:      {json.dumps(r['got'], ensure_ascii=False)}")
        if r["errors"]:
            print(f"  errors:   {r['errors']}")
    print(f"\n== {provider_note}: {rep['passed']}/{rep['total']} goldens passed "
          f"({100 * rep['passed'] / max(1, rep['total']):.1f}%), {rep['calls']} calls, "
          f"avg {rep['avg_latency_s']} s, worst {rep['max_latency_s']} s")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--provider", choices=PROVIDERS, default=None)
    ap.add_argument("--batch", type=int, default=4, help="rules per LLM call (a ruleset usually has 1-6)")
    ap.add_argument("--budget", type=float, default=5.0)
    ap.add_argument("--only", nargs="*", default=None, help="golden ids to run")
    ap.add_argument("--files", nargs="*", default=None, help="goldens files (default: all in goldens/)")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--night0", action="store_true", help="replay Night 0 through the engine with the real LLM")
    args = ap.parse_args()

    os.chdir(ROOT)
    load_env(str(ROOT / ".env"))
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
    print("config:", json.dumps(describe_config()))

    if args.night0:
        rep = asyncio.run(replay_night(NIGHT0, use_llm=True))
        for d in rep["deliveries"]:
            print(f"seq {d['seq']}: {'OK' if not d['diffs'] else 'FAIL ' + '; '.join(d['diffs'])}")
        print(f"== Night 0 with real LLM: {rep['passed']}/{rep['total']} deliveries correct")
        return

    goldens = load_goldens(args.files)
    if args.only:
        goldens = [g for g in goldens if g["id"] in set(args.only)]
    all_reports = []
    for k in range(args.repeat):
        rep = asyncio.run(eval_goldens(goldens, args.provider, args.batch, args.budget))
        _print_report(rep, f"run {k + 1} provider={args.provider or 'auto'}")
        all_reports.append(rep)
    if args.repeat > 1:
        flips = [g["id"] for idx, g in enumerate(goldens)
                 if len({json.dumps(r["results"][idx]["got"], sort_keys=True) for r in all_reports}) > 1]
        print(f"== unstable answers across runs: {flips or 'none'}")
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(json.dumps(all_reports, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"report written to {REPORT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
