#!/usr/bin/env python3
"""Copy this machine's ChatGPT login for use inside a benchmark container.

The copy has no refresh token, so nothing in the container can renew the login
and sign this machine out. It works until the access token expires. Keep it
outside the repository, and delete it after the run. Standard library only.
"""

import argparse
import base64
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

LONGEST_RUN_HOURS = 12  # more than full_limit.py allows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, default=Path.home() / ".codex/auth.json")
    parser.add_argument("target", type=Path)
    args = parser.parse_args()

    tokens = json.loads(args.source.read_text()).get("tokens") or {}
    if not tokens.get("access_token"):
        sys.exit("Codex is not logged in with ChatGPT on this machine. Run: codex login")
    claims = tokens["access_token"].split(".")[1]
    hours = (json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["exp"] - time.time()) / 3600
    if hours < LONGEST_RUN_HOURS:
        sys.exit("The login expires too soon for a run. Use codex once on this machine to renew it, then try again.")

    copy = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {**{name: tokens[name] for name in ("id_token", "access_token", "account_id")}, "refresh_token": ""},
            "last_refresh": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    args.target.unlink(missing_ok=True)
    with os.fdopen(os.open(args.target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        json.dump(copy, out)
    print(f"Wrote {args.target}. It works for another {hours:.0f} hours.")


if __name__ == "__main__":
    main()
