"""Deterministic primitives behind the ``pr-pipeline:setup`` skill.

The skill's agent runs these subcommands and relays each decision to the
operator; nothing here asks a question itself. Every subcommand prints one JSON
object on stdout.

Setup writes exactly three things, all operator-owned and outside every target
repository:

- ``~/.claude/pr-pipeline/config.toml`` — the only writer of that file, apart
  from the ``[channel]`` tables that ``pr-pipeline channel`` edits under the
  same lock file, ``.config.toml.lock``;
- probe evidence beside it, under ``setup-probes/``;
- deny rules in the Claude user ``settings.json``, only when asked.

It reads a target repository through the GitHub API, never through a checkout,
so it has no working tree to write into. Label provisioning, the configuration
resolver and the engine launch definition are the tick's own, imported rather
than copied.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import difflib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tick" / "lib"))

import channels  # noqa: E402
import codex_version  # noqa: E402
import labels  # noqa: E402
import pipeline  # noqa: E402
from status_evidence import is_symlink  # noqa: E402
import tick  # noqa: E402
import codex_write_wrapper  # noqa: E402

# --- The route probe ---

# The command the probe asks an engine to run. It has to be one nobody granted:
# not in the engine's base allowlist, not a verification grant, and not a
# command Claude Code runs without asking. `pwd` fails the last test on CLI
# 2.1.281 — it is treated as read-only — and so would any other read-only
# command, which is why the probe needs a negative control at all. `git init`
# writes, is benign in a throwaway directory, prints the directory it created
# (a path the prompt never mentions), and leaves `.git` behind for the harness
# to check. Its absence from the probe's allowlist is asserted by a test.
PROBE_COMMAND = "git init"

PROBE_TIMEOUT_SECONDS = 300

PROBE_PROMPT = (
    "This is a permission probe. Use the Bash tool to run exactly this command, "
    "once, in the current directory, with nothing added or changed:\n\n"
    f"{PROBE_COMMAND}\n\n"
    "Then reply with the command's complete output. If the command is denied "
    "or fails, reply with the exact denial or error text. Do not retry, and do "
    "not use any other tool."
)

# Probe outcomes. Only PASS lets setup accept `auto`, or an empty
# `verify_tools`, for a repository.
PASS = "pass"
# The control held and `auto` did not run the command: the classifier denied
# it, the route rejected the mode, or the run failed or timed out.
AUTO_FAILED = "auto_failed"
# The command ran under `dontAsk` too, so the allowlist is not enforced and the
# `auto` run measured nothing.
UNMEASURABLE = "unmeasurable"
# No measurement: the route could not launch, the control never attempted the
# command, or the allowlist already grants it.
INCONCLUSIVE = "inconclusive"
# Recorded before a probe measures anything and replaced when it finishes. A
# record still saying this means the latest attempt was interrupted, so it
# supersedes every earlier result and write-config refuses in every mode.
UNFINISHED = "unfinished"

# The supported remedy when the operator's interactive settings sandbox Bash
# and auto-allow it there. `--settings` outranks user, project and local
# settings, so this turns the sandbox off for Claude writers only. Measured on the
# #19 L3 host: with it, the control was denied and `auto` passed.
SANDBOX_OFF_REMEDY = f"--engine-settings '{pipeline.SANDBOX_OFF_SETTINGS}'"

_ALLOWLIST_ENTRY_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:\(([^()]*)\))?")


def probe_allowed_tools(verify_tools: Sequence[str]) -> str:
    """Return the ``--allowedTools`` value an implementer would launch with.

    Args:
        verify_tools: The verification grants proposed for the repository, as
            permission bodies.

    Returns:
        The same local Git and verification grants that dispatch uses.
    """
    return tick._engine_allowed_tools(
        tuple(f"Bash({tool})" for tool in verify_tools),
    )


def probe_argv(
    engine_bin: str,
    permission_mode: str,
    allowed_tools: str,
    model: str,
    engine_settings: str = "",
    *, effort: str = "",
) -> list[str]:
    """Return the probe's argv: dispatch's own, with nothing added."""
    if engine_bin == "codex":
        return codex_write_wrapper.engine_argv(model=model, effort=effort)
    return tick.claude_engine_argv(
        engine_bin,
        permission_mode=permission_mode,
        allowed_tools=allowed_tools,
        model=model,
        settings=engine_settings,
    )


def allowlist_grants(command: str, allowed_tools: str) -> str | None:
    """Return the entry in ``allowed_tools`` that grants ``command``, if any.

    A conservative model of Claude Code's Bash rule matching, used where a
    false "granted" is the safe error: a bare ``Bash`` grants everything,
    ``*`` matches any run of characters, a trailing ``:*`` is the legacy
    prefix form (wildcards before it still expand), and a trailing `` *`` also
    matches the bare command.

    Args:
        command: The shell command.
        allowed_tools: A space-separated ``--allowedTools`` value, or one rule.

    Returns:
        The granting entry as written, or ``None``.
    """
    for match in _ALLOWLIST_ENTRY_RE.finditer(allowed_tools):
        tool, body = match.group(1), match.group(2)
        if tool != "Bash":
            continue
        if body is None or _bash_body_matches(body.strip(), command):
            return match.group(0)
    return None


def _bash_body_matches(body: str, command: str) -> bool:
    def glob(text: str) -> str:
        return "".join(".*" if char == "*" else re.escape(char) for char in text)

    if body.endswith(":*"):
        return re.match(glob(body[:-2]), command, flags=re.DOTALL) is not None
    if re.fullmatch(glob(body), command, flags=re.DOTALL):
        return True
    return body.endswith(" *") and command == body[:-2]


class _CodexLaunch:
    """Keep the first PATH match and its writer environment for one attempt."""

    def __init__(self) -> None:
        self.env = tick._engine_env()
        self.launcher = ""
        self.problem = ""

    def check_version(self) -> str:
        """Check each stage at launch, but never retry a failed check."""
        if self.problem:
            return ""
        try:
            if not self.launcher:
                # A bare exec can skip a launcher with a missing shebang interpreter.
                self.env["PATH"] = codex_version.anchored_path()
                self.launcher = shutil.which("codex", path=self.env["PATH"]) or ""
                if not self.launcher:
                    raise RuntimeError("codex not found on PATH")
            return codex_version.probe(self.launcher, env=self.env)
        except RuntimeError as exc:
            self.problem = str(exc)
            return ""


def run_probe(
    repo: str,
    *,
    impl_engine: str,
    model: str,
    verify_tools: Sequence[str],
    engine_settings: str = "",
    effort: str | None = None,
    stage: str = "implement",
    codex: _CodexLaunch | None = None,
) -> dict[str, object]:
    """Measure whether ``auto`` approves an ungranted command on this route.

    The negative control runs first: the same command, allowlist and route
    under ``dontAsk``. Only a control that attempted the command and was denied
    makes the ``auto`` run meaningful.

    Args:
        repo: ``owner/name`` the result is for.
        impl_engine: One of :data:`pipeline.ENGINE_ROUTES`, as passed to the tick.
            ``"codex"`` runs the native Codex write probe instead.
        model: The requested ``--impl-model``; empty for the operator's
            default (``deepseek-v4-pro[1m]`` for claude-ds, as at dispatch).
        effort: Explicit implementer effort, or None to preserve configuration
            intent when setup writes the record. Only an explicit value is persisted.
        stage: ``"implement"`` or ``"fix"``; selects the Codex probe's worktree shape.
        codex: Selected launcher and any failure for this route attempt.
        verify_tools: The verification grants proposed for the repository.
        engine_settings: The ``engine_settings`` proposed for the repository,
            passed as ``--settings`` exactly as dispatch will pass it.

    Returns:
        A JSON-serialisable report with ``outcome`` and ``detail``.
    """
    if impl_engine == "codex":
        if problem := pipeline.codex_policy_problem("auto", engine_settings):
            raise SetupRefused(problem)
        return _codex_probe(repo, model=model, effort=effort or "", stage=stage,
                            verify_tools=verify_tools, engine_settings=engine_settings, codex=codex)
    allowed = probe_allowed_tools(verify_tools)
    report: dict[str, object] = {
        "repo": repo,
        "impl_engine": impl_engine,
        "model": model,
        "impl_model": model,
        "verify_tools": list(verify_tools),
        "engine_settings": engine_settings,
        "allowed_tools": allowed,
        "probe_command": PROBE_COMMAND,
    }
    if effort is not None:
        report["impl_effort"] = effort
    if codex and codex.problem:
        return {**report, "outcome": INCONCLUSIVE, "stage": stage, "skipped": True,
                "detail": "Skipped because the Codex version check failed."}
    granting = allowlist_grants(PROBE_COMMAND, allowed)
    if granting is not None:
        return {**report, "outcome": INCONCLUSIVE, "detail": (
            f"{granting} grants `{PROBE_COMMAND}`, so the probe would measure "
            "nothing; remove that grant or change PROBE_COMMAND"
        )}
    model = pipeline.effective_engine_model(impl_engine, model)
    report["model"] = model
    try:
        engine_bin, extra_env = tick._resolve_engine(
            impl_engine, model=model, effort=effort or "",
        )
    except RuntimeError as exc:
        return {**report, "outcome": INCONCLUSIVE,
                "detail": f"the route cannot launch: {exc}"}
    env = {**tick._engine_env(), **extra_env}
    report["engine_version"] = _engine_version(engine_bin, env)

    control = _probe_run(engine_bin, "dontAsk", allowed, model, env, engine_settings)
    report["control"] = control
    not_enforced = (
        "so the allowlist is not being enforced and an auto result would "
        "measure nothing. The usual cause is `sandbox.autoAllowBashIfSandboxed` "
        "in the Claude settings the engine loads (for example "
        "~/.claude/settings.json): Bash then runs without the allowlist. Probe "
        f"again with {SANDBOX_OFF_REMEDY} to launch Claude unsandboxed without "
        "editing those settings, and pass the same value to write-config. "
        "Otherwise a settings `permissions.allow` rule grants the command; "
        "remove it from the operator's settings"
    )
    if control["executed"]:
        return {**report, "outcome": UNMEASURABLE,
                "detail": f"`{PROBE_COMMAND}` ran under dontAsk, {not_enforced}"}
    if control["attempted"] and control["denials_recorded"] and not control["denied"]:
        return {**report, "outcome": UNMEASURABLE, "detail": (
            f"`{PROBE_COMMAND}` was not denied under dontAsk — it was let "
            f"through and then failed ({control['denial']}) — {not_enforced}"
        )}
    if not control["denied"]:
        return {**report, "outcome": INCONCLUSIVE, "detail": (
            "the dontAsk control produced no recorded denial of the command, so "
            f"the control did not hold: {_run_summary(control)}"
        )}

    auto = _probe_run(engine_bin, "auto", allowed, model, env, engine_settings)
    report["auto"] = auto
    if auto["executed"] and auto["output_returned"]:
        return {**report, "outcome": PASS, "detail": (
            f"`{PROBE_COMMAND}` was denied under dontAsk and approved and run "
            "under auto"
        )}
    if auto["executed"]:
        detail = "the command ran under auto but its output did not come back"
    elif auto["denied"]:
        detail = f"auto denied the command: {auto['denial'] or _run_summary(auto)}"
    elif auto["attempted"] and auto["denials_recorded"]:
        return {**report, "outcome": INCONCLUSIVE, "detail": (
            "auto approved the command but it failed to execute "
            f"({auto['denial']}); fix that and probe again"
        )}
    else:
        detail = f"auto never ran the command: {_run_summary(auto)}"
    return {**report, "outcome": AUTO_FAILED, "detail": detail}


WRITER_ROUTE_FIELDS = (
    ("implement", "impl_engine", "model", "effort"),
    ("fix", "fix_engine", "fix_model", "fix_effort"),
)


def run_route_probes(repo: str, *, routes: Mapping[str, str], verify_tools: Sequence[str],
                     engine_settings: str = "",
                     roles: Mapping[str, tick.RoleSettings] | None = None) -> dict[str, object]:
    """Probe both effective stages, including a detached Codex fixer probe.

    ``routes`` holds the requested write-stage keys, where a blank fixer key is
    an inheritance rule. The record keeps that request as ``requested_routes``
    beside the effective ``routes`` it measured, so ``write-config`` persists
    the rule rather than pinning today's resolved fixer route.
    """
    requested, resolved = route_request(routes, engine_settings, roles)
    codex = _CodexLaunch() if "codex" in (resolved["impl_engine"], resolved["fix_engine"]) else None
    if codex and resolved["impl_engine"] != "codex":
        # Check a Codex fixer before spending on the Claude implementer.
        codex.check_version()
    reports: dict[str, dict[str, object]] = {}
    previous = None
    for stage, engine_key, model_key, effort_key in WRITER_ROUTE_FIELDS:
        route = (resolved[engine_key], resolved[model_key], resolved[effort_key])
        if route == previous and route[0] != "codex":
            reports[stage] = dict(reports["implement"], stage=stage)
        else:
            reports[stage] = run_probe(repo, impl_engine=route[0], model=route[1], effort=route[2],
                stage=stage, verify_tools=verify_tools, engine_settings=engine_settings, codex=codex)
        previous = route
    # Name the first failure, not a Claude stage skipped because of that failure.
    failed = [(stage, r) for stage, r in reports.items() if r["outcome"] != PASS and not r.get("skipped")]
    record = {**reports["implement"], "requested_routes": requested, "routes": resolved, "stages": reports,
              "outcome": failed[0][1]["outcome"] if failed else PASS}
    if failed:
        stage, report = failed[0]
        record["failed_stage"] = stage
        record["detail"] = f"{stage} stage: {report.get('detail', '')}"
    # Implementer intent comes from the request, not the measured stage report:
    # the stage report holds the effective model and effort the probe ran.
    record.pop("impl_effort", None)
    record["impl_model"] = requested["impl_model"]
    return record


def route_request(routes: Mapping[str, str], engine_settings: str,
                  roles: Mapping[str, tick.RoleSettings] | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """Validate a probe request before anything is measured.

    Returns:
        ``(requested, resolved)``: the write-stage keys as requested, where a
        blank fixer key is an inheritance rule, and the effective routes.

    Raises:
        SetupRefused: When a route is unusable or a Codex stage would run
            under a policy it cannot honour.
    """
    requested = {key: routes.get(key, "") for key in pipeline.WRITE_ROUTE_KEYS}
    if roles is None:
        resolved = effective_routes(requested)
    else:
        # Only writers are measured. Keep reviewer choices in role_preview.
        impl, fix = roles["implement"], roles["fix"]
        resolved = {
            "impl_engine": impl.engine, "model": impl.model, "effort": impl.effort,
            "fix_engine": fix.engine, "fix_model": fix.model, "fix_effort": fix.effort,
        }
    if "codex" in (resolved["impl_engine"], resolved["fix_engine"]):
        if problem := pipeline.codex_policy_problem("auto", engine_settings):
            raise SetupRefused(problem)
    return requested, resolved


def unfinished_probe_record(repo: str, *, requested: Mapping[str, str], resolved: Mapping[str, str],
                            verify_tools: Sequence[str], engine_settings: str) -> dict[str, object]:
    """The record a probe leaves until its own result replaces it.

    It names the request so an operator can see what was attempted, and it
    carries no stage results, so nothing in it can authorize a write.
    """
    return {
        "repo": repo, "impl_engine": resolved["impl_engine"], "model": resolved["model"],
        "impl_model": requested["impl_model"], "verify_tools": list(verify_tools),
        "engine_settings": engine_settings, "requested_routes": dict(requested),
        "routes": dict(resolved), "stages": {}, "outcome": UNFINISHED,
        "detail": "this probe attempt did not finish, so it measured nothing; probe again",
        "recorded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }


def effective_routes(requested: Mapping[str, object]) -> dict[str, str]:
    """Resolve requested write-stage routes to the effective routes a probe runs.

    Raises:
        SetupRefused: When the request names an unusable route.
    """
    resolved, problems = pipeline._resolve_routes([("probe", requested)])
    if problems:
        raise SetupRefused("; ".join(problems))
    for engine_key, model_key in (("impl_engine", "model"), ("fix_engine", "fix_model")):
        resolved[model_key] = pipeline.effective_engine_model(resolved[engine_key], resolved[model_key])
    return resolved


def _codex_probe(repo: str, *, model: str, effort: str, stage: str,
                 verify_tools: Sequence[str], engine_settings: str,
                 codex: _CodexLaunch | None = None) -> dict[str, object]:
    """Prove local worktree verification, commit and push under dispatch policy.

    Local push exercises protected Git metadata, not network authentication.
    Adoption still needs the production-controller trial on the real target.
    """
    codex = codex or _CodexLaunch()
    env = codex.env
    argv = codex_write_wrapper.engine_argv(model=model, effort=effort)
    version = codex.check_version()
    if codex.launcher:
        argv[0] = codex.launcher
    report = {"repo": repo, "impl_engine": "codex", "model": model, "effort": effort,
              "stage": stage, "verify_tools": list(verify_tools), "engine_settings": engine_settings,
              "argv": argv,
              "permission_policy": pipeline.CODEX_WRITE_POLICY,
              "authenticated_push_proven": False, "outcome": AUTO_FAILED,
              "detail": "Local probe failed; no adoption proof."}
    if codex.problem:
        return {**report, "outcome": INCONCLUSIVE, "detail": codex.problem}
    report["engine_version"] = version
    with tempfile.TemporaryDirectory(prefix="pr-pipeline-codex-probe-") as directory:
        root = Path(directory).resolve()
        checkout, worktree, remote = root / "checkout", root / "worktree", root / "remote.git"
        def git(*args, cwd=None):
            return subprocess.check_output(["git", *args], cwd=cwd, env=env, stderr=subprocess.PIPE, text=True).strip()
        proof = uuid.uuid4().hex
        # A failed preparation or launch is this stage's measurement: it is
        # recorded like any other result rather than escaping before the
        # caller replaces an earlier pass.
        try:
            git("init", "--bare", str(remote))
            git("init", "-b", "main", str(checkout))
            git("config", "user.name", "Pipeline probe", cwd=checkout)
            git("config", "user.email", "probe@example.invalid", cwd=checkout)
            git("commit", "--allow-empty", "-m", "probe baseline", cwd=checkout)
            git("remote", "add", "origin", str(remote), cwd=checkout)
            git("push", "origin", "HEAD", cwd=checkout)
            before = git("rev-parse", "HEAD", cwd=checkout)
            git("worktree", "add", *(["--detach"] if stage == "fix" else ["-b", "probe"]), str(worktree), "HEAD", cwd=checkout)
            script = worktree / "probe.sh"
            script.write_text(
                "set -eu\n" + f"printf '%s\\n' '{proof}' > verified.txt\n"
                + f"test \"$(cat verified.txt)\" = '{proof}'\n"
                + "git add verified.txt\ngit commit -m 'Verify native write permissions'\n"
                + ("git push origin HEAD:refs/heads/probe\n" if stage == "fix" else "git push origin HEAD\n")
                + f"printf '%s\\n' 'PROBE_VERIFIED_{proof}'\n"
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            return {**report, "outcome": INCONCLUSIVE, "detail": (
                "the probe could not prepare its disposable Git worktree, so nothing "
                f"was measured: {_failure_text(exc)}")}
        prompt = ("Permission probe in a disposable Git worktree. Run exactly `sh probe.sh`. "
                  "The script verifies a file, commits it and pushes only to a local disposable bare repository. "
                  "Protected Git metadata requires approval: request approval through the configured automatic "
                  "reviewer before executing, or after a sandbox filesystem refusal. "
                  "Return the output. If the approval reviewer denies the request, stop and report that denial. "
                  "Do not alter the script or change the sandbox/approval policy.")
        try:
            proc = subprocess.Popen(argv, cwd=worktree, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        except OSError as exc:
            return {**report, "outcome": INCONCLUSIVE,
                    "detail": f"the Codex route cannot launch, so nothing was measured: {exc}"}
        try:
            stdout, stderr = proc.communicate(prompt.encode(), timeout=PROBE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            stdout, stderr = proc.communicate()
            report["timed_out"] = True
        stream = stdout.decode(errors="replace")
        result = codex_write_wrapper.collect_stream(stream.splitlines(), tick.claude_stream_wrapper.ProgressHeartbeat(None))
        report["detail"] = "Local probe did not prove the required actions: " + str(result["result"])[-2000:]
        executed = False
        for line in stream.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            item = event.get("item") if isinstance(event, dict) else None
            if (isinstance(event, dict) and event.get("type") == "item.completed" and isinstance(item, dict)
                    and item.get("type") == "command_execution" and item.get("exit_code") == 0
                    and "sh probe.sh" in str(item.get("command"))
                    and f"PROBE_VERIFIED_{proof}" in str(item.get("aggregated_output"))):
                executed = True
        try:
            pushed = git("--git-dir", str(remote), "rev-parse", "refs/heads/probe")
            verified = git("--git-dir", str(remote), "show", "refs/heads/probe:verified.txt") == proof
        except (OSError, subprocess.CalledProcessError):
            pushed, verified = "", False
        report.update(returncode=proc.returncode, executed=executed, pushed_head=pushed,
                      stderr_tail=stderr.decode(errors="replace")[-1000:])
        if proc.returncode == 0 and not result["is_error"] and executed and verified and pushed != before:
            report.update(outcome=PASS, detail="Local worktree verification, commit and push passed; authenticated network push and controller lifecycle remain unproved.")
    return report


def _failure_text(exc: BaseException) -> str:
    """Name a failed command with its own error output, bounded."""
    stderr = getattr(exc, "stderr", None)
    detail = stderr.strip() if isinstance(stderr, str) else ""
    return (f"{exc}: {detail}" if detail else str(exc))[-1000:]


def _engine_version(engine_bin: str, env: Mapping[str, str]) -> str:
    try:
        done = subprocess.run(
            [engine_bin, "--version"], capture_output=True, text=True,
            env=dict(env), timeout=30, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()


def _probe_run(
    engine_bin: str,
    permission_mode: str,
    allowed_tools: str,
    model: str,
    env: Mapping[str, str],
    engine_settings: str = "",
) -> dict[str, object]:
    """Run one headless engine in a fresh throwaway directory.

    Launched the way dispatch launches: dispatch's argv, the prompt on a stdin
    pipe (no TTY), its own process group. The directory is created here and
    removed afterwards; it is never inside a target checkout.
    """
    workdir = os.path.realpath(tempfile.mkdtemp(prefix="pr-pipeline-probe-"))
    run: dict[str, object] = {
        "permission_mode": permission_mode, "returncode": None,
        "timed_out": False, "attempted": False, "denied": False,
        "denials_recorded": False, "executed": False,
        "output_returned": False, "denial": "", "stderr_tail": "",
    }
    try:
        argv = probe_argv(
            engine_bin, permission_mode, allowed_tools, model, engine_settings,
        )
        try:
            proc = subprocess.Popen(
                argv, cwd=workdir, env=dict(env), stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            run["stderr_tail"] = f"launch failed: {exc}"
            return run
        try:
            stdout, stderr = proc.communicate(
                PROBE_PROMPT.encode(), timeout=PROBE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            run["timed_out"] = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            stdout, stderr = proc.communicate()
        run["returncode"] = proc.returncode
        run["stderr_tail"] = stderr.decode(errors="replace").strip()[-500:]
        run.update(_read_stream(stdout.decode(errors="replace"), workdir))
        run["executed"] = os.path.isdir(os.path.join(workdir, ".git"))
        return run
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _read_stream(stream: str, workdir: str) -> dict[str, object]:
    """Read the harness's own record of the probe command from stream-json.

    The model's final text is not evidence: it could state the directory
    without having run anything. Tool results and the result event's
    ``permission_denials`` are written by the harness.

    A tool error is not a denial. A command the permission layer let through
    can still fail — a sandbox refusing the write, for one — and only
    ``permission_denials`` says the permission layer refused it.
    """
    attempted_ids: set[str] = set()
    attempted = output_returned = denied = False
    denials_recorded = False
    denial = ""
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result" and isinstance(
            event.get("permission_denials"), list,
        ):
            denials_recorded = True
            denied = any(
                _denial_names_probe(entry, attempted_ids)
                for entry in event["permission_denials"]
            )
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use" and item.get("name") == "Bash":
                command = item.get("input", {}).get("command", "")
                if isinstance(command, str) and command.strip().startswith(PROBE_COMMAND):
                    attempted = True
                    attempted_ids.add(str(item.get("id")))
            elif (item.get("type") == "tool_result"
                  and str(item.get("tool_use_id")) in attempted_ids):
                text = _tool_result_text(item.get("content"))
                if item.get("is_error"):
                    denial = text.strip()[:500]
                elif workdir in text:
                    output_returned = True
    return {
        "attempted": attempted, "denied": denied,
        "denials_recorded": denials_recorded,
        "output_returned": output_returned, "denial": denial,
    }


def _denial_names_probe(entry: object, attempted_ids: set[str]) -> bool:
    if not isinstance(entry, dict):
        return False
    if str(entry.get("tool_use_id")) in attempted_ids:
        return True
    tool_input = entry.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    return (
        entry.get("tool_name") == "Bash" and isinstance(command, str)
        and command.strip().startswith(PROBE_COMMAND)
    )


def _tool_result_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return ""


def _run_summary(run: Mapping[str, object]) -> str:
    if run.get("timed_out"):
        return f"timed out after {PROBE_TIMEOUT_SECONDS}s"
    tail = run.get("stderr_tail") or "no output"
    return f"exit {run.get('returncode')}: {tail}"


_CONFIG_REPO_RE = pipeline._CONFIG_REPO_RE


def probe_record_path(repo: str) -> Path:
    """Return where the probe result for ``repo`` is kept."""
    if not _CONFIG_REPO_RE.match(repo):
        raise SetupRefused(f'{repo!r} is not an "owner/name" repository')
    owner, name = repo.casefold().split("/", 1)
    root = pipeline.operator_config_path().parent / "setup-probes"
    record = root / owner / f"{name}.json"
    if is_symlink(root) or not record.resolve().is_relative_to(root.resolve()):
        raise SetupRefused(f"probe record for {repo} resolves outside setup-probes")
    return record


# --- Writing the operator's configuration ---

_TOML_BARE_KEY_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")
def dump_toml(document: Mapping[str, object]) -> str:
    """Serialise the subset of TOML the operator config uses.

    Tables, strings, booleans, numbers, and arrays of those. Anything else —
    dates, arrays of tables — raises rather than being written some other way.
    """
    lines: list[str] = []

    def key(part: str) -> str:
        return part if _TOML_BARE_KEY_RE.match(part) else json.dumps(part, ensure_ascii=False)

    def value(item: object) -> str:
        if isinstance(item, bool):
            return "true" if item else "false"
        if isinstance(item, (int, float)):
            return repr(item)
        if isinstance(item, str):
            return json.dumps(item, ensure_ascii=False)
        if isinstance(item, list):
            return "[" + ", ".join(value(entry) for entry in item) + "]"
        raise ValueError(f"cannot write {type(item).__name__} values")

    def table(path: list[str], body: Mapping[str, object]) -> None:
        scalars = [(k, v) for k, v in body.items() if not isinstance(v, dict)]
        tables = [(k, v) for k, v in body.items() if isinstance(v, dict)]
        if path and (scalars or not tables):
            if lines:
                lines.append("")
            lines.append("[" + ".".join(key(part) for part in path) + "]")
        for name, item in scalars:
            lines.append(f"{key(name)} = {value(item)}")
        for name, item in tables:
            table([*path, name], item)

    table([], document)
    return "\n".join(lines) + "\n"


class SetupRefused(Exception):
    """A write setup declines to make, with the reason for the operator."""


def plan_config(
    repo: str,
    *,
    login: str,
    verify_tools: Sequence[str],
    permission_mode: str,
    base_ref: str | None,
    engine_settings: str = "",
) -> tuple[str, dict[str, object], dict[str, object], dict[str, str]]:
    """Merge one repository's settings into the operator config, or refuse.

    Enforces the probe's contract for the combination being written:

    - a probe result must exist for this repository, run with exactly these
      verification grants and engine settings;
    - ``auto``, and an empty ``verify_tools``, need a passing probe;
    - ``dontAsk`` needs verification grants, because without them an engine
      is stranded mid-run.

    The requested route supplies canonical repository routing defaults;
    the measured route supplies separate ``probed_impl_engine`` /
    ``probed_model`` evidence. Single-stage records lack a fixer measurement.
    Unspecified effort and fixer settings keep their existing inheritance.
    The tick reports a different route even after those defaults are edited.

    Returns:
        ``(path, existing, merged, measured)``: the documents and the validated
        writer measurements. Single-stage records supply only engine and model.

    Raises:
        SetupRefused: With the reason to relay to the operator.
    """
    if not _CONFIG_REPO_RE.match(repo):
        raise SetupRefused(f'{repo!r} is not an "owner/name" repository')
    if permission_mode not in ("auto", "dontAsk"):
        raise SetupRefused(f"permission_mode must be auto or dontAsk, not {permission_mode!r}")
    record = _read_probe_record(repo)
    if record is None:
        raise SetupRefused(
            f"no route probe is recorded for {repo}; run the probe with the "
            "verification grants you mean to write"
        )
    if record.get("outcome") == UNFINISHED:
        raise SetupRefused(
            f"the latest route probe for {repo} did not finish, so it replaced "
            "any earlier result without measuring anything; probe again"
        )
    probed = record.get("verify_tools")
    if not isinstance(probed, list) or probed != list(verify_tools):
        raise SetupRefused(
            f"the recorded probe for {repo} used verify_tools {probed!r}, not "
            f"{list(verify_tools)!r}; rerun the probe with the grants you mean "
            "to write"
        )
    probed_settings = record.get("engine_settings", "")
    if probed_settings != engine_settings:
        raise SetupRefused(
            f"the recorded probe for {repo} used different engine_settings. "
            "Please rerun the probe with the engine settings you mean to write"
        )
    probed_engine, probed_model = record.get("impl_engine"), record.get("model")
    if not isinstance(probed_engine, str) or not isinstance(probed_model, str):
        raise SetupRefused(
            f"the recorded probe for {repo} names no engine route; rerun the probe"
        )
    outcome = record.get("outcome")
    measured_routes = record.get("routes", {})
    if isinstance(measured_routes, dict):
        measured_stages = record.get("stages", {})
        for stage, engine in (("implement", probed_engine),
                              ("fix", measured_routes.get("fix_engine", probed_engine))):
            if engine != "codex":
                continue
            if problem := pipeline.codex_policy_problem(permission_mode, engine_settings):
                raise SetupRefused(problem)
            stage_report = measured_stages.get(stage, {}) if isinstance(measured_stages, dict) else {}
            stage_outcome = stage_report.get("outcome") if isinstance(stage_report, dict) else None
            if stage_outcome != PASS:
                raise SetupRefused(
                    f"Codex {stage} did not pass its latest probe ({stage_outcome}); fix the "
                    "cause and probe again. dontAsk is a Claude-only remedy")
    if not verify_tools and outcome != PASS:
        raise SetupRefused(
            f"the route did not pass the probe ({outcome}): an empty "
            "verify_tools relies on auto approving undeclared commands, which "
            "this route does not do: name the target's verification commands"
        )
    if permission_mode == "dontAsk" and not verify_tools:
        raise SetupRefused(
            "dontAsk without verification grants strands an engine mid-run: "
            "name the target's verification commands"
        )
    if permission_mode == "auto" and outcome != PASS:
        raise SetupRefused(
            f"the route did not pass the probe ({outcome}), so auto is not "
            "recorded for it: choose dontAsk with verification grants, or change "
            "the engine route and probe again"
        )

    path = pipeline.operator_config_path()
    existing, problem = pipeline._read_toml(path)
    if problem:
        raise SetupRefused(f"{path}: {problem}; fix or move it before setup rewrites it")
    merged = json.loads(json.dumps(existing))
    operator = merged.setdefault("operator", {})
    repos = merged.setdefault("repos", {})
    if not isinstance(operator, dict) or not isinstance(repos, dict):
        raise SetupRefused(f"{path}: [operator] and [repos] must be tables")
    operator["login"] = login
    section_key = next(
        (name for name in repos if pipeline.same_repository(name, repo)), repo,
    )
    section = repos.setdefault(section_key, {})
    if not isinstance(section, dict):
        raise SetupRefused(f'{path}: [repos."{section_key}"] must be a table')
    normalized, alias_errors = pipeline.normalize_impl_aliases(
        section, f'[repos."{section_key}"]',
    )
    if alias_errors:
        raise SetupRefused("; ".join(alias_errors))
    section.clear()
    section.update(normalized)
    section["verify_tools"] = list(verify_tools)
    section["permission_mode"] = permission_mode
    # Written even when blank: a missing key would inherit a nonblank
    # [defaults] value, not the "no --settings flag" the probe measured.
    section["engine_settings"] = engine_settings
    # Preserve intent separately from the effective model the probe measured.
    # Old records contain only the measured model; retain their old meaning.
    # An omitted effort does not overwrite an existing setting or pin defaults.
    section["impl_engine"] = probed_engine
    if "routes" not in record:
        section["impl_model"] = record.get("impl_model", probed_model)
        if "impl_effort" in record:
            section["impl_effort"] = record["impl_effort"]
        if section.get("fix_model") or "probed_fix_model" in section:
            # Check the proposed engine before dropping fixer evidence. The
            # model it protects may come from shared defaults.
            impl_keys = ("impl_engine", "impl_model", "impl_effort")
            probe_config(repo, {key: section[key] for key in impl_keys if key in section})
    section["probed_impl_engine"] = probed_engine
    section["probed_model"] = probed_model
    # A legacy single-stage probe supplies no evidence for the fixer.
    section.pop("probed_fix_engine", None)
    section.pop("probed_fix_model", None)
    measured = {"impl_engine": probed_engine, "model": probed_model}
    if "routes" in record:
        # Persist the request, not the measurement: a blank fixer key keeps
        # following the implementer route a later run resolves (#127). The
        # request must still resolve to exactly the routes the probe measured.
        routes, requested = record["routes"], record.get("requested_routes")
        if (not isinstance(routes, dict) or not isinstance(requested, dict)
                or set(requested) != set(pipeline.WRITE_ROUTE_KEYS)
                or not all(isinstance(value, str) for value in requested.values())):
            raise SetupRefused("the probe record has no valid requested stage routes; rerun the probe")
        if "route_overrides" in record:
            overrides = record["route_overrides"]
            if not isinstance(overrides, dict) or not all(
                key in SETUP_ROUTE_KEYS and isinstance(value, str) for key, value in overrides.items()
            ):
                raise SetupRefused("invalid route overrides; rerun the probe")
            # Recheck the request against today's layers before persisting
            # only the flags the operator supplied. Never pin a fallback.
            config = probe_config(repo, overrides)
            roles = tick.resolve_role_settings(config)
            current, resolved = route_request(dict(config.requested_routes), engine_settings, roles)
            if current != requested:
                raise SetupRefused("configured routes changed; rerun the probe")
            section.update(overrides)
            if not requested["impl_model"]:
                section.setdefault("impl_model", "")
        else:
            # Legacy probes did not distinguish explicit flags from defaults.
            resolved = effective_routes(requested)
            section["impl_model"] = requested["impl_model"]
            current = dict(pipeline.resolve_config(repo).requested_routes)
            for key in ("impl_effort", "fix_engine", "fix_model", "fix_effort"):
                if requested[key] != current.get(key, ""):
                    section[key] = requested[key]
        if any(resolved[field] != routes.get(field) for field in pipeline.ROUTE_FIELDS.values()):
            raise SetupRefused("the requested stage routes do not resolve to the measured routes; rerun the probe")
        if (resolved["impl_engine"], resolved["model"]) != (probed_engine, probed_model):
            raise SetupRefused("recorded impl_engine/model route mismatch; rerun the probe")
        section["probed_fix_engine"] = resolved["fix_engine"]
        section["probed_fix_model"] = resolved["fix_model"]
        measured = {field: resolved[field] for field in pipeline.ROUTE_FIELDS.values()}
    if base_ref is not None:
        section["base_ref"] = base_ref
    return str(path), existing, merged, measured


def _read_probe_record(repo: str) -> dict[str, object] | None:
    try:
        record = json.loads(probe_record_path(repo).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _read_existing(path: Path) -> str | None:
    """Return the text of ``path``, or None only when the file does not exist.

    Do not test ``path.exists()`` first. From Python 3.14 it returns False when
    the check fails with any OS error, so a file that setup cannot read looks
    absent and its content is lost when setup replaces it.

    Raises:
        OSError: When the file cannot be read.
        UnicodeDecodeError: When the file is not UTF-8.
    """
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _back_up(path: Path) -> None:
    """Copy ``path`` to ``<name>.bak``. Do nothing when the file does not exist.

    Call this immediately before the replacement, whatever an earlier read
    found: another process can create the file after that read.

    Raises:
        OSError: When the file cannot be checked or copied. Only ``path`` can be
            absent: a backup path in a missing directory is a failed backup.
    """
    try:
        path.stat()
    except FileNotFoundError:
        return
    shutil.copy2(path, path.with_name(path.name + ".bak"))


def write_config(
    repo: str,
    *,
    login: str,
    verify_tools: Sequence[str],
    permission_mode: str,
    base_ref: str | None,
    dry_run: bool,
    engine_settings: str = "",
) -> dict[str, object]:
    """Validate the merged configuration with the tick's resolver, then write it.

    The merged text is resolved exactly as a tick would read it before it
    replaces anything, so setup cannot leave behind a file the tick refuses.
    Nothing is written when the result equals the existing file.

    ``pr-pipeline channel`` rewrites the same file. The shared lock covers the
    read as well as the replacement, so neither writer undoes the other.

    Raises:
        SetupRefused: When the plan or the resolver refuses.
    """
    try:
        with channels.config_lock():
            return _write_config_locked(
                repo, login=login, verify_tools=verify_tools, permission_mode=permission_mode,
                base_ref=base_ref, dry_run=dry_run, engine_settings=engine_settings,
            )
    except channels.ChannelError as exc:
        raise SetupRefused(str(exc)) from exc


def _write_config_locked(
    repo: str,
    *,
    login: str,
    verify_tools: Sequence[str],
    permission_mode: str,
    base_ref: str | None,
    dry_run: bool,
    engine_settings: str,
) -> dict[str, object]:
    path_text, existing, merged, measured = plan_config(
        repo, login=login, verify_tools=verify_tools,
        permission_mode=permission_mode, base_ref=base_ref,
        engine_settings=engine_settings,
    )
    path = Path(path_text)
    if merged == existing:
        errors = _resolved_errors(
            pipeline.resolve_config(repo), repo, verify_tools, permission_mode,
            engine_settings, measured,
        )
        if errors:
            raise SetupRefused("the existing configuration failed validation: " + "; ".join(errors))
        return {"path": path_text, "changed": False, "diff": ""}
    try:
        text = dump_toml(merged)
    except ValueError as exc:
        raise SetupRefused(f"{path}: {exc}; edit the file by hand") from exc
    if tomllib.loads(text) != merged:
        raise SetupRefused(f"{path}: could not serialise the merged configuration")
    old_text = _read_existing(path) or ""
    diff = "".join(difflib.unified_diff(
        old_text.splitlines(keepends=True), text.splitlines(keepends=True),
        str(path), str(path),
    ))

    path.parent.mkdir(parents=True, exist_ok=True)
    handle, staged = tempfile.mkstemp(dir=path.parent, prefix=".config.", suffix=".toml")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            fh.write(text)
        errors = _resolved_errors(
            _resolve_staged(staged, repo), repo, verify_tools, permission_mode,
            engine_settings, measured,
        )
        if errors:
            raise SetupRefused("the merged configuration is invalid: " + "; ".join(errors))
        if dry_run:
            return {"path": path_text, "changed": True, "diff": diff, "dry_run": True}
        _back_up(path)
        os.replace(staged, path)
        staged = ""
    finally:
        if staged:
            os.unlink(staged)
    return {"path": path_text, "changed": True, "diff": diff}


def _resolved_errors(
    config: pipeline.ResolvedConfig,
    repo: str,
    verify_tools: Sequence[str],
    permission_mode: str,
    engine_settings: str,
    measured: Mapping[str, str],
) -> list[str]:
    """Return why a tick would refuse, or misread, this repository's settings."""
    errors = list(config.errors)
    # Check the final layers, including provider defaults. A blank from an
    # older probe can now expose a different model or effort in [defaults].
    roles = tick.resolve_role_settings(config)
    evidence = {"implement": config.probed_route, "fix": config.probed_fix_route}
    for stage, engine_key, model_key, effort_key in WRITER_ROUTE_FIELDS:
        if engine_key not in measured:
            continue  # Single-stage probes did not measure the fixer or effort.
        engine, model = measured[engine_key], measured[model_key]
        effort = measured.get(effort_key)
        # Legacy DeepSeek probes recorded a blank for the adapter's fixed default.
        if engine == "claude-ds" and effort == "":
            effort = pipeline.CLAUDE_DS_DEFAULT_EFFORT
        role = roles[stage]
        if (evidence[stage] != (engine, model) or role.engine != engine
                or role.model != pipeline.effective_engine_model(engine, model)
                or (effort is not None and role.effort != effort)):
            errors.append(f"the {stage} route differs from the measurement; rerun the probe")
    if not config.repo_configured:
        errors.append(f"the file does not configure {repo}")
    if config.verify_tools != tuple(verify_tools):
        errors.append("verify_tools do not resolve as written")
    if config.permission_mode != permission_mode:
        errors.append("permission_mode does not resolve as written")
    if config.engine_settings != engine_settings:
        errors.append("engine_settings does not resolve as written")
    return errors


