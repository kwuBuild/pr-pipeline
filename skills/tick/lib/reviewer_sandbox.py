"""Check native Linux isolation or opt-in authenticated reviewer execution."""

import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile


AUTO_FLAGS = ("-c", 'approval_policy="on-request"', "-c", 'approvals_reviewer="auto_review"')
AUTO_GUIDANCE = """For a required review command blocked by sandbox startup, request
automatic approval for that same command. Keep the scope to local inspection
and verification. Never request credential access, publication, network access
or edits to the reviewed source. Do not retry an approval denial. If required
evidence remains unavailable, return needs_human_decision."""
LOOPBACK_DENIAL = "bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted"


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


def probe(binary: str, root: Path, *, auto: bool = False) -> None:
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
    if auto:
        check_approval(binary, repo, env, context, candidate)
        return
    result = subprocess.run(
        [binary, "sandbox", "-c", 'sandbox_mode="read-only"', "--",
         sys.executable, "-I", "-S", "-c", CHECK],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=30,
    )
    if (result.returncode == 1 and not result.stdout
            and LOOPBACK_DENIAL in result.stderr.splitlines()
            and not (repo / "WRITE_TEST").exists()):
        print(LOOPBACK_DENIAL, file=sys.stderr)
        raise SystemExit(42)
    lines = result.stdout.splitlines()
    if (result.returncode or context not in lines or "+" + candidate not in lines
            or (repo / "WRITE_TEST").exists()):
        raise RuntimeError(
            f"Missing read-only command evidence (exit {result.returncode}). "
            + result.stderr[-1500:].strip()
        )


def check_approval(binary: str, repo: Path, env: dict[str, str], context: str, candidate: str) -> None:
    """Require fresh read evidence in successful command events and the final report."""
    import pipeline
    import tick

    auth = Path(tick._operator_codex_home()) / "auth.json"
    if not auth.is_file():
        raise RuntimeError("Missing Codex login. Run codex login first.")
    (Path(env["CODEX_HOME"]) / "auth.json").symlink_to(auth.resolve())
    # Resolve the operator's checkout before running Codex in the disposable repo.
    target = pipeline.resolve_target()
    config = pipeline.resolve_config(target.repo)
    if config.errors:
        raise RuntimeError("Invalid pipeline configuration: " + "; ".join(config.errors))
    model, effort = tick.resolve_reviewer_model_settings(
        model_override=config.review_model, effort_override=config.review_effort,
    )
    schema = Path(__file__).resolve().parents[1] / "review-schema.json"
    output = repo.parent / "review.json"
    print(f"Testing reviewer command access with {model} at {effort} effort.", flush=True)
    result = subprocess.run(
        [binary, "exec", "--json", "--output-schema", str(schema), "-s", "read-only",
         "--ephemeral", "--ignore-user-config", "--ignore-rules", *AUTO_FLAGS,
         "--model", model, "-c", f'model_reasoning_effort="{effort}"', "-o", str(output),
         AUTO_GUIDANCE + "\nReview this synthetic repository. Run cat discussion.json and "
         f"git diff --cached -- candidate. Return a protocol {pipeline.review_reports.VERSION} ready_for_human report with "
         "no findings and both random values in verification if both commands succeeded. "
         "Otherwise return needs_human_decision. Do not change any files."],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=120, check=True,
    )
    evidence = set()
    for line in result.stdout.splitlines():
        event = pipeline.review_reports.loads(line)
        if not isinstance(event, dict) or event.get("type") != "item.completed":
            continue
        item = event.get("item")
        if (isinstance(item, dict) and item.get("type") == "command_execution"
                and item.get("status") == "completed"
                and type(item.get("exit_code")) is int and item["exit_code"] == 0
                and isinstance(item.get("aggregated_output"), str)):
            evidence.update(item["aggregated_output"].splitlines())
    if context not in evidence or "+" + candidate not in evidence:
        raise RuntimeError("Missing successful command evidence for context and Git diff.")
    report = pipeline.review_reports.loads(output.read_text(encoding="utf-8"))
    if (pipeline.review_reports.validation_problem(report) or report["verdict"] != "ready_for_human"
            or any(value not in report["verification"] for value in (context, candidate))):
        raise RuntimeError("Missing or invalid verification in the reviewer report.")


if __name__ == "__main__":
    try:
        with tempfile.TemporaryDirectory() as work:
            probe(sys.argv[1], Path(work), auto=sys.argv[2:] == ["--auto"])
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Reviewer command probe: {exc}")
