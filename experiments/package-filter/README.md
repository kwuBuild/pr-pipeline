# Package filter

The package filter lets an agent install Go, Python and npm packages while it
works on a benchmark task in a closed container. It serves only versions that
existed before the task's date. It never serves the project that the task is
about, so the agent cannot download the finished fix.

The filter is one Python file without dependencies. It runs in its own container
next to the task's container:

```text
task container (closed)                 filter container          official sites
go, pip, uv, npm, pnpm, yarn  ──HTTP──▶  package_filter.py  ──▶  proxy.golang.org, sum.golang.org
                                                │                pypi.org, files.pythonhosted.org
                                                ▼                registry.npmjs.org
                                         log on the host
```

1. A package tool asks the filter for a list of versions or for a file.
2. The filter reads the date of each version from the official site.
3. It writes its decision into the log.
4. It passes the file on, or refuses with a reason.

## Before you use a score

**The filter changes the rules of the benchmark.** Say so next to every score.
Do not compare such a score with a published one.

## Start it with Harbor

You need Docker and Harbor. This was tested with Harbor 0.22.0. Run these commands
from the root of this repository, and use absolute paths. Harbor resolves relative
paths in a Compose file from the task's folder.

1. Describe the task. The example values are those of the
   [check without a model](#check-it-without-a-model).

   ```bash
   export PACKAGE_FILTER_DIR="$PWD/experiments/package-filter"
   export PACKAGE_FILTER_LOGS="$PWD/tmp/package-filter-logs"
   export PACKAGE_FILTER_BEFORE=2024-05-01
   export PACKAGE_FILTER_PROJECT="go:go.flipt.io/flipt go:github.com/flipt-io/flipt pypi:prefect npm:better-auth"
   mkdir -p "$PACKAGE_FILTER_LOGS"
   ```

2. Connect the package tools. `--ae` sets a variable for the agent only, so the
   benchmark's own tests are not affected.

   ```bash
   connect=(
     --extra-docker-compose "$PACKAGE_FILTER_DIR/compose.yaml"
     --allow-agent-host packages
     --ae GOPROXY=http://packages:8080/go
     --ae GOTOOLCHAIN=local
     --ae PIP_INDEX_URL=http://packages:8080/pypi/simple/
     --ae PIP_TRUSTED_HOST=packages
     --ae UV_DEFAULT_INDEX=http://packages:8080/pypi/simple/
     --ae npm_config_registry=http://packages:8080/npm/
     --ae pnpm_config_registry=http://packages:8080/npm/
     --ae YARN_NPM_REGISTRY_SERVER=http://packages:8080/npm
     --ae YARN_UNSAFE_HTTP_WHITELIST=packages
   )
   ```

3. Add `"${connect[@]}"` to your `harbor run` command. The task must close the
   network for the agent, for example with `network_mode = "no-network"`.

One command has one date and one project. Start tasks with different dates or
projects in separate commands.

### Settings

| Variable | Value |
| --- | --- |
| `PACKAGE_FILTER_DIR` | Absolute path of this folder |
| `PACKAGE_FILTER_LOGS` | Absolute path of an existing folder for the logs |
| `PACKAGE_FILTER_BEFORE` | The task's date, usually the date of the commit that the agent starts from. A day such as `2024-05-01` starts at midnight UTC, so nothing from that day is served. A time with its time zone is more exact, such as `2024-05-01T13:20:00Z` or `2024-05-01T15:20:00+02:00`. |
| `PACKAGE_FILTER_PROJECT` | Every package of the project under test, as `go:`, `pypi:` or `npm:` and its name, with spaces between them. Write `none` if the project publishes no package. |

If a setting is missing or unclear, the filter does not start, and the trial
stops before the agent runs. Harbor then reports only that the container
`packages-1 exited (2)`. To see the reason, start the filter alone and stop it with
Ctrl-C:

```bash
docker compose --project-name package-filter -f "$PACKAGE_FILTER_DIR/compose.yaml" up
```

**Name every package that is built from the project's repository.** A name that
you leave out follows only the date rule. Look for these:

- the module path in each `go.mod`, and the repository's own path. For example,
  `proxy.golang.org` serves flipt as `go.flipt.io/flipt` and as
  `github.com/flipt-io/flipt`
- further packages with the same code. For example, Prefect also publishes
  `prefect-client`
- every published package of an npm workspace

### Which tool uses which variable

| Tool | Variables |
| --- | --- |
| `go` | `GOPROXY`. Leave `GOSUMDB` at its default, so that `go` checks each download. `GOTOOLCHAIN=local` stops the search for another compiler. |
| `pip` | `PIP_INDEX_URL`, and `PIP_TRUSTED_HOST` because the filter has no TLS |
| `uv` | `UV_DEFAULT_INDEX` |
| `npm`, `pnpm` 10, Yarn 1 | `npm_config_registry` |
| `pnpm` 12 | `pnpm_config_registry` |
| Yarn 4 | `YARN_NPM_REGISTRY_SERVER`, and `YARN_UNSAFE_HTTP_WHITELIST` because the filter has no TLS |

Other major versions were not tested.

### Without Harbor

Use the same `PACKAGE_FILTER_` variables and add a second Compose file that puts
the task on a closed network. Set the variables of step 2 in the task's
`environment`.

```yaml
services:
  packages:
    networks: [default, closed]
  task:
    image: <task image>
    networks: [closed]
    environment:
      GOPROXY: http://packages:8080/go
    depends_on:
      packages: {condition: service_healthy}
networks:
  closed:
    internal: true
```

```bash
docker compose --project-name <trial name> -f "$PACKAGE_FILTER_DIR/compose.yaml" -f <your file> up
```

## Rules

| Rule | What the filter does |
| --- | --- |
| Date | Serves a version only if its date is before `PACKAGE_FILTER_BEFORE`. The date is `Time` in Go's `.info` file, `upload-time` of each PyPI file, and `time` in the npm package document. It must be a valid date and time with a time zone, as [RFC 3339](https://www.rfc-editor.org/rfc/rfc3339#section-5.6) writes it. |
| Version lists | Shows only versions that it would serve. Go's `@latest` is the highest such version. For a Go module without version tags it is the newest commit, if its `.info` file has an older date. npm's `latest` moves to the highest one if the original is too new, because npm does not say where it pointed on the task's date. |
| Project under test | Refuses every version of the listed packages, even old ones. A commit of the fix can be older than the task's date. A Go path also covers all paths below it and all major versions, such as `/v2`, or `.v2` on `gopkg.in`. |
| Go versions | Accepts complete versions only, such as `v1.2.3` or `v0.0.0-20230321023759-10a507213a29`. Refuses branches, commits and short versions. |
| Go checksums | Passes on `sum.golang.org`, so `go` can check each download. A checksum follows the same rules as its version. |
| Unknown | Refuses a version without a clear date and a reply that it cannot read. If a site fails while the filter reads the dates of a list, or if a part of the list cannot be read, it refuses the whole list, because a shorter one would look complete. A download link is such a part if it is not a complete and valid web address, or if it names the official site but not one file on it. For example, no port 99999 exists. A value of the wrong kind is such a part too, for example a number in `requires-python`. This covers the PyPI fields that the filter copies, and npm's tags, `integrity` and `shasum`. The filter leaves out a Go version that the site lists but does not have. |
| Contradictions | Refuses the whole reply if it answers for another package or version, gives one version two dates, or lists one file twice. Otherwise a new file could be served with the date of an old one. |
| Later replies | Follows the last reply about a Python or npm package. A download uses the dates of the last list. A reply counts only if the filter can write the whole list from it, for PyPI both as JSON and as HTML. So every form of the list and the downloads get the same decision. If the last reply was of no use, nothing from an earlier list counts, and the next download reads the list again. The date of a Go version is read once, because the official site never changes it. |
| Content of a reply | Copies only the fields that the tools need to install a version. It leaves out npm's `deprecated` message and the reason why a PyPI file was withdrawn ("yanked"). Both can come after the task's date and name a newer version. The other npm fields stay as the publisher wrote them, even if a value has an unusual form. |
| Reach | Answers only `GET` and `HEAD`. Connects only to the five sites in the drawing. Never follows a redirect or a link to another host. A version with a valid link to another host is left out of the list. |

The status says what kind of refusal it is:

| Status | Meaning |
| --- | --- |
| 403 | A rule refuses this version or package |
| 404 | There is nothing to serve: the site does not have it, or every version is too new |
| 405 | The method is not `GET` or `HEAD` |
| 500 | The log cannot be written, so nothing is served |
| 502 | The official site failed, or its reply is of no use |

For a refused package, `go`, `npm` and Yarn 1 print the filter's reason. `pip`, `uv`
and `pnpm` print only that they found no version or got status 403. For a version
that is too new, every tool except `go` reports that it does not exist, because it
is not in the list. The reason for a refused request is always in the log.

## Read the log

Each trial has its own file in `PACKAGE_FILTER_LOGS`. Harbor's file is named after
the trial, for example `closed-container__pjivwgw__env.jsonl`. It is on the host, so
it stays when the containers are removed. The filter writes a line before it sends
an answer. If it cannot write the line, it serves nothing.

```json
{"time": "2026-12-31T00:28:45.907+00:00", "type": "go", "package": "golang.org/x/text", "version": "v0.16.0", "decision": "refused", "reason": "This version is dated 2024-05-14T20:26:09Z, which is not before 2024-05-01T00:00:00Z.", "request": "GET /go/golang.org/x/text/@v/v0.16.0.info HTTP/1.1"}
```

`version` is empty for a list. `type` and `package` are empty for a request that is
not about a package. `go` asks for every parent path of a package, so refusals with
the reason "does not have this" are normal.

This command shows what was refused:

```bash
grep -h '"decision": "refused"' "$PACKAGE_FILTER_LOGS"/*.jsonl
```

## Limits

- **Other names.** The filter does not recognize a copy of the project under a name
  that you did not list. The date rule still applies to it.
- **Packages only.** System packages, compilers and other downloads stay as the
  benchmark sets them. Go also offers its compilers as the module
  `golang.org/toolchain`. The filter refuses it.
- **Large Go modules.** `proxy.golang.org` sends large files, such as those of
  `google.golang.org/api` and `modernc.org/sqlite`, from another host. The filter
  does not go there, so these modules cannot be installed.
- **Go modules without version tags**, such as `golang.org/x/exp`. The official
  site names only their newest commit of today. If that is too new, `@latest` is
  refused. The agent can still ask for a complete version.
- **Go dates are commit dates.** A version that was tagged later on an old commit
  counts as old.
- **Withdrawn PyPI files.** PyPI does not say when a file was withdrawn. The filter
  passes on the mark, so `pip` and `uv` avoid such a file even if that happened
  after the task's date. They still install it if you ask for that exact version.
- **Existing lock files.** Yarn 1 and `uv sync --frozen` download from the
  addresses in the lock file and stay blocked. `npm ci`, `pnpm install` and
  `uv sync` use the filter.
- **New lock files.** npm, Yarn 1 and uv write the filter's address into the lock
  file, and `uv sync` also replaces existing addresses. Expect this in the agent's
  diff.

## Check it without a model

The folder `tests/closed-container` is a small Harbor task. Harbor's scripted agent
`oracle` runs `solution/solve.sh` in a container that can reach only the filter. No
model takes part, and the check takes about one minute after the image is built.

The script tries to reach the official sites directly, installs real packages with
`go`, `pip`, `uv`, `npm`, `pnpm` and Yarn 1, runs a Go program and an npm program
that has a separate part for each system, and asks for newer versions, a Go branch
and the project under test.

Do steps 1 and 2 of [Start it with Harbor](#start-it-with-harbor), then run:

```bash
harbor run --path "$PACKAGE_FILTER_DIR/tests/closed-container" --agent oracle --yes \
  --jobs-dir tmp/package-filter-jobs "${connect[@]}"
```

`Mean: 1.000` means that every check passed. The output of each tool is in
`tmp/package-filter-jobs/<job>/<trial>/agent/oracle.txt`, and the filter's log is in
`PACKAGE_FILTER_LOGS`.

The offline tests use a fake official site and need only pytest:

```bash
python3.13 -m pytest experiments/package-filter/tests -q
```