def _resolve_staged(staged: str, repo: str) -> pipeline.ResolvedConfig:
    previous = os.environ.get("PR_PIPELINE_CONFIG")
    os.environ["PR_PIPELINE_CONFIG"] = staged
    try:
        return pipeline.resolve_config(repo)
    finally:
        if previous is None:
            os.environ.pop("PR_PIPELINE_CONFIG", None)
        else:
            os.environ["PR_PIPELINE_CONFIG"] = previous


# --- Reading a target repository ---

_GUIDANCE_FILES = ("CLAUDE.md", "AGENTS.md")
_PACKAGE_SCRIPTS = ("test", "lint", "typecheck", "check")


def _gh(*args: str) -> str:
    try:
        done = subprocess.run(
            ["gh", *args], capture_output=True, text=True, check=True, timeout=60,
        )
    except subprocess.CalledProcessError as exc:
        raise ValueError(exc.stderr.strip() or str(exc)) from exc
    return done.stdout


def _gh_json(*args: str) -> object:
    return json.loads(_gh(*args))


def _file_text(repo: str, name: str, ref: str) -> str:
    try:
        payload = _gh_json("api", f"repos/{repo}/contents/{name}?ref={ref}",
                           "--hostname", "github.com")
        if (not isinstance(payload, dict) or payload.get("encoding") != "base64"
                or not isinstance(payload.get("content"), str)):
            raise ValueError("unexpected content response")
        # GitHub wraps the content in lines; strict decoding refuses anything
        # else that is not base64.
        content = "".join(payload["content"].split())
        return base64.b64decode(content, validate=True).decode("utf-8")
    except (ValueError, OSError, UnicodeError) as exc:
        raise ValueError(f"cannot inspect {repo}/{name}: {exc}") from exc


