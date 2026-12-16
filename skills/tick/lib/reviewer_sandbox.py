"""Exercise the Linux reviewer sandbox without credentials or a model call."""

import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile


# Print evidence only after both reads succeed and the kernel rejects a write.
CHECK = """
import errno, subprocess
from pathlib import Path

context = Path("discussion.json").read_text()
diff = subprocess.check_output(["git", "diff", "--cached", "--", "candidate"], text=True)
try:
    Path("WRITE_TEST").touch(exist_ok=False)
except OSError as exc:
    if exc.errno not in (errno.EROFS, errno.EPERM, errno.EACCES):
        raise
else:
    raise SystemExit("read-only sandbox allowed a workspace write")
print(context)
print(diff, end="")
"""


def probe(binary: str, root: Path) -> None:
    home = root / "home"
    home.mkdir()
    # Codex installs helper aliases only outside its temporary directory.
    (home / "tmp").mkdir()
    repo = root / "repo"
    repo.mkdir()
    env = {
        "PATH": os.environ["PATH"], "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "CODEX_HOME": str(home / ".codex"), "GIT_TERMINAL_PROMPT": "0",
    }
    (home / ".codex").mkdir()
    context = secrets.token_hex(16)
    candidate = secrets.token_hex(16)
    (repo / "discussion.json").write_text(context)
    (repo / "candidate").write_text(candidate + "\n")
    for args in (["init", "-q"], ["add", "candidate"]):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, timeout=10)
    result = subprocess.run(
        [binary, "sandbox", "-c", 'sandbox_mode="read-only"', "--",
         sys.executable, "-I", "-S", "-c", CHECK],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=30,
    )
    lines = result.stdout.splitlines()
    if (result.returncode or context not in lines or "+" + candidate not in lines
            or (repo / "WRITE_TEST").exists()):
        raise RuntimeError(
            f"Missing read-only command evidence (exit {result.returncode}). "
            + result.stderr[-1500:].strip()
        )


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory() as work:
            probe(sys.argv[1], Path(work))
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Linux reviewer sandbox: {exc}")
