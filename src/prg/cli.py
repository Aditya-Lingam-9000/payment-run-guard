"""Command line: `uv run prg <command>`.

    prg up                 start TrueForge + the tool server, register model, tools and agent (leave running)
    prg setup              register model, tools and agent again (after editing .env or agent/instructions.md)
    prg run <pack>         run the agent on one pack in this terminal (asks you before each approval)
    prg eval [cases...]    run the test set through the agent and print the score
    prg check <pack>       the rules alone, no model (to check an answer by hand)
    prg reset              forget past runs, mock payments and mock emails (start a demo afresh)
    prg guard              start only the model guard (prg up does this for you)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import rules, service

TRUEFORGE_VERSION = os.environ.get("TRUEFORGE_VERSION", "0.188.0")
ENV_FILE = service.HOME / ".env"


def load_env(path: Path = ENV_FILE) -> None:
    """Read KEY=value lines from .env into the environment (exported variables win)."""
    if not path.is_file():
        return
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.removeprefix("export ").partition("=")
            values[key.strip()] = value.strip().strip("'\"")  # a later line wins over an earlier one
    for key, value in values.items():
        os.environ.setdefault(key, value)


def ensure_token() -> str:
    """The MCP server's bearer token: from .env, or created once and saved there."""
    token = os.environ.get("PRG_MCP_TOKEN", "")
    if len(token) < 16:
        token = secrets.token_urlsafe(24)
        text = ENV_FILE.read_text() if ENV_FILE.is_file() else ""
        if re.search(r"^PRG_MCP_TOKEN=.*$", text, flags=re.M):
            text = re.sub(r"^PRG_MCP_TOKEN=.*$", f"PRG_MCP_TOKEN={token}", text, count=1, flags=re.M)
        else:
            text = text.rstrip("\n") + f"\nPRG_MCP_TOKEN={token}\n"
        ENV_FILE.write_text(text)
        os.environ["PRG_MCP_TOKEN"] = token
    return token


def _wait(url: str, seconds: int, proc: subprocess.Popen, name: str) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"{name} stopped (exit code {proc.returncode}); see the messages above.")
        try:
            urllib.request.urlopen(url, timeout=2)
            return
        except urllib.error.HTTPError:
            return  # it answered
        except OSError:
            time.sleep(0.5)
    raise SystemExit(f"{name} did not start within {seconds} s ({url}).")


def check_text(result: dict) -> str:
    """The rules' answer for a pack, readable in a terminal: totals, then each invoice with its reasons."""
    lines = [f"Pack: {result['pack']}", "The rules alone (no model): the same code the agent's tool runs.", ""]
    if result["pack_status"] != "OK":
        return "\n".join(lines + ["PACK ERROR: no payment is proposed.", *[f"  - {p}" for p in result["problems"]]])
    c = result["counts"]
    lines += [f"PAY   {c['pay']:>3} invoice(s)   ₹{result['payable_total']}",
              f"HOLD  {c['hold']:>3} invoice(s)   ₹{result['held_total']}", ""]
    lines += [f"BANK DETAILS CHANGED: {v} (held, never paid)" for v in result.get("bank_change_vendors", [])]
    if result.get("date_note"):
        lines += ["", result["date_note"]]
    rows = sorted(result["invoices"], key=lambda i: (i["decision"] != "HOLD", i["vendor_id"], i["invoice_number"]))
    width = max([len(i["invoice_number"]) for i in rows] + [7])
    lines += ["", f"{'':4}  {'Vendor':6}  {'Invoice':{width}}  {'Total':>12}  Reasons"]
    for i in rows:
        lines.append(f"{i['decision']:4}  {i['vendor_id']:6}  {i['invoice_number']:{width}}  {i['total']:>12}  "
                     f"{' '.join(i['reasons']) or '-'}")
        lines += [f"{'':6}{d}" for d in i["details"]]
    return "\n".join(lines)