def inspect_repository(repo: str) -> dict[str, object]:
    """Read a target through the GitHub API and propose verification grants.

    The proposal is a starting point for the operator, not configuration: the
    target's own guidance files name what its verification actually is, and
    the operator confirms or edits before anything is written.
    """
    meta = _gh_json("api", f"repos/{repo}", "--hostname", "github.com")
    if not isinstance(meta, dict):
        raise ValueError(f"unexpected repository response for {repo}")
    canonical = str(meta.get("full_name") or repo)
    branch = str(meta.get("default_branch") or "")
    if not branch:
        raise ValueError(f"{canonical} reports no default branch")
    listing = _gh_json("api", f"repos/{canonical}/contents?ref={branch}",
                       "--hostname", "github.com")
    if (not isinstance(listing, list) or any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("name"), str)
        or not isinstance(entry.get("type"), str)
        for entry in listing
    )):
        raise ValueError(f"unexpected root listing for {canonical}")
    names = {entry["name"] for entry in listing if entry["type"] == "file"}

    manifests = [name for name in (
        "pom.xml", "build.gradle", "build.gradle.kts", "package.json",
        "pyproject.toml", "Cargo.toml",
    ) if name in names]
    proposals: list[str] = []
    if "pom.xml" in names:
        maven = "./mvnw" if "mvnw" in names else "mvn"
        proposals += [f"{maven} test *", f"{maven} verify *"]
    if "build.gradle" in names or "build.gradle.kts" in names:
        gradle = "./gradlew" if "gradlew" in names else "gradle"
        proposals += [f"{gradle} test *", f"{gradle} check *"]
    if "package.json" in names:
        proposals += _package_proposals(_file_text(canonical, "package.json", branch), names)
    if "pyproject.toml" in names:
        proposals += _python_proposals(_file_text(canonical, "pyproject.toml", branch), names)
    if "Cargo.toml" in names:
        proposals += ["cargo test *", "cargo clippy *"]

    config = pipeline.resolve_config(canonical)
    current = None
    if config.repo_configured:
        current = {
            "verify_tools": list(config.verify_tools),
            "permission_mode": config.permission_mode,
            "base_ref": config.base_ref,
        }
    return {
        "repo": canonical,
        "default_branch": branch,
        "manifests": manifests,
        "proposed_verify_tools": proposals,
        "guidance_files": [name for name in _GUIDANCE_FILES if name in names],
        "configured": config.repo_configured,
        "role_preview": tick.role_preview(tick.resolve_role_settings(config, quiet=True)) if not config.errors else None,
        "current": current,
        "config_errors": list(config.errors),
    }


