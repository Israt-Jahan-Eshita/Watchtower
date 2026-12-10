"""Run every compiler golden against each Gemini model and report accuracy.

Split plan §5/§6 (WS2C): loads every tests/compiler/goldens/*.json and runs
them through the full pipeline (compile_ruleset: outcome parser, LLM,
validator), one model at a time, so GEMINI_MODEL is chosen with data.
Gemini is the only provider, so "per provider" is reported per model.

    python scripts/eval_compiler.py                      # both models, all goldens
    python scripts/eval_compiler.py --model gemini-3.8-flash
    python scripts/eval_compiler.py --file ws2c_goldens.json --batch 5 --pause 4

While a model is measured, the other is switched off (GEMINI_MODEL and
GEMINI_FALLBACK_MODEL both set to it) and the cache is emptied, so every
golden really goes to that model. compiler/ratelimit.py refuses calls over
GEMINI_RPM, so by default the eval waits 2 x 60 / RPM seconds between batches
(a batch can make 2 calls: first try + retry). Override with --pause.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.env_loader import REPO_ROOT, load_env

GOLDENS_DIR = REPO_ROOT / "tests" / "compiler" / "goldens"
DEFAULT_BUDGET_S = 5.0  # CONTRACT.md §1: what the engine passes
DEFAULT_BATCH = 8


# ---------------------------------------------------------------- loading


def golden_files(name: str | None = None) -> list[Path]:
    """All goldens files, or the one named (a bare file name inside GOLDENS_DIR)."""
    if name:
        path = GOLDENS_DIR / Path(name).name  # never read outside the goldens folder
        return [path] if path.is_file() else []
    return sorted(GOLDENS_DIR.glob("*.json"))


def load_goldens(paths: list[Path]) -> list[dict[str, Any]]:
    goldens: list[dict[str, Any]] = []
    for path in paths:
        for item in json.loads(path.read_text(encoding="utf-8")):
            goldens.append({**item, "_file": path.name})
    return goldens


# ------------------------------------------------------------- comparison


UNKNOWN_FACT = "unknown.*"


def canonical_condition(cond: Any) -> Any:
    """Make conditions that mean the same thing compare equal.

    - all/any children are sorted: their order does not change the result.
    - every unknown.<slug> fact becomes "unknown.*": CONTRACT.md §1 says the
      engine treats every unknown.* fact as missing and it is not graded, so
      the slug the LLM picks does not matter.
    in / not_in / contains_any lists keep their order (spec: "every element, in order").
    """
    if isinstance(cond, dict):
        if isinstance(cond.get("fact"), str) and cond["fact"].startswith("unknown."):
            return {**cond, "fact": UNKNOWN_FACT}
        if set(cond) in ({"all"}, {"any"}):
            (kind, children), = cond.items()
            if isinstance(children, list):
                canon = [canonical_condition(c) for c in children]
                return {kind: sorted(canon, key=lambda c: json.dumps(c, sort_keys=True))}
        return {k: canonical_condition(v) for k, v in cond.items()}
    return cond


def _same(a: Any, b: Any) -> bool:
    # json.dumps keeps true and 1 apart (AGENTS.md §4.8), unlike ==.
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def compare(golden: dict[str, Any], rule: dict[str, Any] | None) -> list[str]:
    """Differences between a golden's expectation and a compiled rule ([] = pass)."""
    if rule is None:
        return ["not compiled"]
    problems = []
    if not _same(canonical_condition(rule["when"]), canonical_condition(golden["expected_when"])):
        problems.append(
            "when: got " + json.dumps(rule["when"], ensure_ascii=False)
            + " expected " + json.dumps(golden["expected_when"], ensure_ascii=False)
        )
    expected_then = {"freeze": False, **golden["expected_then"]}
    if not _same(rule["then"], expected_then):
        problems.append(f"then: got {rule['then']} expected {expected_then}")
    if rule["stop"] is not golden["expected_stop"]:
        problems.append(f"stop: got {rule['stop']} expected {golden['expected_stop']}")
    return problems


# ----------------------------------------------------------------- running


