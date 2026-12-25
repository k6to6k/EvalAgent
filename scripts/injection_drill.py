"""Guarded isolated-injection drill CLI (N4).

Default is a network-free ``--plan``.  ``--execute`` only runs when all gates
in ``config/injection_drill.json`` + environment credentials are open **and**
the shared clock/window check still passes immediately before writing; it
never writes formal corpus/config.  ``--recover`` is cleanup-only: it uses the
same operation token from the private pending file, can run after the original
window closes, and never injects.  Output/evidence never contains tokens.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from openkb_eval.agent_core.agent_settings import load_agent_settings  # noqa: E402
from openkb_eval.evolve.injection_drill import (  # noqa: E402
    build_drill_plan, execute_injection_drill, recover_pending_drill,
)


def _aware_now(value: str) -> datetime:
    """CLI ``--now`` must carry an explicit offset (no naive local-time guesses)."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid ISO-8601 datetime: {value}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("--now must include a timezone offset, e.g. 2026-12-24T18:00:00+08:00")
    return parsed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="N4 guarded isolated-injection drill (dry-run by default)")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--settings", default=None, help="agent settings file (default <root>/data/wiki_e2e/agent.yaml)")
    ap.add_argument("--config", default=None, help="injection_drill.json (default <root>/config/injection_drill.json)")
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--recovery-dir", default=None, help="private pending-cleanup state dir (default: user home ~/.openkb-eval/injection_drill or OPENKB_EVAL_INJECTION_RECOVERY_DIR; never commit)")
    ap.add_argument("--now", type=_aware_now, default=None, help="timezone-aware clock override for window checks/dry-run/tests; default real UTC clock")
    ap.add_argument("--plan", action="store_true", help="dry-run plan only (default)")
    ap.add_argument("--execute", action="store_true", help="run inject/rollback only if every gate is open and the pre-write window recheck passes")
    ap.add_argument("--recover", default=None, metavar="PENDING_JSON", help="safety-only cleanup retry from a pending state file (never re-injects; allowed after the window)")
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args(argv)
    modes = sum(bool(x) for x in (args.plan, args.execute, args.recover))
    if modes > 1:
        ap.error("--plan, --execute and --recover are mutually exclusive")
    root = Path(args.root).resolve()
    env = os.environ
    if args.recover:
        # Recovery needs neither agent settings nor the inject token/window.
        result = recover_pending_drill(
            pending_path=args.recover, env=env, base_url=args.base_url, now=args.now,
        )
        code = 0 if result.get("ok") else (3 if result.get("blocked") else 2)
    else:
        settings_path = Path(args.settings).resolve() if args.settings else root / "data" / "wiki_e2e" / "agent.yaml"
        settings = load_agent_settings(str(settings_path))
        if args.execute:
            result = execute_injection_drill(
                settings, env=env, root=root, config_path=args.config, base_url=args.base_url,
                recovery_dir=args.recovery_dir, now=args.now,
            )
            code = 0 if result.get("ok") else (3 if result.get("blocked") else 2)
        else:
            result = build_drill_plan(
                settings, env=env, root=root, config_path=args.config, base_url=args.base_url,
                now=args.now, recovery_dir=args.recovery_dir,
            )
            code = 0
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.json_out and (not (args.execute or args.recover) or result.get("ok")):
        out = Path(args.json_out).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