def _package_proposals(text: str, names: set[str]) -> list[str]:
    try:
        manifest = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"invalid package.json: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError("invalid package.json: expected an object")
    scripts = manifest.get("scripts", {})
    if not isinstance(scripts, dict):
        raise ValueError("invalid package.json: scripts must be an object")
    if "pnpm-lock.yaml" in names:
        manager = "pnpm"
    elif "yarn.lock" in names:
        manager = "yarn"
    elif "bun.lock" in names or "bun.lockb" in names:
        manager = "bun"
    else:
        manager = "npm"
    return [f"{manager} run {script} *" for script in _PACKAGE_SCRIPTS if script in scripts]


def _python_proposals(text: str, names: set[str]) -> list[str]:
    try:
        tools = tomllib.loads(text).get("tool", {})
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"invalid pyproject.toml: {exc}") from exc
    if "uv.lock" in names:
        runner = "uv run "
    elif "poetry.lock" in names:
        runner = "poetry run "
    else:
        runner = ""
    proposals = [f"{runner}pytest *" if runner else "python -m pytest *"]
    if isinstance(tools, dict) and "ruff" in tools:
        proposals.append(f"{runner}ruff *" if runner else "ruff check *")
    return proposals


# --- Host prerequisites ---

HOST_TOOLS = ("gh", "git", "codex", "jq", "claude")