async def run_goldens(
    goldens: list[dict[str, Any]],
    batch: int = DEFAULT_BATCH,
    budget_s: float = DEFAULT_BUDGET_S,
    pause_s: float = 0.0,
    use_cache: bool = False,
) -> dict[str, Any]:
    """Compile the goldens in rulesets of `batch` rules with the current env's models."""
    import compiler
    from compiler import cache

    if not use_cache:
        cache.clear()
    results: list[dict[str, Any]] = []
    latencies: list[float] = []
    llm_errors: dict[str, int] = {}  # error text -> how many calls reported it
    for start in range(0, len(goldens), max(1, batch)):
        if start and pause_s:
            await asyncio.sleep(pause_s)
        chunk = goldens[start:start + max(1, batch)]
        ruleset = {
            "version": "EVAL",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [
                {"id": g["id"], "priority": i, "enabled": True, "text": g["text"]}
                for i, g in enumerate(chunk)
            ],
        }
        t0 = time.monotonic()
        out = await compiler.compile_ruleset(ruleset, budget_s)
        latencies.append(time.monotonic() - t0)
        for warning in out["warnings"]:
            if warning.startswith("llm: "):
                llm_errors[warning[5:]] = llm_errors.get(warning[5:], 0) + 1
        by_id = {r["id"]: r for r in out["compiled"]["rules"]}
        for g in chunk:
            problems = compare(g, by_id.get(g["id"]))
            results.append({
                "id": g["id"],
                "file": g["_file"],
                "passed": not problems,
                "problems": problems,
                "text": g["text"],
            })
        if not use_cache:
            cache.clear()
    if not use_cache:
        cache.reset()  # back to the precompiled entries for whoever runs next
    passed = sum(r["passed"] for r in results)
    return {
        "passed": passed,
        "total": len(results),
        "accuracy": round(100.0 * passed / len(results), 1) if results else 0.0,
        "avg_latency_s": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "worst_latency_s": round(max(latencies), 2) if latencies else 0.0,
        "llm_errors": llm_errors,
        "results": results,
    }


async def run_for_model(model: str, goldens: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    """Measure one model alone: the fallback is set to the same model."""
    saved = {k: os.environ.get(k) for k in ("GEMINI_MODEL", "GEMINI_FALLBACK_MODEL")}
    os.environ["GEMINI_MODEL"] = model
    os.environ["GEMINI_FALLBACK_MODEL"] = model
    try:
        report = await run_goldens(goldens, **kwargs)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return {"model": model, **report}


def configured_models() -> list[str]:
    from compiler.llm import _models

    return _models()


# ------------------------------------------------------------------ output


def print_report(reports: list[dict[str, Any]], show_passes: bool = False) -> None:
    print()
    print(f"{'model':<28} {'passed':>9} {'accuracy':>9} {'avg s':>7} {'worst s':>8}")
    for r in reports:
        print(
            f"{r['model']:<28} {r['passed']:>4}/{r['total']:<4} {r['accuracy']:>8}% "
            f"{r['avg_latency_s']:>7} {r['worst_latency_s']:>8}"
        )
    for r in reports:
        failures = [x for x in r["results"] if not x["passed"]]
        print(f"\n== {r['model']}: {len(failures)} failure(s)")
        for error, count in r.get("llm_errors", {}).items():
            print(f"  LLM error x{count}: {error}")
        for x in failures:
            print(f"- {x['id']} ({x['file']}): {x['text'][:90]}")
            for p in x["problems"]:
                print(f"    {p}")
        if show_passes:
            for x in r["results"]:
                if x["passed"]:
                    print(f"  ok {x['id']}")
    if len(reports) > 1:
        best = max(reports, key=lambda r: (r["accuracy"], -r["avg_latency_s"]))
        if best["passed"] == 0:
            print("\nNo model passed any golden: fix the LLM errors above before choosing GEMINI_MODEL.")
        else:
            print(f"\nMost accurate: {best['model']} -> set GEMINI_MODEL={best['model']} in .env")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--model", action="append", help="model to measure (repeatable); default: GEMINI_MODEL and GEMINI_FALLBACK_MODEL")
    parser.add_argument("--file", help="only this goldens file, e.g. ws2c_goldens.json")
    parser.add_argument("--batch", type=int, default=DEFAULT_BATCH, help=f"rules per call (default {DEFAULT_BATCH})")
    parser.add_argument("--budget", type=float, default=DEFAULT_BUDGET_S, help=f"seconds per compile (default {DEFAULT_BUDGET_S})")
    parser.add_argument("--pause", type=float, default=None, help="seconds between batches (default: 2 x 60 / GEMINI_RPM)")
    parser.add_argument("--json", dest="json_out", help="also write the full report to this file")
    parser.add_argument("--show-passes", action="store_true")
    args = parser.parse_args(argv)

    load_env()
    paths = golden_files(args.file)
    if not paths:
        print(f"No goldens found in {GOLDENS_DIR}" + (f" named {args.file}" if args.file else ""))
        return 1
    goldens = load_goldens(paths)
    if not os.environ.get("GEMINI_API_KEY", "").strip():
        print("GEMINI_API_KEY is not set (put it in .env)")
        return 1
    models = args.model or configured_models()
    if args.pause is None:
        from compiler import ratelimit

        ratelimit.reset()  # limits as set in .env
        args.pause = 2 * 60.0 / ratelimit.LIMITER.rpm
    print(f"{len(goldens)} goldens from {', '.join(p.name for p in paths)}; models: {', '.join(models)}")

    reports = []
    for model in models:
        print(f"running {model} ...", flush=True)
        reports.append(asyncio.run(run_for_model(
            model, goldens, batch=args.batch, budget_s=args.budget, pause_s=args.pause,
        )))
    print_report(reports, show_passes=args.show_passes)
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(reports, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
