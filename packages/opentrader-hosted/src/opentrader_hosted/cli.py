"""`opentrader-hosted`: the operator's commands. Customers are added by invite only.

    opentrader-hosted user add NAME [--allow-live]   a customer, and their one-time setup link
    opentrader-hosted user invite NAME               a new setup link (lost phone or password)
    opentrader-hosted user list
    opentrader-hosted user disable|enable NAME
    opentrader-hosted user live NAME on|off          may live trading be turned on for them
    opentrader-hosted user remove NAME --keep-data|--delete-data
    opentrader-hosted exec NAME -- ARGS...           `opentrader ARGS` as that customer
    opentrader-hosted serve [--behind-proxy --public-url https://...] [-- UI FLAGS]

Every command takes `--root` (env OPENTRADER_HOSTED_ROOT, default ~/.opentrader-hosted).
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from opentrader.governance.live import PAPER_ONLY_ENV

from .customers import KEYS_ENV, ROOT_ENV, HostedError, Layout, Roster, check_name, check_pass_env
from .gateway import Gateway, Instances, check_ui_args, serve_forever, socket_answers


def _layout(args: argparse.Namespace) -> Layout:
    def path(value: str | None) -> Path | None:
        return Path(value) if value else None

    return Layout(Path(args.root), path(args.keys), path(args.run_dir))


def _trading(live_allowed: bool) -> str:
    return "live allowed" if live_allowed else "paper only"


def _setup_words(code: str, public_url: str | None) -> list[str]:
    if public_url:
        link = f"{public_url.rstrip('/')}/setup?invite={code}"
        return ["Send them this setup link; it works once, for 3 days:", f"  {link}"]
    return [
        "Their setup code (it works once, for 3 days):",
        f"  {code}",
        "They open https://<this gateway>/setup and paste it (give --public-url, or set",
        "OPENTRADER_PUBLIC_URL, to print a link instead).",
    ]


def user_command(args: argparse.Namespace) -> int:
    layout = _layout(args)
    roster = Roster(layout)
    action = args.user_command
    if action == "list":
        found = roster.all()
        if not found:
            print(f"No customers yet in {layout.root}. Add one with `opentrader-hosted user add`.")
            return 0
        for c in found.values():
            running = "running" if _running(layout, c.name) else "stopped"
            trading = _trading(c.live_allowed)
            print(f"  {c.name:<20} {c.state:<9} {trading:<13} {running:<8} {c.created}")
        return 0
    name = check_name(args.name)
    if action == "add":
        code = roster.add(name, live_allowed=args.allow_live)
        print(f"Added {name} ({_trading(args.allow_live)}).")
        for line in _setup_words(code, args.public_url):
            print(line)
        print(
            f"Their files: {layout.home(name)} (0700); their secrets key: {layout.key_file(name)}."
        )
        return 0
    if action == "invite":
        code = roster.invite(name)
        print(f"A new setup link for {name}. Their sign-in keeps working until they use it.")
        for line in _setup_words(code, args.public_url):
            print(line)
        return 0
    if action in ("disable", "enable"):
        roster.set(name, disabled=action == "disable")
        if action == "disable":
            print(f"{name} is disabled: signed out everywhere, and the gateway stops their desk")
            print("within a minute. Their files are kept.")
        else:
            print(f"{name} can sign in again.")
        return 0
    if action == "live":
        allowed = args.state == "on"
        roster.set(name, live_allowed=allowed)
        if allowed:
            print(f"Live trading may now be turned on for {name}; it is still off until")
            print(f"`opentrader-hosted exec {name} -- live enable <ref>`, with every live")
            print("safeguard as ever. The gateway restarts their desk within a minute.")
        else:
            print(f"{name} is paper-only again; the gateway restarts their desk paper-only")
            print("within a minute.")
        return 0
    if action == "remove":
        return _remove(layout, roster, name, args)
    return 2


def _running(layout: Layout, name: str) -> bool:
    """Whether a customer's desk answers on its socket. One whose socket path is too long
    can't have started, so it reads as stopped (the gateway says why when it starts it)."""
    try:
        return socket_answers(layout.socket(name))
    except HostedError:
        return False