def up() -> None:
    if not ENV_FILE.is_file():
        raise SystemExit("No .env file. Run: cp .env.example .env   then put your model key in it.")
    if not os.environ.get("MODEL_API_KEY"):
        raise SystemExit("MODEL_API_KEY is empty in .env. Put your model provider key there.")
    npx = shutil.which("npx")
    if not npx:
        raise SystemExit("TrueForge needs Node.js 22.14 or newer (npx was not found). Install it from nodejs.org.")
    token = ensure_token()
    mcp_port = int(os.environ.get("PRG_MCP_PORT", "8765"))
    tf_port = int(os.environ.get("TRUEFORGE_PORT", "8790"))
    mcp_url = f"http://127.0.0.1:{mcp_port}/mcp"
    guard_on = os.environ.get("MODEL_GUARD", "on").lower() != "off"
    guard_port = int(os.environ.get("PRG_GUARD_PORT", "8766"))
    model_host = urllib.parse.urlparse(os.environ.get("MODEL_BASE_URL", "https://integrate.api.nvidia.com/v1")).hostname
    (service.VAR / "trueforge").mkdir(parents=True, exist_ok=True)
    tf_env = dict(
        os.environ,
        HOST="127.0.0.1",
        SQLITE_PATH=str(service.VAR / "trueforge" / "db.sqlite"),  # our own TrueForge data, inside var/
        # TrueForge blocks calls to localhost by default; our tool server lives on 127.0.0.1.
        OUTBOUND_URL_ALLOWED_HOSTS=json.dumps(sorted({"127.0.0.1", "localhost", model_host or "localhost"})),
        MCP_REQUEST_TIMEOUT_MS="300000",
        MODEL_HTTP_CONNECT_TIMEOUT_MS="20000",
        # With the model guard on, a reply arrives only when it is complete (or the guard gives up), so
        # TrueForge must wait for the guard instead of timing out on a long reply.
        **({"MODEL_HTTP_HEADERS_TIMEOUT_MS": "1800000", "MODEL_HTTP_BODY_TIMEOUT_MS": "1800000",
            "MODEL_HTTP_MAX_RETRIES": "0"} if guard_on else {}),
        LOG_LEVEL=os.environ.get("TRUEFORGE_LOG_LEVEL", "warn"),
    )
    procs = []
    # Our two small servers are restarted if they ever stop; TrueForge reconnects to them by itself.
    helpers = {"The tool server": ["serve", "--port", str(mcp_port)]}
    if guard_on:
        helpers["The model guard"] = ["guard", "--port", str(guard_port)]
    health = {"The tool server": mcp_url, "The model guard": f"http://127.0.0.1:{guard_port}/health"}
    running: dict[str, subprocess.Popen] = {}
    try:
        for name, args in helpers.items():
            running[name] = subprocess.Popen([sys.executable, "-m", "prg.cli", *args])
            procs.append(running[name])
            _wait(health[name], 30, running[name], name)
        print(f"Starting TrueForge {TRUEFORGE_VERSION} (the first start downloads it, about a minute)...", flush=True)
        procs.append(subprocess.Popen([npx, "--yes", f"@truefoundry/trueforge@{TRUEFORGE_VERSION}", "--port", str(tf_port)],
                                      env=tf_env, cwd=service.VAR))
        os.environ["TRUEFORGE_URL"] = f"http://127.0.0.1:{tf_port}"
        _wait(f"http://127.0.0.1:{tf_port}/api/v1/capabilities", 300, procs[-1], "TrueForge")
        from .trueforge import INSTRUCTION, setup

        for line in setup(mcp_url, token):
            print(f"  registered {line}")
        print(f"\nReady. Open http://127.0.0.1:{tf_port} , click Assistant above the message box, choose "
              f"Agents > payment-run-guard, and type:\n"
              f"  {INSTRUCTION.format(pack='samples/01_clean_week')}\n"
              f"Or in another terminal: uv run prg run samples/01_clean_week\n"
              f"Leave this terminal open; Ctrl+C stops everything.", flush=True)
        trueforge = procs[-1]
        while trueforge.poll() is None:
            time.sleep(1)
            for name, proc in list(running.items()):
                if proc.poll() is not None:
                    print(f"{name} stopped (exit code {proc.returncode}); restarting it.", flush=True)
                    running[name] = subprocess.Popen([sys.executable, "-m", "prg.cli", *helpers[name]])
                    procs.append(running[name])
                    _wait(health[name], 30, running[name], name)
                    print(f"{name} is back.", flush=True)
        raise SystemExit("TrueForge stopped; see the messages above.")
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        for p in procs:
            if p.poll() is None:
                p.send_signal(signal.SIGINT)
        for p in procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


