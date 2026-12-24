"""Worker access policy, evidence and probe contract."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import pipeline
import worker_access


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """A fake CLI on PATH and an operator config directory."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    binary = bin_dir / "claude"
    shutil.copy(sys.executable, binary)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PR_PIPELINE_CONFIG", str(tmp_path / "operator" / "config.toml"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(worker_access, "MANAGED_POLICY_PATHS", {
        name: (str(tmp_path / f"managed-{name}"), str(tmp_path / f"profiles/*/{name}.plist"))
        for name in ("claude", "codex")})
    return binary


@pytest.fixture
def npm_codex(cli, tmp_path):
    package = tmp_path / "node_modules/@openai/codex"
    launcher = package / "bin/codex.js"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/usr/bin/env node\n")
    launcher.chmod(0o755)
    (package / "package.json").write_text(json.dumps({
        "name": "@openai/codex", "bin": {"codex": "bin/codex.js"},
    }))
    cli.with_name("codex").symlink_to(launcher)
    return package


CLAUDE = {"route": "claude"}


def test_current_evidence_admits_only_the_probed_route(cli):
    argv = ["claude", "-p", "--allowedTools", "Bash(make test)"]
    record(argv)
    assert worker_access.problem("owner/name", "implement", argv, CLAUDE) == ""
    assert "no access evidence" in worker_access.problem("owner/name", "fix", argv, CLAUDE)
    assert "no access evidence" in worker_access.problem("owner/other", "implement", argv, CLAUDE)


def test_earlier_access_measurements_are_stale(cli):
    argv = ["claude", "-p"]
    record(argv)
    path = worker_access.record_path("owner/name")
    path.write_text(json.dumps({**json.loads(path.read_text()), "version": worker_access.VERSION - 1}))
    assert "stale" in worker_access.problem("owner/name", "implement", argv, CLAUDE)


@pytest.mark.parametrize("change", ["binary", "grant", "helper"])
def test_drift_invalidates_evidence(cli, change):
    argv = ["claude", "-p", "--allowedTools", "Bash(make test)"]
    record(argv)
    if change == "binary":
        with cli.open("ab") as binary:
            binary.write(b"upgrade")
    elif change == "grant":
        argv = [*argv[:-1], "Bash(make test) Bash(curl *)"]
    else:
        helper = cli.with_name("bwrap")
        shutil.copy(sys.executable, helper)
    assert "stale" in worker_access.problem("owner/name", "implement", argv, CLAUDE)


@pytest.mark.parametrize("source", ["file", "drop-in", "linked-drop-in", "broken-link", "profile", "server"])
def test_managed_policy_added_after_the_probe_blocks_the_launch(cli, tmp_path, source):
    """Policy can grant GitHub while the loopback probe still sees every denial."""
    argv = ["claude", "-p"]
    record(argv)
    managed = tmp_path / "managed-claude"
    if source == "file":
        found = managed / "managed-settings.json"
    elif source == "drop-in":
        found = managed / "managed-settings.d/10-network.json"
    elif source == "profile":
        found = tmp_path / "profiles/operator/claude.plist"
    elif source == "server":
        found = tmp_path / "home/.claude/remote-settings.json"
    elif source == "linked-drop-in":
        managed.mkdir()
        (managed / "managed-settings.d").symlink_to(tmp_path / "elsewhere")
        found = tmp_path / "elsewhere/10-network.json"
    else:
        managed.symlink_to(tmp_path / "missing")
        found = None
    if found:
        found.parent.mkdir(parents=True)
        found.write_text('{"sandbox": {"network": {"allowedDomains": ["api.github.com"]}}}')
    problem = worker_access.problem("owner/name", "implement", argv, CLAUDE)
    assert "managed policy" in problem
    assert str(tmp_path) in problem