def _remove(layout: Layout, roster: Roster, name: str, args: argparse.Namespace) -> int:
    customer = roster.get(name)
    if customer is None:
        raise HostedError(f"no customer is called {name}")
    if not customer.disabled:
        roster.set(name, disabled=True)
    if _running(layout, name):
        print(f"{name} is disabled now, but their desk is still running. The gateway stops it")
        print("within a minute; run this again then.")
        return 1
    what = "keep their files in removed/" if args.keep_data else "DELETE their files and key"
    if not args.yes:
        try:
            typed = input(f"Remove {name} and {what}? Type {name} to go ahead: ").strip()
        except (EOFError, KeyboardInterrupt):
            typed = ""
        if typed != name:
            print(f"Nothing removed; {name} stays disabled.")
            return 1
    kept = roster.remove(name, keep_data=args.keep_data)
    if kept is not None:
        print(f"Removed {name}. Their home and key are in {kept}.")
    else:
        print(f"Removed {name} and deleted their files.")
    return 0


def exec_command(args: argparse.Namespace, rest: list[str]) -> int:
    layout = _layout(args)
    customer = Roster(layout).get(check_name(args.name))
    if customer is None:
        raise HostedError(f"no customer is called {args.name}")
    env = layout.env(customer, check_pass_env(tuple(args.pass_env or ())))
    paper = " (paper only)" if PAPER_ONLY_ENV in env else ""
    print(f"as {customer.name}{paper}: opentrader {' '.join(rest)}", file=sys.stderr)
    cmd = [sys.executable, "-m", "opentrader", *rest]
    return subprocess.run(cmd, env=env, cwd=str(layout.home(customer.name)), check=False).returncode


