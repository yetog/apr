"""Local CLI: index music, run MCP, run opt-in HTTP API, or run the daily prep report."""
import argparse
import os
import subprocess
import sys
from pathlib import Path

from .library import scan_directory


def _prep(args: argparse.Namespace) -> None:
    from . import prep
    if args.uninstall_schedule:
        p = prep.plist_path()
        subprocess.run(["launchctl", "unload", str(p)], capture_output=True)
        p.unlink(missing_ok=True)
        print(f"Removed nightly prep ({p})")
        return
    if args.install_schedule:
        hour, minute = (int(x) for x in args.install_schedule.split(":"))
        exe = str(Path(sys.argv[0]).resolve())
        env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}
        for key in ("APR_DJ_TOOLS_DIR", "APR_DJ_INBOX", "APR_SERATO_DB", "APR_DJ_ANALYSIS_PYTHON"):
            if os.environ.get(key):
                env[key] = os.environ[key]
        p = prep.plist_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(prep.plist(exe, hour, minute, env))
        subprocess.run(["launchctl", "unload", str(p)], capture_output=True)
        subprocess.run(["launchctl", "load", str(p)], check=True)
        print(f"Nightly prep scheduled at {hour:02d}:{minute:02d} ({p}). If the Mac is asleep, it runs on wake.")
        return
    report = prep.run(analyse_limit=args.limit, budget_minutes=args.budget)
    print(Path(report["report_file"]).read_text())


def main() -> None:
    parser = argparse.ArgumentParser(prog="apr-dj")
    subs = parser.add_subparsers(dest="command", required=True)
    scan = subs.add_parser("scan", help="Index a selected music folder without modifying files")
    scan.add_argument("folder", type=Path)
    subs.add_parser("mcp", help="Run MCP server over stdio")
    api = subs.add_parser("api", help="Start loopback-only read-only API")
    api.add_argument("--port", type=int, default=8765)
    prep = subs.add_parser("prep", help="Daily prep report: downloads, library health, overnight analysis")
    prep.add_argument("--limit", type=int, default=10, help="tracks to analyse (default 10)")
    prep.add_argument("--budget", type=float, default=60, help="minutes allowed for analysis (default 60)")
    prep.add_argument("--install-schedule", metavar="HH:MM", help="run nightly at this time (macOS launchd)")
    prep.add_argument("--uninstall-schedule", action="store_true", help="remove the nightly run")
    args = parser.parse_args()

    if args.command == "scan":
        print(scan_directory(args.folder))
    elif args.command == "mcp":
        from .server import main as run_mcp
        run_mcp()
    elif args.command == "prep":
        _prep(args)
    else:
        from .api import serve
        serve(args.port)


if __name__ == "__main__":
    main()