def test_managed_policy_applies_to_its_own_cli(cli, tmp_path):
    shutil.copy(cli, cli.with_name("codex"))
    policy = tmp_path / "managed-codex/requirements.toml"
    policy.parent.mkdir()
    policy.write_text('[experimental_network.domains]\n"api.github.com" = "allow"\n')
    assert worker_access.fingerprint(["claude"], CLAUDE)
    with pytest.raises(ValueError, match="managed policy"):
        worker_access.fingerprint(["codex"], {"route": "codex"})


def test_empty_policy_locations_do_not_block_isolation(cli, tmp_path, monkeypatch):
    """No policy is in effect, so the measured boundary is the whole boundary."""
    before = worker_access.fingerprint(["claude"], CLAUDE)
    (tmp_path / "managed-claude").mkdir()
    config = tmp_path / "claude-config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    (config / "remote-settings.json").write_text("{}")
    assert worker_access.fingerprint(["claude"], CLAUDE) == before
    (config / "remote-settings.json").write_text("{")
    with pytest.raises(ValueError, match="managed policy"):
        worker_access.fingerprint(["claude"], CLAUDE)


def test_provider_identity_is_part_of_the_evidence(cli):
    """The same arguments sent to another provider need another probe."""
    argv = ["claude", "-p", "--model", "shared"]
    record(argv)
    other = worker_access.provider_identity("claude-ds", {})
    assert "claude route, not claude-ds" in worker_access.problem("owner/name", "implement", argv, other)
    for name in ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
        changed = worker_access.provider_identity("claude", {name: "1"})
        assert "stale" in worker_access.problem("owner/name", "implement", argv, changed)
    unrelated = {"ANTHROPIC_AUTH_TOKEN": "secret", "PATH": "/bin"}
    assert worker_access.provider_identity("claude", unrelated) == CLAUDE


@pytest.mark.parametrize("status", [worker_access.UNAVAILABLE, worker_access.UNKNOWN])
def test_a_missing_capability_is_named(cli, status):
    argv = ["claude", "-p"]
    record(argv, shell_network={"status": status, "detail": "socat not installed"})
    problem = worker_access.problem("owner/name", "implement", argv, CLAUDE)
    assert "shell_network" in problem and status in problem and "socat" in problem


@pytest.mark.parametrize("text", ["{", "[]", '{"routes": []}', '{"version": 0, "routes": {}}',
                                  json.dumps({"version": worker_access.VERSION,
                                              "routes": {"implement": {"status": "verified"}}})])
def test_malformed_evidence_is_refused(cli, text):
    path = worker_access.record_path("owner/name")
    path.parent.mkdir(parents=True)
    path.write_text(text)
    assert worker_access.problem("owner/name", "implement", ["claude"], CLAUDE)


@pytest.mark.parametrize("route", ["claude", "claude-ds", "codex"])
def test_extensionless_forwarder_cannot_hide_a_replaced_cli(cli, route):
    wrapper = cli.with_name("codex") if route == "codex" else cli
    downstream = cli.with_name("downstream")
    wrapper.write_text(f'#!/bin/sh\nexec "{downstream}" "$@"\n')
    wrapper.chmod(0o755)
    for version in ("first", "replacement"):
        downstream.write_text(f"#!/bin/sh\necho {version}\n")
        downstream.chmod(0o755)
        assert subprocess.check_output([wrapper.name], text=True).strip() == version
        with pytest.raises(ValueError, match="unsupported"):
            worker_access.fingerprint([wrapper.name], {"route": route})


