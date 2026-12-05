from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .cli_commands import (
    _accepts_kwarg,
    _compute_sync_budgets,
    _dedupe_record_dict,
    _format_record_view_bridge,
    _is_scan_noop,
    _iso_now,
    _open_engine,
    _parse_line_spec,
    _parse_markdown_headings,
    _prune_stale_sessions_fallback,
    _purge_legacy_noise_fallback,
    _read_last_runs,
    _record_prose,
    _rotate_log_file,
    _run_consolidate_bridge,
    _run_eval_bridge,
    _search_hit_card,
    _session_key,
    build_parser,
    execute_command,
)
from .models import TriMemoryError


def _parser() -> argparse.ArgumentParser:
    return build_parser()


def _execute(args: argparse.Namespace) -> Any:
    return execute_command(args)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        result = _execute(args)
        suppress_output = (
            args.command == "scan"
            and getattr(args, "quiet_noop", False)
            and _is_scan_noop(result)
        )
        if result is not None and not suppress_output:
            to_print = result
            if (
                isinstance(result, dict)
                and args.command in ("scan", "consolidate")
                and "timestamp" not in result
            ):
                to_print = {"timestamp": _iso_now(), **result}
            print(json.dumps(to_print, ensure_ascii=False, indent=2, default=str))
        if isinstance(result, dict) and result.get("status") in ("partial_failure", "stop_timeout"):
            return 1
        if isinstance(result, dict) and (
            result.get("gate_passed") is False
            or (isinstance(result.get("consolidation"), dict) and result["consolidation"].get("gate_passed") is False)
        ):
            return 1
        if isinstance(result, dict) and any(
            item.get("status") in ("error", "invalid_markers")
            for item in result.get("synced_targets", [])
        ):
            return 1
        return 0
    except (TriMemoryError, OSError, ValueError, TimeoutError) as exc:
        ts = _iso_now()
        if args.json:
            print(
                json.dumps({"status": "error", "timestamp": ts, "error": str(exc)}, ensure_ascii=False),
                file=sys.stderr,
            )
        else:
            print(f"[{ts}] trimemory: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