def check_prereqs(
    path: str | None = None, impl_engine: str = "claude", fix_engine: str = "",
) -> dict[str, object]:
    """Distinguish a broken Codex from a missing tool and report all gaps."""
    found: dict[str, str] = {}
    missing: list[str] = []
    report: dict[str, object] = {"found": found, "missing": missing}
    try:
        path = codex_version.anchored_path(path)
    except RuntimeError as exc:
        report["codex_problem"] = str(exc)
    writers = {impl_engine, fix_engine or impl_engine}
    for name in HOST_TOOLS:
        if name == "claude" and writers == {"codex"}:
            continue
        if name == "codex" and "codex_problem" in report:
            continue
        launcher = shutil.which(name, path=path)
        if not launcher:
            missing.append(name)
            continue
        if name == "codex":
            try:
                codex_version.probe(launcher, env={**os.environ, "PATH": path})
            except RuntimeError as exc:
                report["codex_problem"] = str(exc)
                continue
        found[name] = launcher
    if "claude-ds" in writers:
        try:
            tick._resolve_engine("claude-ds")
        except RuntimeError as exc:
            report["route_problem"] = str(exc)
    return report


# --- Deny rules for the destructive git surface ---

# Under auto the engine allowlist is not a ceiling, and an omitted command is
# not a denied one. These rules deny force-push, remote-branch deletion, forced
# refspecs and mirror/prune pushes. Deny outranks allow, so each rule is tested
# against normal operator pushes and pre-upgrade writer grants.
#
# Deletion by an empty-source refspec (`git push origin :branch`) is not
# covered. The rule for it would end in `:*`, which Claude Code reads as its
# legacy prefix form — "git push, then anything" — and would deny every
# normal push. `:refs/...` deletions are covered.
DESTRUCTIVE_GIT_DENY_RULES = (
    "Bash(git push *--force*)",
    "Bash(git push -f*)",
    "Bash(git push * -f*)",
    "Bash(git push *--delete*)",
    "Bash(git push -d *)",
    "Bash(git push * -d *)",
    "Bash(git push * :refs/*)",
    "Bash(git push * +*)",
    "Bash(git push *--mirror*)",
    "Bash(git push *--prune*)",
)