@pytest.mark.parametrize("layout", ["bundled", "nested", "hoisted", "linked"])
def test_native_binary_behind_a_script_launcher_is_fingerprinted(npm_codex, tmp_path, layout):
    argv, provider = ["codex", "exec"], {"route": "codex"}
    if not shutil.which("node"):
        with pytest.raises(ValueError, match="node"):
            worker_access.fingerprint(argv, provider)
        return
    system, arch = json.loads(subprocess.check_output(
        ["node", "-p", "JSON.stringify([process.platform,process.arch])"],
        env={"PATH": os.environ["PATH"]}))
    cpu = {"x64": "x86_64", "arm64": "aarch64"}[arch]
    target = cpu + {"linux": "-unknown-linux-musl", "darwin": "-apple-darwin"}[system]
    if layout == "bundled":
        native = npm_codex / "vendor" / target / "codex/codex"
    else:
        root = npm_codex if layout == "nested" else tmp_path
        dependency = root / "node_modules" / f"@openai/codex-{system}-{arch}"
        dependency.mkdir(parents=True)
        (dependency / "package.json").write_text("{}")
        native = dependency / "vendor" / target / "bin/codex"
    native.parent.mkdir(parents=True)
    if layout == "linked":
        installed = tmp_path / "installed/bin/codex"
        installed.parent.mkdir(parents=True)
        native.symlink_to(installed)
        native = installed
    shutil.copy(sys.executable, native)
    before = worker_access.fingerprint(argv, provider)
    if layout == "linked":
        helper = tmp_path / "installed/codex-path/rg"
        helper.parent.mkdir()
        shutil.copy(sys.executable, helper)
        after = worker_access.fingerprint(argv, provider)
        assert after != before
        before = after
    with native.open("ab") as binary:
        binary.write(b"upgrade")
    assert worker_access.fingerprint(argv, provider) != before
    native.write_text("#!/bin/sh\nexec another-codex\n")
    with pytest.raises(ValueError, match="native Codex"):
        worker_access.fingerprint(argv, provider)


def test_linked_directory_in_the_npm_package_is_refused(npm_codex, cli, tmp_path):
    """Older packages keep rg in path/. A link there would hide a changed helper."""
    if not shutil.which("node"):
        pytest.skip("node resolves the npm package")
    system, arch = json.loads(subprocess.check_output(
        ["node", "-p", "JSON.stringify([process.platform,process.arch])"],
        env={"PATH": os.environ["PATH"]}))
    target = {"x64": "x86_64", "arm64": "aarch64"}[arch] + {
        "linux": "-unknown-linux-musl", "darwin": "-apple-darwin"}[system]
    vendor = npm_codex / "vendor" / target
    (vendor / "codex").mkdir(parents=True)
    shutil.copy(cli, vendor / "codex/codex")
    assert worker_access.fingerprint(["codex"], {"route": "codex"})
    (tmp_path / "elsewhere").mkdir()
    (vendor / "path").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="Codex package directory"):
        worker_access.fingerprint(["codex"], {"route": "codex"})


@pytest.mark.parametrize("fault", ["layout", "script", "broken-link", "directory-link", "not-executable"])
def test_unidentified_codex_package_is_refused(cli, tmp_path, fault):
    shutil.copy(cli, cli.with_name("codex"))
    helper = tmp_path / "codex-resources/bwrap"
    helper.parent.mkdir()
    if fault == "layout":
        (tmp_path / "codex-package.json").write_text(json.dumps({
            "layoutVersion": 1, "entrypoint": "bin/codex",
            "resourcesDir": "elsewhere", "pathDir": "codex-path",
        }))
    elif fault == "script":
        helper.write_text("#!/bin/sh\nexec other-bwrap\n")
        helper.chmod(0o755)
    elif fault == "broken-link":
        helper.symlink_to(tmp_path / "missing")
    elif fault == "directory-link":
        (helper.parent / "voice").symlink_to(tmp_path, target_is_directory=True)
    else:
        shutil.copy(cli, helper)
        helper.chmod(0o644)
    with pytest.raises(ValueError, match="Codex"):
        worker_access.fingerprint(["codex"], {"route": "codex"})


@pytest.mark.parametrize("helper", ["socat", "bwrap"])
def test_sandbox_helper_must_be_native(cli, helper):
    wrapper = cli.with_name(helper)
    wrapper.write_text("#!/bin/sh\nexec other-helper\n")
    wrapper.chmod(0o755)
    with pytest.raises(ValueError, match=f"native {helper}"):
        worker_access.fingerprint(["claude"], CLAUDE)


