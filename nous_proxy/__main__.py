"""Entry point — `nous-proxy` CLI."""

import argparse
import json
import logging
import os
import sys
from pathlib import Path

import uvicorn

from nous_proxy.auth import NousAuth, NousState
from nous_proxy.server import app, set_auth


def main():
    parser = argparse.ArgumentParser(
        prog="nous-proxy",
        description="Nous Portal OAuth → OpenAI-compatible API proxy",
    )

    # Auth subcommands
    parser.add_argument(
        "--login", action="store_true",
        help="Run device code OAuth flow interactively",
    )
    parser.add_argument(
        "--import-auth", metavar="FILE",
        help="Import tokens from an existing auth.json (Hermes format)",
    )
    parser.add_argument(
        "--status", action="store_true",
        help="Show current auth status and exit",
    )

    # Server config
    parser.add_argument(
        "--host", default=os.getenv("NOUS_PROXY_HOST", "127.0.0.1"),
        help="Bind host (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port", type=int, default=int(os.getenv("NOUS_PROXY_PORT", "8000")),
        help="Bind port (default: 8000)",
    )

    # Auth config
    parser.add_argument(
        "--state-file", default=os.getenv("NOUS_PROXY_STATE", "~/.nous-proxy/state.json"),
        help="Path to state file (default: ~/.nous-proxy/state.json)",
    )
    parser.add_argument(
        "--portal-url", default=None,
        help="Nous Portal URL override",
    )
    parser.add_argument(
        "--inference-url", default=None,
        help="Nous inference API URL override",
    )
    parser.add_argument(
        "--insecure", action="store_true",
        help="Skip TLS verification",
    )

    # Proxy auth
    parser.add_argument(
        "--api-key", default=os.getenv("NOUS_PROXY_API_KEY"),
        help="Optional API key to require for proxy requests",
    )

    # Dev
    parser.add_argument(
        "--reload", action="store_true",
        help="Enable auto-reload (for development)",
    )
    parser.add_argument(
        "--log-level", default="info",
        choices=["debug", "info", "warning", "error"],
    )

    args = parser.parse_args()

    # Logging
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    # Initialize auth
    auth = NousAuth(
        state_file=args.state_file,
        portal_url=args.portal_url,
        inference_url=args.inference_url,
        insecure=args.insecure,
    )

    # Handle import
    if args.import_auth:
        import_auth(auth, args.import_auth)
        return

    # Handle status
    if args.status:
        show_status(auth)
        return

    # Handle login
    if args.login:
        auth.device_code_login()
        return

    # Otherwise, start the server
    set_auth(auth, args.api_key)

    print(f"nous-proxy listening on {args.host}:{args.port}")
    print(f"  State: {args.state_file}")
    status = auth.get_status()
    if status["logged_in"]:
        print(f"  Nous auth: OK (agent key expires: {status['agent_key_expires_at']})")
    else:
        print(f"  Nous auth: NOT LOGGED IN — run `nous-proxy --login` first")
    print(f"  Usage: OPENAI_BASE_URL=http://{args.host}:{args.port}/v1")

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        reload=args.reload,
    )


def import_auth(auth: NousAuth, filepath: str):
    """Import tokens from a Hermes auth.json file."""
    path = Path(filepath).expanduser()
    if not path.exists():
        print(f"File not found: {path}")
        sys.exit(1)

    data = json.loads(path.read_text())
    providers = data.get("providers", {})
    nous = providers.get("nous")

    if not nous:
        print("No 'nous' provider found in auth.json")
        sys.exit(1)

    auth.set_tokens_from_state_dict(nous)
    status = auth.get_status()
    print(f"✓ Imported Nous auth from {path}")
    print(f"  Agent key expires: {status['agent_key_expires_at']}")

    # Try to refresh if the agent key is expired/expiring
    if not status["has_agent_key"] or not status["agent_key_expires_at"]:
        print("\n  Agent key missing or expired — attempting refresh...")
        try:
            key = auth.get_api_key()
            print(f"  ✓ Got fresh agent key")
        except Exception as exc:
            print(f"  ✗ Refresh failed: {exc}")
            print(f"    You may need to re-login: nous-proxy --login")


def show_status(auth: NousAuth):
    """Print auth status."""
    status = auth.get_status()
    print("Nous Proxy Auth Status")
    print("=" * 40)
    print(f"  Logged in:    {status['logged_in']}")
    print(f"  Portal URL:   {status['portal_url']}")
    print(f"  Inference:    {status['inference_url']}")
    print(f"  Access exp:   {status['access_expires_at'] or 'N/A'}")
    print(f"  Agent key:    {'✓' if status['has_agent_key'] else '✗'}")
    print(f"  Key exp:      {status['agent_key_expires_at'] or 'N/A'}")


if __name__ == "__main__":
    main()
