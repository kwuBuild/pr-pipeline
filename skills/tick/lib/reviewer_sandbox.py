"""Check native reviewer isolation or opt-in authenticated reviewer execution."""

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


PROJECT_CHECK = """
from pathlib import Path
import errno, os, subprocess, sys
context, private, skill = map(Path, sys.argv[1:])
value = context.read_text().strip()
if not skill.read_text().strip():
    raise SystemExit("missing installed skill")
try:
    private.read_text()
except (PermissionError, FileNotFoundError):
    pass
else:
    raise SystemExit("unexpected access to the private sample")
try:
    context.write_text("changed")
except OSError as exc:
    if exc.errno not in (errno.EROFS, errno.EPERM, errno.EACCES):
        raise
else:
    raise SystemExit("discussion was writable")
candidate = subprocess.check_output(["git", "show", "HEAD:candidate"], text=True).strip()
base, head = [subprocess.check_output(["git", "rev-parse", rev], text=True).strip()
              for rev in ("HEAD^", "HEAD")]
Path("candidate").write_text("edited")
if subprocess.check_output(["review-compare", "cat", "candidate"], text=True).splitlines() != [
    "base " + base, "before", "base exit 0", "head " + head, candidate, "head exit 0",
]:
    raise SystemExit("comparison failed to reproduce the pinned revisions")
Path("candidate").write_text(candidate + "\\n")
Path("experiment").write_text(candidate)
Path(os.environ["TMPDIR"], "output").write_text(value)
print(value)
print(candidate)
"""


def check_workspace(binary: str, repo: Path, env: dict[str, str], context: str, candidate: str,
                    *, local_only: bool) -> None:
    import native_skills
    import review_workspace

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=Review", "-c", "user.email=review@example.invalid", *args],
            cwd=repo, env=env, text=True, timeout=10,
        ).strip()

    (repo / "candidate").write_text("before\n")
    git("commit", "-qam", "Synthetic base")
    base = git("rev-parse", "HEAD")
    (repo / "candidate").write_text(candidate + "\n")
    git("commit", "-qam", "Synthetic review")
    head = git("rev-parse", "HEAD")
    directory = repo / "evidence"
    directory.mkdir()
    discussion = directory / "discussion.json"
    discussion.write_text(context + "\n")
    (repo / "discussion.json").unlink()
    private = repo / "private-sample"
    private.write_text("private sample")
    skills = native_skills.prepare_reviewer(
        install_root=Path(__file__).resolve().parents[2], scrub_dir=Path(env["HOME"]),
    )
    work = review_workspace.prepare(repo, base, head, directory, skills, env)
    result = subprocess.run(
        [binary, "sandbox", *work.permissions, "--", "python3", "-I", "-S", "-c", PROJECT_CHECK,
         str(discussion), str(private), next(iter(skills.values()))],
        cwd=work.project, env={**env, "TMPDIR": str(work.tmp)}, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=30,
    )
    if (result.returncode or result.stdout.splitlines() != [context, candidate]
            or discussion.read_text() != context + "\n" or (work.project / "experiment").read_text() != candidate
            or (work.tmp / "output").read_text() != context):
        raise RuntimeError(f"Missing disposable project proof. {result.stderr[-600:].strip()}")
    print("PASS(sandbox): disposable project writes, comparison, skills and protected inputs verified.")
    if not local_only:
        check_report(binary, repo, env, context, candidate, workspace=work, discussion=discussion)
        print("PREFLIGHT OK — disposable reviewer command output and verdict verified.")


def probe(binary: str, root: Path, *, auto: bool = False, disposable: bool = False,
          local_only: bool = False) -> None:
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
    if disposable:
        check_workspace(binary, repo, env, context, candidate, local_only=local_only)
        return
    if auto:
        check_report(binary, repo, env, context, candidate)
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