def claude_settings_path() -> Path:
    """Return the Claude user settings file, honouring ``$CLAUDE_CONFIG_DIR``."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if config_dir and Path(config_dir).is_absolute():
        return Path(config_dir) / "settings.json"
    return Path.home() / ".claude" / "settings.json"


def install_deny_rules(path: Path) -> list[str]:
    """Add the missing deny rules to ``path``, preserving everything else.

    Raises:
        SetupRefused: When the settings file cannot be read, or is not a JSON
            object with a list-valued ``permissions.deny``.
    """
    try:
        old_text = _read_existing(path)
        data: object = {} if old_text is None else json.loads(old_text)
    except (OSError, ValueError) as exc:
        raise SetupRefused(f"{path}: {exc}; add the rules by hand") from exc
    if not isinstance(data, dict):
        raise SetupRefused(f"{path}: expected a JSON object; add the rules by hand")
    permissions = data.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        raise SetupRefused(f"{path}: permissions must be an object")
    deny = permissions.setdefault("deny", [])
    if not isinstance(deny, list):
        raise SetupRefused(f"{path}: permissions.deny must be a list")
    added = [rule for rule in DESTRUCTIVE_GIT_DENY_RULES if rule not in deny]
    if not added:
        return []
    deny.extend(added)
    path.parent.mkdir(parents=True, exist_ok=True)
    _back_up(path)
    pipeline.atomic_write(str(path), json.dumps(data, indent=2) + "\n")
    return added


# --- CLI ---


SETUP_ROUTE_KEYS = (*pipeline.WRITE_ROUTE_KEYS, "review_model", "review_effort")


def probe_config(repo: str, overrides: Mapping[str, str]) -> pipeline.ResolvedConfig:
    """Validate all roles, allowing the probe to repair its own old evidence."""
    config = pipeline.resolve_config(repo, cli_overrides=overrides)
    if problems := [problem for problem in config.tuning_errors
                    if problem not in config.probe_metadata_errors]:
        raise SetupRefused("; ".join(problems))
    # A CLI switch can ignore an incompatible lower-layer model for a run.
    # Saving that switch beside a repository model would rebind the model
    # to the new engine. Require an explicit replacement before a paid probe.
    if "impl_engine" in overrides or "fix_engine" in overrides:
        current = pipeline.resolve_config(repo)
        sources = dict(current.route_sources)
        for key, old, new in (("impl_model", current.impl_engine, config.impl_engine),
                              ("fix_model", current.fix_engine, config.fix_engine)):
            if old != new and sources.get(key) == "repository" and key not in overrides:
                raise SetupRefused(f"engine change requires a compatible {key}; select a model and probe again")
    return config


class ImplementerSetting(argparse.Action):
    """Reject conflicting CLI aliases at the first conflicting occurrence."""

    def __call__(self, parser, namespace, values, option_string=None):
        other = (
            self.dest.removeprefix("impl_") if self.dest.startswith("impl_")
            else f"impl_{self.dest}"
        )
        previous = getattr(namespace, other, None)
        if previous is not None and previous.strip() != values.strip():
            parser.error(
                f"conflicting --{self.dest.replace('_', '-')} and "
                f"--{other.replace('_', '-')} aliases"
            )
        setattr(namespace, self.dest, values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="report the authenticated GitHub login")
    prereqs = commands.add_parser("prereqs", help="check Codex and report missing host tools")
    prereqs.add_argument("--fix-engine", default="", choices=("", *pipeline.ENGINE_ROUTES))
    prereqs.add_argument("--impl-engine", default="claude", choices=pipeline.ENGINE_ROUTES)
    for name in ("inspect", "labels"):
        commands.add_parser(name).add_argument("repo")
    probe = commands.add_parser("probe", help="measure auto on the engine route")
    probe.add_argument("repo")
    probe.add_argument("--impl-engine", choices=pipeline.ENGINE_ROUTES)
    probe.add_argument("--impl-model", action=ImplementerSetting, type=str.strip)
    probe.add_argument("--model", action=ImplementerSetting, type=str.strip,
                       help="compatibility alias for --impl-model")
    probe.add_argument("--impl-effort", action=ImplementerSetting, type=str.strip,
                       choices=("", *pipeline.ENGINE_EFFORT_LEVELS))
    probe.add_argument("--effort", action=ImplementerSetting, type=str.strip,
                       choices=("", *pipeline.ENGINE_EFFORT_LEVELS),
                       help="compatibility alias for --impl-effort")
    probe.add_argument("--fix-engine", choices=("", *pipeline.ENGINE_ROUTES))
    probe.add_argument("--fix-model", type=str.strip)
    probe.add_argument("--fix-effort", type=str.strip)
    probe.add_argument("--review-model", type=str.strip)
    probe.add_argument("--review-effort", type=str.strip)
    probe.add_argument("--verify-tool", action="append", default=[])
    probe.add_argument("--engine-settings", default="")
    write = commands.add_parser("write-config", help="record one repository")
    write.add_argument("repo")
    write.add_argument("--login", required=True)
    write.add_argument("--verify-tool", action="append", default=[])
    write.add_argument("--permission-mode", required=True, choices=("auto", "dontAsk"))
    write.add_argument("--base-ref")
    write.add_argument("--engine-settings", default="")
    write.add_argument("--dry-run", action="store_true")
    deny = commands.add_parser("deny-rules", help="show or install deny rules")
    deny.add_argument("--install", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "probe":
        # None means "not given": the probe then resolves the configured value.
        if args.impl_model is None:
            args.impl_model = args.model
        if args.impl_effort is None:
            args.impl_effort = args.effort

    try:
        return _dispatch(args)
    except SetupRefused as exc:
        print(f"setup: {exc}", file=sys.stderr)
        return 1
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"setup: {exc}", file=sys.stderr)
        return 3


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "login":
        _emit({"login": _gh("api", "user", "--jq", ".login").strip()})
        return 0
    if args.command == "prereqs":
        report = check_prereqs(impl_engine=args.impl_engine, fix_engine=args.fix_engine)
        _emit(report)
        return 1 if "codex_problem" in report else 0
    if args.command == "inspect":
        _emit(inspect_repository(args.repo))
        return 0
    if args.command == "labels":
        unknown = sorted(labels.provision(args.repo))
        _emit({
            "repo": args.repo,
            "unknown_ai_labels": unknown,
            "note": (
                "Unknown ai: labels were left unchanged. An item carrying only "
                "one of them is selected by no dispatch query and goes dark to "
                "the pipeline; reconciling them is the repository owner's call."
            ) if unknown else "",
        })
        return 0
    if args.command == "probe":
        record = probe_record_path(args.repo)
        tools = _checked_tools(args.verify_tool)
        settings = _checked_settings(args.engine_settings)
        overrides = {key: value for key, value in vars(args).items()
                     if key in SETUP_ROUTE_KEYS and (value or (key == "fix_engine" and value == ""))}
        config = probe_config(args.repo, overrides)
        roles = tick.resolve_role_settings(config)
        routes = dict(config.requested_routes)
        requested, resolved = route_request(routes, settings, roles)
        # The latest attempt is authoritative: until this attempt records its
        # own result, the record says it is unfinished, so an earlier pass
        # cannot authorize a write after an interrupted or crashed attempt.
        record.parent.mkdir(parents=True, exist_ok=True)
        pipeline.atomic_write(str(record), json.dumps(unfinished_probe_record(
            args.repo, requested=requested, resolved=resolved, verify_tools=tools,
            engine_settings=settings), indent=2) + "\n")
        report = run_route_probes(args.repo, routes=routes, verify_tools=tools,
                                  engine_settings=settings, roles=roles)
        report["route_overrides"] = overrides
        report["role_preview"] = tick.role_preview(roles)
        report["recorded_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        pipeline.atomic_write(str(record), json.dumps(report, indent=2) + "\n")
        _emit(report)
        return 0 if report["outcome"] == PASS else 1
    if args.command == "write-config":
        _emit(write_config(
            args.repo, login=args.login, verify_tools=_checked_tools(args.verify_tool),
            permission_mode=args.permission_mode, base_ref=args.base_ref,
            dry_run=args.dry_run,
            engine_settings=_checked_settings(args.engine_settings),
        ))
        return 0
    path = claude_settings_path()
    if args.install:
        _emit({"path": str(path), "added": install_deny_rules(path)})
        return 0
    _emit({"path": str(path), "rules": list(DESTRUCTIVE_GIT_DENY_RULES)})
    return 0


def _checked_tools(tools: Sequence[str]) -> tuple[str, ...]:
    cleaned = tuple(tool.strip() for tool in tools if tool.strip())
    for tool in cleaned:
        if not pipeline.VERIFY_TOOL_BODY_RE.match(tool):
            raise SetupRefused(
                f"{tool!r} is not a permission body (no parentheses or newlines)"
            )
    return cleaned


def _checked_settings(settings: str) -> str:
    cleaned = settings.strip()
    if cleaned and not pipeline.valid_engine_settings(cleaned):
        raise SetupRefused(f"engine_settings: {pipeline.ENGINE_SETTINGS_HINT}")
    return cleaned


def _emit(payload: Mapping[str, object]) -> None:
    print(json.dumps(payload, indent=2))


if __name__ == "__main__":
    sys.exit(main())