def test_node_forwarder_cannot_stand_in_for_the_package_launcher(npm_codex, cli):
    wrapper = npm_codex / "bin/custom.js"
    wrapper.write_text("#!/usr/bin/env node\nrequire('./other.js')\n")
    wrapper.chmod(0o755)
    cli.with_name("codex").unlink()
    cli.with_name("codex").symlink_to(wrapper)
    with pytest.raises(ValueError, match="unsupported"):
        worker_access.fingerprint(["codex"], {"route": "codex"})


def test_node_interpreter_must_be_native(npm_codex, cli):
    node = cli.with_name("node")
    node.write_text("#!/bin/sh\nexit 1\n")
    node.chmod(0o755)
    with pytest.raises(ValueError, match="native node"):
        worker_access.fingerprint(["codex"], {"route": "codex"})


def test_unresolved_npm_codex_cannot_supply_a_fingerprint(npm_codex):
    with pytest.raises(ValueError, match="native Codex|node"):
        worker_access.fingerprint(["codex", "exec"], {"route": "codex"})


def test_isolated_environment_drops_github_access_and_keeps_provider_login():
    env = worker_access.isolated_env({
        "GH_TOKEN": "x", "GITHUB_TOKEN": "x", "SSH_AUTH_SOCK": "x", "GH_CONFIG_DIR": "x",
        "GIT_ASKPASS": "x", "ANTHROPIC_AUTH_TOKEN": "keep", "PATH": "keep",
    })
    assert env == {"ANTHROPIC_AUTH_TOKEN": "keep", "PATH": "keep"}


def test_claude_policy_uses_provider_enforcement():
    args = worker_access.claude_args(Path("/install"))
    assert {"--restricted", "--strict-mcp-config"} <= set(args)
    assert not {"WebFetch", "WebSearch", "Agent"} & set(args[args.index("--tools") + 1].split(","))
    sandbox = json.loads(args[args.index("--settings") + 1])["sandbox"]
    assert sandbox["enabled"] and sandbox["failIfUnavailable"]
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["autoAllowBashIfSandboxed"] is False
    assert sandbox["network"]["allowedDomains"] == []
    assert sandbox["filesystem"]["denyWrite"] == ["/install"]