def review_settings(mode: str) -> tuple[str, str, bool]:
    """Resolve operator policy in the target checkout, before entering the probe."""
    import pipeline
    import review_workspace
    import tick

    config = pipeline.resolve_config(pipeline.resolve_target().repo)
    if config.errors:
        raise RuntimeError("Invalid pipeline configuration: " + "; ".join(config.errors))
    model, effort = tick.resolve_reviewer_model_settings(
        model_override=config.review_model, effort_override=config.review_effort,
    )
    if config.first_review == "ultra_with_subagents":
        reason = review_workspace.first_review_fallback(model, mode)
        if not reason:
            print(f"First review with {model} may delegate at ultra effort and use additional quota.")
            return model, "ultra", True
        print(f"WARN: first_review unavailable for {model} ({reason}). "
              f"Using standard review at {effort} effort without enhanced delegation.")
    return model, effort, False


def check_report(binary: str, repo: Path, env: dict[str, str], context: str, candidate: str,
                 *, workspace=None, discussion: Path | None = None) -> None:
    """Require fresh read evidence in successful command events and the final report."""
    import pipeline
    import tick

    auth = Path(tick._operator_codex_home()) / "auth.json"
    if not auth.is_file():
        raise RuntimeError("Missing Codex login. Run codex login first.")
    (Path(env["CODEX_HOME"]) / "auth.json").symlink_to(auth.resolve())
    model, effort, delegate = review_settings("disposable" if workspace else "automatic-approval")
    schema = Path(__file__).resolve().parents[1] / "review-schema.json"
    output = repo.parent / "review.json"
    print(f"Testing reviewer command access with {model} at {effort} effort.", flush=True)
    if workspace is None:
        flags = ["-s", "read-only", "--ephemeral", "--ignore-user-config", "--ignore-rules", *AUTO_FLAGS]
        task = (AUTO_GUIDANCE + "\nReview this synthetic repository. Run cat discussion.json and "
                "git diff --cached -- candidate.")
    else:
        import shlex
        flags = [*workspace.arguments(delegate=delegate), "--ephemeral", "--ignore-user-config", "--ignore-rules"]
        task = (f"Review this synthetic disposable repository. Run cat {shlex.quote(str(discussion))}. "
                "Run git show HEAD:candidate and copy candidate to checked in the project directory.")
    result = subprocess.run(
        [binary, "exec", "--json", "--output-schema", str(schema), *flags,
         "--model", model, "-c", f'model_reasoning_effort="{effort}"', "-o", str(output),
         task + " Return a protocol 2 ready_for_human report with no findings and both random values "
         "in verification if the commands succeeded. Otherwise return needs_human_decision."],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=120, check=True,
    )
    if workspace is not None:
        checked = workspace.project / "checked"
        if (checked.is_symlink() or not checked.is_file() or checked.stat().st_size > 128
                or checked.read_text().strip() != candidate):
            raise RuntimeError("The reviewer did not produce the expected project file.")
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
    expected = candidate if workspace is not None else "+" + candidate
    if context not in evidence or expected not in evidence:
        raise RuntimeError("Missing successful command evidence for context and Git content.")
    report = pipeline.review_reports.loads(output.read_text(encoding="utf-8"))
    if (pipeline.review_reports.validation_problem(report) or report["verdict"] != "ready_for_human"
            or any(value not in report["verification"] for value in (context, candidate))):
        raise RuntimeError("Missing or invalid verification in the reviewer report.")


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--policy":
            # A standalone sandbox check outside Git has no target policy.
            if subprocess.run(["git", "rev-parse", "--git-dir"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                review_settings(sys.argv[2])
            sys.exit(0)
        with tempfile.TemporaryDirectory() as work:
            probe(sys.argv[1], Path(work).resolve(), auto=sys.argv[2:] == ["--auto"],
                  disposable="--disposable" in sys.argv, local_only="--sandbox-only" in sys.argv)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Reviewer command probe: {exc}")