def ask(name: str, args: dict) -> tuple[bool, str]:
    print(f"\n  APPROVAL NEEDED: {name}")
    print("  " + json.dumps(args, indent=2, ensure_ascii=False).replace("\n", "\n  "))
    answer = input("  Approve? [y/N] ").strip().lower()
    return (answer in ("y", "yes"), "" if answer in ("y", "yes") else "rejected by the person")


def run(pack: str) -> None:
    from .trueforge import INSTRUCTION, run_turn

    message = INSTRUCTION.format(pack=pack)
    print(f"> {message}")
    result = run_turn(message, ask, on_event=lambda s: print(f"  · {s}", flush=True))
    print("\n" + (result.final_text or result.error or "(no answer)"))
    m = result.metrics
    print(f"\nstatus {result.status} · {result.seconds} s · {m.get('total_tokens', '?')} tokens"
          f" · {len(result.tool_calls)} tool calls · {result.sub_agents} sub-agents\nTrueForge session: {result.url}")


def reset() -> None:
    """Delete the mock systems' files under var/ (not TrueForge's database, not eval results)."""
    import shutil

    for name in ("runs", "mock_bank", "outbox"):
        path = service.VAR / name
        count = sum(1 for _ in path.iterdir()) if path.is_dir() else 0
        shutil.rmtree(path, ignore_errors=True)
        print(f"removed {path} ({count} entries)")


def main(argv: list[str] | None = None) -> None:
    load_env()
    parser = argparse.ArgumentParser(prog="prg", description="Payment Run Guard")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("up", help="start TrueForge and the tool server, register everything (leave running)")
    sub.add_parser("setup", help="register model, tools and agent again (after editing .env or the instructions)")
    s = sub.add_parser("serve", help="start only the tool server (prg up does this for you)")
    s.add_argument("--port", type=int, default=int(os.environ.get("PRG_MCP_PORT", "8765")))
    r = sub.add_parser("run", help="run the agent on one pack in this terminal")
    r.add_argument("pack")
    e = sub.add_parser("eval", help="run every test case through the agent and print the score")
    e.add_argument("cases", nargs="*", help="only cases whose name contains one of these, or case folders (e.g. tests/large/200_rows)")
    e.add_argument("--pause", type=float, default=5.0, help="seconds between cases (rate limits)")
    c = sub.add_parser("check", help="the rules alone, no model")
    c.add_argument("pack")
    c.add_argument("--json", action="store_true", help="print the full result as JSON")
    sub.add_parser("reset", help="forget past runs, mock payments and mock emails (TrueForge sessions stay)")
    g = sub.add_parser("guard", help="start only the model guard (prg up does this for you)")
    g.add_argument("--port", type=int, default=int(os.environ.get("PRG_GUARD_PORT", "8766")))
    args = parser.parse_args(argv)

    if args.command == "up":
        up()
    elif args.command == "setup":
        from .trueforge import setup

        port = os.environ.get("PRG_MCP_PORT", "8765")
        for line in setup(f"http://127.0.0.1:{port}/mcp", ensure_token()):
            print(f"registered {line}")
    elif args.command == "serve":
        from .server import serve

        serve(port=args.port)
    elif args.command == "run":
        run(args.pack)
    elif args.command == "eval":
        from .evaluate import evaluate

        evaluate(args.cases, pause=args.pause)
    elif args.command == "check":
        result = rules.run(service.resolve_pack(args.pack))
        print(json.dumps(result, indent=2) if args.json else check_text(result))
    elif args.command == "reset":
        reset()
    elif args.command == "guard":
        from .model_guard import serve as serve_guard

        serve_guard(args.port)


if __name__ == "__main__":
    main()
