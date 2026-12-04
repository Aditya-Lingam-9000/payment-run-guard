"""Command line: `uv run prg <command>`."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from . import rules, service


def load_env(path: Path = service.HOME / ".env") -> None:
    """Read KEY=value lines from .env into the environment (exported variables win)."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.removeprefix("export ").partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def main(argv: list[str] | None = None) -> None:
    load_env()
    parser = argparse.ArgumentParser(prog="prg", description="Payment Run Guard")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve", help="start the MCP server (TrueForge calls it)")
    s.add_argument("--port", type=int, default=int(os.environ.get("PRG_MCP_PORT", "8765")))
    c = sub.add_parser("check", help="run the rules on a pack without any model (for checking answers)")
    c.add_argument("pack")
    args = parser.parse_args(argv)

    if args.command == "serve":
        from .server import serve

        serve(port=args.port)
    elif args.command == "check":
        print(json.dumps(rules.run(service.resolve_pack(args.pack)), indent=2))


if __name__ == "__main__":
    main()