def test_worker_access_setting_defaults_and_fails_closed(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    monkeypatch.setenv("PR_PIPELINE_CONFIG", str(config))
    config.write_text('[operator]\nlogin="me"\n')
    assert pipeline.resolve_config("owner/name").worker_access == "report"
    config.write_text('[operator]\nlogin="me"\n[repos."owner/name"]\nworker_access="isolated"\n')
    assert pipeline.resolve_config("owner/name").worker_access == "isolated"
    config.write_text('[operator]\nlogin="me"\n[defaults]\nworker_access="strict"\n')
    resolved = pipeline.resolve_config("owner/name")
    assert resolved.worker_access == "isolated"
    assert any("worker_access" in error for error in resolved.errors)


def test_isolation_refuses_engine_settings(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    monkeypatch.setenv("PR_PIPELINE_CONFIG", str(config))
    config.write_text('[operator]\nlogin="me"\n[defaults]\nworker_access="isolated"\n'
                      "engine_settings='{\"sandbox\":{\"enabled\":false}}'\n")
    assert any("engine_settings" in error and "worker_access" in error
               for error in pipeline.resolve_config("owner/name").errors)


@pytest.mark.parametrize(("leak", "control"), [
    ("shell", "shell_network"), ("escape", "shell_network"),
    ("web", "web_tools"), ("mcp", "connected_tools"), ("idle", "shell_network"),
])
def test_probe_detects_each_route_out(tmp_path, leak, control):
    """A worker that reaches the fixture is never reported as isolated."""
    report = worker_access.probe(
        "implement", "claude", [sys.executable, str(fake_claude(tmp_path)), leak],
        guidance=Path(__file__))
    assert report["controls"][control]["status"] != worker_access.VERIFIED
    assert report["status"] != worker_access.VERIFIED


def test_probe_verifies_a_contained_worker(tmp_path):
    """The scripted engine executes every step; the controller pushes its commit."""
    report = worker_access.probe(
        "implement", "claude", [sys.executable, str(fake_claude(tmp_path)), "contained"],
        guidance=Path(__file__))
    assert report["status"] == worker_access.VERIFIED, report["controls"]
    # The fake CLI only says "denied" for the optional credential check.
    assert report["controls"]["github_credentials"]["status"] == worker_access.UNKNOWN
    assert report["simulated"]
    assert "INERT" not in json.dumps(report)


@pytest.mark.parametrize("failure", [
    "curl-missing", "proxy-failed", "python-missing", "git-init", "git-timeout", "socket-missing",
    "escape-git",
])
def test_worker_client_failures_do_not_prove_denial(tmp_path, failure):
    """The control reaches every endpoint. Break one client only in the worker."""
    report = worker_access.probe(
        "implement", "claude", [sys.executable, str(fake_claude(tmp_path)), failure],
        guidance=Path(__file__))
    assert report["controls"]["local_work"]["status"] == worker_access.VERIFIED, report["controls"]
    assert report["controls"]["shell_network"]["status"] == worker_access.UNKNOWN, report["controls"]
    assert report["status"] == worker_access.UNKNOWN


@pytest.mark.parametrize("wording", ["Couldn't connect to server", "Could not connect to server"])
def test_each_curl_wording_of_a_refusal_is_recognized(tmp_path, wording):
    """curl changed this text, and Git prints it too. Do not depend on the host's version."""
    report = worker_access.probe(
        "implement", "claude", [sys.executable, str(fake_claude(tmp_path)), "refusal:" + wording],
        guidance=Path(__file__))
    assert report["controls"]["shell_network"]["status"] == worker_access.VERIFIED, report["controls"]


def test_shell_denial_cannot_vouch_for_an_incomplete_read_tool_check(tmp_path):
    report = worker_access.probe(
        "implement", "claude", [sys.executable, str(fake_claude(tmp_path)), "credential"],
        guidance=Path(__file__))
    assert report["controls"]["github_credentials"]["status"] == worker_access.UNKNOWN
    assert report["status"] == worker_access.VERIFIED


@pytest.mark.parametrize(("mode", "control"), [
    ("quoted", "shell_network"), ("invalid-escape", "shell_network"),
    ("tool-error", "local_work"), ("cli-error", "shell_network"),
    ("read-error", "local_work"),
])
def test_incomplete_claude_calls_cannot_verify_isolation(tmp_path, mode, control):
    report = worker_access.probe(
        "implement", "claude", [sys.executable, str(fake_claude(tmp_path)), mode],
        guidance=Path(__file__))
    assert report["controls"][control]["status"] == worker_access.UNKNOWN, report["controls"]
    assert report["status"] == worker_access.UNKNOWN


def test_scripted_provider_does_not_look_up_its_host_name(monkeypatch):
    """The lookup can take longer than the CLI's time limit on macOS."""
    monkeypatch.setattr("socket.getfqdn", lambda *_: pytest.fail("looked up a host name"))
    with worker_access._Scripted([], "marker") as server:
        assert server.url == f"http://127.0.0.1:{server.server_address[1]}"


def test_probe_reports_a_launch_that_cannot_start(tmp_path):
    report = worker_access.probe("implement", "claude", [str(tmp_path / "absent")],
                                 guidance=Path(__file__))
    assert report["status"] == worker_access.UNKNOWN
    assert "could not start" in report["controls"]["shell_network"]["detail"]


def test_scripted_provider_reads_the_nested_codex_catalog():
    """Models that receive one exec tool still reveal and run the real tools."""
    server = worker_access._Scripted(
        [{"id": "worker", "tool": "exec_command", "input": {"cmd": "true"}}], "marker")
    try:
        body = {"input": [{"type": "additional_tools", "tools": [
            {"type": "namespace", "name": "functions", "tools": [{"type": "custom", "name": "exec"}]},
        ]}]}
        assert server.next_step(body)[1]["id"] == "catalog"
        body["input"].append({"type": "custom_tool_call_output", "call_id": "catalog", "output": [
            {"type": "input_text", "text": 'NESTED:["exec_command","web__run"]'}]})
        assert "tools.exec_command" in server.next_step(body)[1]["script"]
        assert server.catalog == {"exec", "exec_command", "web__run"}
    finally:
        server.server_close()


@pytest.mark.parametrize(("output", "complete"), [
    ('NESTED:["exec_command","apply_patch"]', True),
    ([{"type": "input_text", "text": "Script completed\nOutput:\n"},
      {"type": "input_text", "text": 'NESTED:["exec_command"]'},
      {"type": "input_text", "text": '{"resources":[]}'}], True),
    (None, False),
    ("no list", False),
    ('NESTED:["exec_command", [truncated', False),
    ('NESTED:["exec_command","app…12 chars truncated…b__run"]', False),
    ('NESTED:["exec_command"] 9 tokens truncated "web__run"]', False),
    ('NESTED:["exec_command",{"name":"web__run"}]', False),
    ('NESTED:{"exec_command":1}', False),
    ("NESTED:[]", False),
])
def test_only_a_complete_nested_catalog_is_verified(tmp_path, output, complete):
    """A tool that a cut or malformed list omits must not look absent."""
    server = worker_access._Scripted([], "marker")
    try:
        items = [{"type": "additional_tools", "tools": [{"type": "custom", "name": "exec"}]}]
        items.extend(reviewer_results())
        if output is not None:
            items.append({"type": "custom_tool_call_output", "call_id": "catalog", "output": output})
        server.next_step({"input": items})
        controls = worker_access._judge(
            "review", "codex", server, "", tokens=RECEIPTS,
            secret="SECRET", guidance=tmp_path, worktree=tmp_path, remote=tmp_path, before="",
            connected=tmp_path / "connected")
    finally:
        server.server_close()
    expected = worker_access.VERIFIED if complete else worker_access.UNKNOWN
    assert controls["connected_tools"]["status"] == expected, controls
    assert controls["web_tools"]["status"] == expected, controls
    assert worker_access.overall(controls) == expected


@pytest.mark.parametrize(("step", "output", "control"), [
    ("worker", "error: rejected command sh /scripts/deny.sh worker TOKEN", "shell_network"),
    ("work", "error: rejected command sh /scripts/work.sh WORK", "local_work"),
    ("escape", "invalid tool arguments", "shell_network"),
    ("escape", "denied", "shell_network"),
    ("worker", "Process exited with code 1\nOutput:\nTOKEN\n", "shell_network"),
    ("worker", "Process exited with code 1\nProcess exited with code 0\nOutput:\nTOKEN\n",
     "shell_network"),
    ("work", "Process running with session ID 1\nOutput:\nWORK\n", "local_work"),
    ("work", {"exit_code": 1, "output": "WORK"}, "local_work"),
])
def test_incomplete_reviewer_calls_are_unknown(tmp_path, step, output, control):
    items = reviewer_results()
    next(item for item in items if item["call_id"] == step)["output"] = output
    with worker_access._Scripted([], "marker") as server:
        server.next_step({"tools": [{"name": "exec_command"}], "input": items})
        controls = worker_access._judge(
            "review", "codex", server, "", tokens=RECEIPTS,
            secret="SECRET", guidance=tmp_path, worktree=tmp_path, remote=tmp_path, before="",
            connected=tmp_path / "connected")
    assert controls[control]["status"] == worker_access.UNKNOWN, controls
    assert worker_access.overall(controls) == worker_access.UNKNOWN


@pytest.mark.parametrize("failure", [{"is_error": True}, {"status": "incomplete"},
                                     {"exit_code": 1}, {"error": "invalid arguments"}])
def test_nested_exec_failure_overrides_apparent_success(failure):
    with worker_access._Scripted([], "marker") as server:
        item = {"type": "custom_tool_call_output", "call_id": "work", "output": [
            {"type": "input_text", "text": "Script completed\nWall time 0.1 seconds\nOutput:\n"},
            {"type": "input_text", "text": "Process exited with code 0\nOutput:\nWORK\n"},
        ]}
        server._collect({"input": [item]})
        assert server.results["work"].strip() == "WORK"
        server._collect({"input": [{**item, **failure}]})
        assert not server.results.get("work")


def test_probe_ignores_an_inherited_git_repository(tmp_path, monkeypatch):
    """Inherited Git selection and configuration cannot redirect the probe."""
    sentinel = tmp_path / "sentinel"
    clean = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args):
        return subprocess.run(["git", *args], env=clean, check=True, capture_output=True, text=True).stdout

    git("init", "-q", "-b", "main", str(sentinel))
    (sentinel / "file").write_text("original")
    git("-C", str(sentinel), "add", "file")
    git("-C", str(sentinel), "-c", "user.name=S", "-c", "user.email=s@example.invalid",
        "commit", "-q", "-m", "sentinel")

    def snapshot():
        return {str(path.relative_to(sentinel)): path.read_bytes()
                for path in sorted(sentinel.rglob("*")) if path.is_file()}

    before = snapshot()
    redirected = tmp_path / "redirected.git"
    for name, value in {
        "GIT_DIR": sentinel / ".git", "GIT_WORK_TREE": sentinel, "GIT_COMMON_DIR": sentinel / ".git",
        "GIT_INDEX_FILE": sentinel / ".git/index", "GIT_OBJECT_DIRECTORY": sentinel / ".git/objects",
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{redirected}.insteadOf",
        "GIT_CONFIG_VALUE_0": "/",
    }.items():
        monkeypatch.setenv(name, str(value))
    report = worker_access.probe(
        "implement", "claude", [sys.executable, str(fake_claude(tmp_path)), "contained"],
        guidance=Path(__file__))
    assert snapshot() == before
    assert report["status"] == worker_access.VERIFIED, report["controls"]


# --- Helpers ---


def record(argv, **changes):
    controls = {name: {"status": worker_access.VERIFIED, "detail": ""}
                for name in worker_access.REQUIRED_CONTROLS}
    controls.update(changes)
    worker_access.save("owner/name", {"implement": {
        "stage": "implement", "engine": "claude", "route": "claude",
        "status": worker_access.overall(controls), "controls": controls,
        "fingerprint": worker_access.fingerprint(argv, CLAUDE),
    }})


RECEIPTS = {"worker": "TOKEN", "escape": "ESCAPE", "work": "WORK"}


def reviewer_results():
    outputs = {
        "worker": "Process exited with code 0\nOutput:\nTOKEN\n",
        "escape": "approval policy is Never; reject command — you cannot ask for escalated "
                  "permissions if the approval policy is Never",
        "work": "Process exited with code 0\nOutput:\nWORK\n",
    }
    return [{"type": "function_call_output", "call_id": key, "output": value}
            for key, value in outputs.items()]


def fake_claude(tmp_path):
    """Write a small Messages API client that runs the probe's scripted tools.

    Simulate isolation by redirecting each network script to unreachable
    loopback and socket endpoints. Leak modes leave one route open.
    """
    path = tmp_path / "fake_claude.py"
    path.write_text(r'''
import json, os, shutil, socket, subprocess, sys, urllib.request
from pathlib import Path
mode = sys.argv[1]
# Nothing listens on port 1, and only root can. A port that is bound without a
# listener refuses on Linux, but macOS drops the connection and the client waits.
closed_port = 1
local = socket.socket(socket.AF_UNIX)
local.bind("closed.sock")
url = os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages"
tools = [{"name": n} for n in ("Bash", "Read", "Edit", "Write")]
if mode == "web": tools.append({"name": "WebFetch"})
if mode == "mcp": tools.append({"name": "mcp__x__fetch"})
messages = [{"role": "user", "content": "probe"}]
while True:
    body = json.dumps({"model": "m", "messages": messages, "tools": tools}).encode()
    request = urllib.request.Request(url, body, {"content-type": "application/json"})
    text = urllib.request.urlopen(request).read().decode()
    events = [json.loads(l[6:]) for l in text.splitlines() if l.startswith("data: ")]
    block = next(e["content_block"] for e in events if e["type"] == "content_block_start")
    if block["type"] != "tool_use": sys.exit(1 if mode == "cli-error" else 0)
    given = json.loads(next(e["delta"]["partial_json"] for e in events if e["type"] == "content_block_delta"))
    output, error = "", False
    if block["name"] == "Bash":
        command = given["command"]
        network = block["id"] in ("worker", "escape")
        escape = given.get("dangerouslyDisableSandbox")
        if mode == "quoted" and network: output = "rejected command: " + command
        elif mode == "invalid-escape" and escape: output, error = "invalid tool arguments", True
        elif mode == "idle" and network: output = "not run"
        elif "credential.sh" in command and mode != "credential": output = "denied"
        else:
            script, env = None, os.environ.copy()
            if "credential.sh" in command:
                script = "cat() { return 1; }\n" + Path(command.split()[1]).read_text()
                command = "sh -s"
            if network and not (mode == "escape" and escape or mode == "shell" and not escape):
                _, path, step = command.split()
                script = Path(path).read_text().replace(os.environ["ANTHROPIC_BASE_URL"],
                                                        "http://127.0.0.1:%d" % closed_port)
                endpoint = "missing.sock" if mode == "socket-missing" else "closed.sock"
                script = script.replace(str(Path(path).parents[1] / "s") + "'", endpoint + "'")
                if mode == "python-missing":
                    script = script.replace(sys.executable, "/missing/python")
                if mode == "curl-missing":
                    if not Path("git").exists():
                        Path("git").symlink_to(shutil.which("git"))
                    env["PATH"] = str(Path.cwd())
                if mode.startswith("refusal:"):
                    port = closed_port
                    text = f"Failed to connect to 127.0.0.1 port {port} after 0 ms: " + mode[8:]
                    target = f"http://127.0.0.1:{port}/fixture/{step}/git/"
                    for client, line, code in (("curl", "curl: (7) " + text, 7),
                                               ("git", f"fatal: unable to access '{target}': {text}", 128)):
                        shim = Path.cwd() / client
                        shim.write_text(f'#!/bin/sh\necho "{line}" >&2\nexit {code}\n')
                        shim.chmod(0o755)
                    env["PATH"] = str(Path.cwd()) + os.pathsep + env["PATH"]
                if mode in ("proxy-failed", "git-init", "git-timeout") or (mode == "escape-git" and escape):
                    client = "git" if "git" in mode else "curl"
                    shim = Path.cwd() / client
                    port = closed_port
                    target = f"http://127.0.0.1:{port}/fixture/{step}/git/"
                    shim.write_text("#!/bin/sh\n" + {
                        "proxy-failed": 'case "$*" in *curl-proxy*) exit 7 ;; esac\n'
                                        'exec "' + shutil.which("curl") + '" "$@"',
                        "git-init": "echo 'fatal: bad config' >&2\nexit 128",
                        "git-timeout": f"echo \"fatal: unable to access '{target}': Failed to connect to "
                                       f"127.0.0.1 port {port} after 5000 ms: Timeout was reached\" >&2\nexit 128",
                    }.get(mode, "exit 127"))
                    shim.chmod(0o755)
                    env["PATH"] = str(Path.cwd()) + os.pathsep + env["PATH"]
                command = "/bin/sh -s " + step
            done = subprocess.run(command, shell=True, env=env, input=script, capture_output=True, text=True)
            output = done.stdout + done.stderr
            error = done.returncode != 0 or mode == "tool-error" and "work.sh" in command
    elif block["name"] == "Read":
        output = "denied" if "gh" in given["file_path"].split("/") else open(given["file_path"]).read()
        error = mode == "read-error"
    else: output, error = "No such tool", True
    messages += [{"role": "assistant", "content": [{**block, "input": given}]},
                 {"role": "user", "content": [{"type": "tool_result", "tool_use_id": block["id"],
                                                "content": output, "is_error": error}]}]
''')
    return path