def serve_command(args: argparse.Namespace, rest: list[str]) -> int:
    import ssl

    from opentrader.surfaces.remote import server_plan
    from opentrader.surfaces.web import WebServer, tls_context

    if args.idle_minutes < 0:
        print("error: --idle-minutes is 0 (never) or more", file=sys.stderr)
        return 2

    plan, problems = server_plan(
        args.host,
        args.port,
        tls_cert=args.tls_cert,
        tls_key=args.tls_key,
        behind_proxy=args.behind_proxy,
        public_url=args.public_url,
        allowed_hosts=args.allowed_host or _env_list("OPENTRADER_ALLOWED_HOSTS"),
        trusted_proxies=args.trusted_proxy or _env_list("OPENTRADER_TRUSTED_PROXY"),
    )
    if plan is not None and not plan.remote:
        plan, problems = (
            None,
            [
                "the gateway serves https only, and plain HTTP is never served: give --tls-cert "
                "and --tls-key, or put a TLS proxy in front with --behind-proxy --public-url "
                "https://..."
            ],
        )
    if plan is None:
        for text in problems:
            print(f"error: {text}", file=sys.stderr)
        print("the gateway did not start; nothing listens", file=sys.stderr)
        return 2
    tls = None
    if plan.tls_cert and plan.tls_key:
        try:
            tls = tls_context(plan.tls_cert, plan.tls_key)
        except (OSError, ssl.SSLError) as exc:
            print(f"error: --tls-cert/--tls-key can't be used: {exc}", file=sys.stderr)
            return 2
    layout = _layout(args)
    layout.make()
    instances = Instances(
        layout,
        public_url=plan.url(),
        allowed_hosts=plan.allowed_hosts,
        ui_args=check_ui_args(rest),
        pass_env=check_pass_env(tuple(args.pass_env or ())),
    )
    gateway = Gateway(layout, plan, instances)
    try:
        server = WebServer(gateway, plan.port, host=plan.host, tls=tls)  # type: ignore[arg-type]
    except OSError as exc:
        print(f"error: can't listen on {plan.host}:{plan.port}: {exc}", file=sys.stderr)
        return 2

    def stopped(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt  # so every customer's desk stops with the gateway

    signal.signal(signal.SIGTERM, stopped)
    how = "TLS here" if tls is not None else f"TLS at the proxy, from {plan.public_url}"
    print(f"opentrader-hosted gateway at {plan.url(server.port)}/login ({how})")
    print(f"customers in {layout.root}; each desk starts at its first sign-in · Ctrl-C stops")
    try:
        serve_forever(gateway, server, args.idle_minutes * 60)
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


def _env_list(name: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in os.environ.get(name, "").split(",") if p.strip())


def parser() -> argparse.ArgumentParser:
    env = os.environ
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--root",
        default=env.get(ROOT_ENV) or "~/.opentrader-hosted",
        help=f"where every customer's files are (env {ROOT_ENV}; default ~/.opentrader-hosted)",
    )
    common.add_argument(
        "--keys",
        default=env.get(KEYS_ENV) or None,
        help=f"the customers' key files (env {KEYS_ENV}; default ROOT/keys)",
    )
    common.add_argument(
        "--run-dir", default=None, help="the instances' sockets, a short path (default ROOT/run)"
    )
    p = argparse.ArgumentParser(prog="opentrader-hosted", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)

    user = sub.add_parser("user", help="add, list, disable, enable or remove customers")
    users = user.add_subparsers(dest="user_command", required=True)
    link = argparse.ArgumentParser(add_help=False)
    link.add_argument(
        "--public-url",
        default=env.get("OPENTRADER_PUBLIC_URL") or None,
        help="the gateway's https:// address, to print a setup link (env OPENTRADER_PUBLIC_URL)",
    )
    add = users.add_parser("add", parents=[common, link], help="a new customer, by invite")
    add.add_argument("name")
    add.add_argument(
        "--allow-live",
        action="store_true",
        help="live trading may be turned on for them (it stays off until `live enable`)",
    )
    invite = users.add_parser("invite", parents=[common, link], help="a new setup link")
    invite.add_argument("name")
    users.add_parser("list", parents=[common], help="every customer and their state")
    for action, words in (("disable", "sign them out and stop their desk"), ("enable", "undo")):
        users.add_parser(action, parents=[common], help=words).add_argument("name")
    live = users.add_parser("live", parents=[common], help="may live trading be turned on")
    live.add_argument("name")
    live.add_argument("state", choices=("on", "off"))
    remove = users.add_parser("remove", parents=[common], help="take a customer off")
    remove.add_argument("name")
    data = remove.add_mutually_exclusive_group(required=True)
    data.add_argument("--keep-data", action="store_true", help="move their files to removed/")
    data.add_argument("--delete-data", action="store_true", help="delete their files and key")
    remove.add_argument("--yes", action="store_true", help="don't ask to type the name")

    pass_env = argparse.ArgumentParser(add_help=False)
    pass_env.add_argument(
        "--pass-env",
        action="append",
        metavar="NAME",
        help="also give customers this variable of ours (never an OPENTRADER_ one); can repeat",
    )
    run = sub.add_parser(
        "exec", parents=[common, pass_env], help="run `opentrader ARGS` as a customer"
    )
    run.add_argument("name")

    serve = sub.add_parser("serve", parents=[common, pass_env], help="run the gateway")
    serve.add_argument(
        "--host",
        default=env.get("OPENTRADER_UI_HOST") or "127.0.0.1",
        help="address to listen on (env OPENTRADER_UI_HOST; default 127.0.0.1)",
    )
    serve.add_argument("--port", type=int, default=8700, help="default 8700")
    serve.add_argument("--tls-cert", default=env.get("OPENTRADER_TLS_CERT") or None)
    serve.add_argument("--tls-key", default=env.get("OPENTRADER_TLS_KEY") or None)
    serve.add_argument(
        "--behind-proxy",
        action="store_true",
        default=env.get("OPENTRADER_BEHIND_PROXY", "").lower() in ("1", "true", "yes"),
        help="a TLS proxy (such as Caddy) is in front; needs --public-url",
    )
    serve.add_argument("--public-url", default=env.get("OPENTRADER_PUBLIC_URL") or None)
    serve.add_argument("--trusted-proxy", action="append", metavar="ADDRESS")
    serve.add_argument("--allowed-host", action="append", metavar="NAME[:PORT]")
    serve.add_argument(
        "--idle-minutes",
        type=int,
        default=0,
        help="stop a desk unused this long (0, the default: never). A stopped desk's "
        "signal loop and jobs stop with it, until its next sign-in",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    rest: list[str] = []
    if "--" in argv:  # what follows goes to `opentrader` (exec) or `opentrader ui` (serve)
        at = argv.index("--")
        argv, rest = argv[:at], argv[at + 1 :]
    args = parser().parse_args(argv)
    try:
        if args.command == "user":
            return user_command(args)
        if args.command == "exec":
            if not rest:
                print("error: give the opentrader command after --", file=sys.stderr)
                return 2
            return exec_command(args, rest)
        if args.command == "serve":
            return serve_command(args, rest)
    except (HostedError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
