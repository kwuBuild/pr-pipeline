"""The copy of a ChatGPT login that goes into a benchmark container."""

import base64
import json
import stat
import subprocess
import sys
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "subscription_login.py"


def test_copy_can_call_the_model_but_cannot_renew_the_login(tmp_path):
    done, target = copy_login(tmp_path, hours=48)
    assert done.returncode == 0, done.stderr
    copied = json.loads(target.read_text())
    assert copied["auth_mode"] == "chatgpt" and copied["OPENAI_API_KEY"] is None
    assert copied["tokens"] == {"access_token": token(48), "id_token": "id", "account_id": "account", "refresh_token": ""}
    assert "secret-refresh" not in target.read_text()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert token(48) not in done.stdout + done.stderr


def test_login_that_would_expire_during_a_run_is_refused(tmp_path):
    done, target = copy_login(tmp_path, hours=1)
    assert done.returncode and "codex" in done.stderr and not target.exists()


def test_api_key_login_is_refused(tmp_path):
    done, target = copy_login(tmp_path, hours=48, login={"OPENAI_API_KEY": "secret-key"})
    assert done.returncode and "ChatGPT" in done.stderr and not target.exists()
    assert "secret-key" not in done.stderr


# --- Helpers ---


NOW = int(time.time())


def token(hours):
    claims = base64.urlsafe_b64encode(json.dumps({"exp": NOW + hours * 3600}).encode()).decode().rstrip("=")
    return f"header.{claims}.signature"


def copy_login(root, hours, login=None):
    source, target = root / "auth.json", root / "copy.json"
    source.write_text(json.dumps(login or {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": {
        "access_token": token(hours), "id_token": "id", "account_id": "account", "refresh_token": "secret-refresh"}}))
    before = source.read_bytes()
    done = subprocess.run([sys.executable, SCRIPT, "--source", source, target], capture_output=True, text=True)
    assert source.read_bytes() == before
    return done, target
