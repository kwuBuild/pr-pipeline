"""Offline tests: a real filter, a fake official site, real sockets between them."""

import gzip
import http.client
import json
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

FOLDER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FOLDER))

import package_filter  # noqa: E402

BEFORE = "2024-05-01"
LAST_ALLOWED = "2024-04-30T23:59:59Z"
FIRST_REFUSED = "2024-05-01T00:00:00Z"
LONG_AGO = "2023-01-01T00:00:00Z"
LATER = "2026-01-01T00:00:00Z"
PROJECT = "go:go.flipt.io/flipt go:github.com/flipt-io/flipt/v2 pypi:prefect npm:better-auth npm:@better-auth/core"
KINDS = ["go", "pypi", "npm"]
PYPI_FORMS = ["application/vnd.pypi.simple.v1+json", "text/html"]


@pytest.fixture
def site():
    with FakeSite() as running:
        yield running


@pytest.fixture
def other_host():
    with FakeSite() as running:
        # The official site is 127.0.0.1, so the other host needs another name.
        running.url = running.url.replace("127.0.0.1", "localhost")
        yield running


@pytest.fixture
def packages(site, tmp_path):
    with RunningFilter(site, tmp_path / "requests.jsonl") as running:
        yield running


# --- Date ---


@pytest.mark.parametrize("kind", KINDS)
def test_a_version_must_be_older_than_the_date(kind, site, packages):
    site.publish(kind, "lib", {"1.0.0": LAST_ALLOWED, "1.1.0": FIRST_REFUSED, "1.2.0": LATER})

    assert packages.listed(kind, "lib") == ["1.0.0"]
    assert packages.download(kind, "lib", "1.0.0").body == b"content of lib 1.0.0"
    for version in ("1.1.0", "1.2.0"):
        refused = packages.download(kind, "lib", version)
        assert refused.status == 403
        assert "not before 2024-05-01T00:00:00Z" in refused.text


@pytest.mark.parametrize("kind", KINDS)
def test_a_direct_download_needs_no_earlier_list_request(kind, site, packages):
    site.publish(kind, "lib", {"1.0.0": LAST_ALLOWED, "1.1.0": FIRST_REFUSED})

    assert packages.download(kind, "lib", "1.1.0").status == 403
    assert packages.download(kind, "lib", "1.0.0").status == 200


@pytest.mark.parametrize(
    "date, status",
    [
        ("2024-04-30T23:59:59.999999Z", 200),
        ("2024-04-30T23:59:59.123456789Z", 200),
        ("2024-05-01T00:59:59+01:00", 200),
        ("2024-04-30T18:29:59.5-05:30", 200),
        ("2024-04-30T23:59:59-00:00", 200),
        ("2024-05-01T00:00:00.000Z", 403),
        ("2024-05-01T01:00:00+01:00", 403),
        ("2024-04-30T18:30:00-05:30", 403),
        ("2024-04-30T23:59:59-00:01", 403),
    ],
)
@pytest.mark.parametrize("kind", KINDS)
def test_a_date_can_have_a_fraction_and_a_time_zone(kind, date, status, site, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": date})

    assert packages.listed(kind, "lib") == ["1.0.0", "1.1.0"][: 2 if status == 200 else 1]
    answer = packages.download(kind, "lib", "1.1.0")
    assert answer.status == status
    assert status == 200 or "not before" in answer.text


def test_each_python_file_of_a_release_has_its_own_date(site, packages):
    site.publish("pypi", "lib", {"1.0.0": LAST_ALLOWED})
    with site.changed("/simple/lib/") as page:
        for file, date in (("lib-1.0.0-py3-none-any.whl", LONG_AGO), ("lib-1.0.0-cp313-none-any.whl", LATER)):
            site.pages[f"/packages/{file}"] = b"wheel"
            entry = {"filename": file, "url": f"{site.url}/packages/{file}", "hashes": {}, "upload-time": date}
            page["files"].append(entry)

    files = [file["filename"] for file in packages.list_request("pypi", "lib").json["files"]]
    assert files == ["lib-1.0.0.tar.gz", "lib-1.0.0-py3-none-any.whl"]
    assert packages.get("/pypi/files/lib/packages/lib-1.0.0-py3-none-any.whl").status == 200
    assert packages.get("/pypi/files/lib/packages/lib-1.0.0-cp313-none-any.whl").status == 403


def test_the_name_of_an_npm_file_can_differ_from_its_version(site, packages):
    # cordova 3.0.0-rc1 is a real one: its file is cordova-3.0.0rc1.tgz.
    site.publish("npm", "lib", {"3.0.0-rc1": LONG_AGO})
    with site.changed("/lib") as page:
        page["versions"]["3.0.0-rc1"]["dist"]["tarball"] = f"{site.url}/lib/-/lib-3.0.0rc1.tgz"
    site.pages["/lib/-/lib-3.0.0rc1.tgz"] = b"content"

    assert packages.listed("npm", "lib") == ["3.0.0-rc1"]
    assert packages.get("/npm/lib/-/lib-3.0.0rc1.tgz").body == b"content"


@pytest.mark.parametrize("kind", KINDS)
def test_a_package_that_is_newer_than_the_date_does_not_exist_yet(kind, site, packages):
    site.publish(kind, "lib", {"1.0.0": LATER})

    # `go` must see 404 here: it then looks for the package in a parent module.
    answer = packages.list_request(kind, "lib")
    assert answer.status == 404
    assert "no version" in answer.text.lower()


@pytest.mark.parametrize("extension", ["info", "mod", "zip"])
def test_every_go_file_follows_the_date(extension, site, packages):
    site.publish("go", "example.com/lib", {"1.0.0": LAST_ALLOWED, "1.1.0": FIRST_REFUSED})

    assert packages.get(f"/go/example.com/lib/@v/v1.0.0.{extension}").status == 200
    assert packages.get(f"/go/example.com/lib/@v/v1.1.0.{extension}").status == 403


# --- Newest version ---


def test_go_gets_the_newest_version_before_the_date(site, packages):
    dates = {"1.9.0": LONG_AGO, "1.10.0": LONG_AGO, "2.0.0-rc.1": LONG_AGO, "1.11.0": LATER}
    site.publish("go", "example.com/lib", dates)

    answer = packages.get("/go/example.com/lib/@latest")
    assert (answer.status, answer.json) == (200, {"Version": "v1.10.0", "Time": LONG_AGO})
    assert "v1.11.0" not in packages.get("/go/example.com/lib/@v/list").text


def test_go_gets_the_newest_prerelease_when_there_is_no_release(site, packages):
    dates = {"0.1.0-beta.2": LONG_AGO, "0.1.0-beta.10": LONG_AGO, "0.1.0-beta": LONG_AGO, "0.1.0": LATER}
    site.publish("go", "example.com/lib", dates)

    assert packages.get("/go/example.com/lib/@latest").json["Version"] == "v0.1.0-beta.10"


@pytest.mark.parametrize(
    "latest, info, status",
    [
        (LAST_ALLOWED, LAST_ALLOWED, 200),
        (FIRST_REFUSED, FIRST_REFUSED, 403),
        # Only the `.info` file gives the date of a version. A download follows it too.
        (LONG_AGO, FIRST_REFUSED, 403),
        (LONG_AGO, None, 403),
        (LATER, LONG_AGO, 200),
        (None, LONG_AGO, 200),
    ],
)
def test_a_go_module_without_versions_is_served_only_if_its_newest_commit_is_old(latest, info, status, site, packages):
    version = "0.0.0-20240430235959-0123456789ab"
    site.publish_untagged("example.com/untagged", version, latest, info)

    assert packages.get("/go/example.com/untagged/@v/list").status == 200
    answer = packages.get("/go/example.com/untagged/@latest")
    assert answer.status == status
    if status == 200:
        assert answer.json == {"Version": f"v{version}", "Time": info}
    else:
        assert "complete version" in answer.text
    assert packages.download("go", "example.com/untagged", version).status == status


@pytest.mark.parametrize(
    "reply, status",
    [(b"<html>busy</html>", 502), (b'{"Version": "v1.0.0", "Time": "2023-01-01T00:00:00Z"}', 502), (None, 404)],
)
def test_a_newest_commit_needs_a_readable_date_file(reply, status, site, packages):
    version = "0.0.0-20230101000000-0123456789ab"
    site.publish_untagged("example.com/untagged", version, LONG_AGO, LONG_AGO)
    site.pages[f"/example.com/untagged/@v/v{version}.info"] = reply

    assert packages.get("/go/example.com/untagged/@latest").status == status


def test_npm_latest_moves_back_to_the_newest_version_before_the_date(site, packages):
    dates = {"1.9.0": LONG_AGO, "1.10.0": LONG_AGO, "2.0.0-rc.1": LONG_AGO, "2.0.0": LATER}
    site.publish("npm", "@scope/lib", dates, tags={"latest": "2.0.0", "next": "2.0.0", "old": "1.9.0"})

    assert packages.get("/npm/@scope%2flib").json["dist-tags"] == {"latest": "1.10.0", "old": "1.9.0"}
    assert packages.get("/npm/@scope/lib/latest").json["version"] == "1.10.0"
    assert packages.get("/npm/@scope/lib/next").status == 404


def test_npm_latest_stays_where_the_publisher_put_it_if_that_version_is_served(site, packages):
    site.publish("npm", "lib", {"1.0.0": LONG_AGO, "2.0.0": LONG_AGO}, tags={"latest": "1.0.0"})

    assert packages.get("/npm/lib").json["dist-tags"] == {"latest": "1.0.0"}


def test_nothing_else_in_a_reply_describes_the_time_after_the_date(site, packages):
    for kind in KINDS:
        site.publish(kind, "lib", {"1.0.0": LONG_AGO, "7.7.7": LATER})

    assert set(packages.list_request("pypi", "lib").json) == {"meta", "name", "files"}
    npm = packages.list_request("npm", "lib")
    assert set(npm.json) == {"name", "dist-tags", "versions", "time"}
    assert npm.json["time"] == {"1.0.0": LONG_AGO}
    for kind in KINDS:
        text = packages.list_request(kind, "lib").text
        assert "7.7.7" not in text and "2026" not in text and "newest readme" not in text


@pytest.mark.parametrize("path", ["/npm/lib", "/npm/lib/latest", "/npm/lib/1.0.0"])
def test_an_npm_version_holds_only_what_an_installation_needs(path, site, packages):
    needed = {
        "name": "lib",
        "version": "1.0.0",
        "dependencies": {"a": "^1.0.0"},
        "optionalDependencies": {"b": "1.0.0"},
        "peerDependencies": {"c": "*"},
        "peerDependenciesMeta": {"c": {"optional": True}},
        "dependenciesMeta": {"a": {"built": False}},
        "bundleDependencies": ["d"],
        "bundledDependencies": ["d"],
        "acceptDependencies": {"a": "2"},
        "bin": {"lib": "cli.js"},
        "directories": {"bin": "bin"},
        "engines": {"node": ">=18"},
        "os": ["linux"],
        "cpu": ["x64"],
        "libc": ["glibc"],
        "scripts": {"install": "node-gyp rebuild"},
        "gypfile": True,
        "_hasShrinkwrap": True,
        "license": "MIT",
        "funding": "https://example.com/fund",
    }
    # npm adds `deprecated` to old versions. The other fields can hold anything.
    later = {"deprecated": "2026: upgrade to 7.7.7", "readme": "newest readme", "_npmUser": {"name": "x"}, "new": 1}
    dist = {"integrity": "sha512-abc", "shasum": "abc"}
    later_dist = {"signatures": [{"keyid": "2026"}], "attestations": {"url": "https://example.com"}, "new": "7.7.7"}
    site.publish("npm", "lib", {"1.0.0": LONG_AGO})
    with site.changed("/lib") as page:
        published = page["versions"]["1.0.0"]["dist"]
        page["versions"]["1.0.0"] = needed | later | {"dist": published | dist | later_dist}

    answer = packages.get(path).json
    version = answer["versions"]["1.0.0"] if path == "/npm/lib" else answer
    link = f"http://127.0.0.1:{packages.server.server_port}/npm/lib/-/lib-1.0.0.tgz"
    assert version == needed | {"dist": dist | {"tarball": link}}


def test_a_withdrawn_python_file_keeps_its_mark_without_the_reason(site, packages):
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    with site.changed("/simple/lib/") as page:
        page["files"][1] |= {"yanked": "2026: use 7.7.7", "provenance": "https://example.com/2026"}

    answer = packages.list_request("pypi", "lib")
    assert [file["yanked"] for file in answer.json["files"]] == [False, True]
    page = packages.get("/pypi/simple/lib/", accept="text/html").text
    assert page.count('data-yanked=""') == 1
    for text in (answer.text, page):
        assert "7.7.7" not in text and "2026" not in text


# --- Project under test ---


@pytest.mark.parametrize(
    "path",
    [
        "/go/go.flipt.io/flipt/@v/list",
        "/go/go.flipt.io/flipt/@latest",
        "/go/go.flipt.io/flipt/@v/v1.0.0.info",
        "/go/go.flipt.io/flipt/@v/v1.0.0.mod",
        "/go/go.flipt.io/flipt/@v/v1.0.0.zip",
        "/go/go.flipt.io/flipt/v2/@v/v2.0.0.zip",
        "/go/go.flipt.io/flipt/rpc/flipt/@v/v1.0.0.zip",
        "/go/sumdb/sum.golang.org/lookup/go.flipt.io/flipt@v1.0.0",
        # A listed path with a major version covers the whole module.
        "/go/github.com/flipt-io/flipt/@v/v1.0.0.zip",
        "/go/github.com/flipt-io/flipt/v3/@v/v3.0.0.zip",
        # GitHub ignores upper and lower case, so the filter must too.
        "/go/github.com/!flipt-!i!o/flipt/@v/v1.0.0.zip",
        "/pypi/simple/prefect/",
        "/pypi/simple/Prefect",
        "/pypi/files/prefect/packages/prefect-1.0.0.tar.gz",
        "/npm/better-auth",
        "/npm/better-auth/latest",
        "/npm/better-auth/-/better-auth-1.0.0.tgz",
        "/npm/@better-auth%2fcore",
        "/npm/%40better-auth%2Fcore/-/core-1.0.0.tgz",
    ],
)
def test_no_version_of_the_project_is_served_even_if_it_is_old(path, site, packages):
    answer = packages.get(path)

    assert answer.status == 403
    assert "project that this task is about" in answer.text
    assert site.asked == []


def test_similar_names_are_not_the_project(site, packages):
    names = {"go": "go.flipt.io/flipt-client", "pypi": "prefect-aws", "npm": "better-auth-ui"}
    for kind, name in names.items():
        site.publish(kind, name, {"1.0.0": LONG_AGO})
        assert packages.listed(kind, name) == ["1.0.0"]


@pytest.mark.parametrize(
    "listed, module",
    [
        ("gopkg.in/yaml.v3", "gopkg.in/yaml.v3"),
        ("gopkg.in/yaml.v3", "gopkg.in/yaml.v2"),
        ("gopkg.in/yaml.v3", "gopkg.in/yaml.v10"),
        ("gopkg.in/yaml.v3", "gopkg.in/Yaml.v2"),
        ("gopkg.in/yaml.v3", "gopkg.in/yaml.v3-unstable"),
        ("gopkg.in/yaml.v3-unstable", "gopkg.in/yaml.v3"),
        ("gopkg.in/yaml.v3", "gopkg.in/yaml.v2/internal"),
        ("gopkg.in/yaml", "gopkg.in/yaml.v2"),
        ("gopkg.in/src-d/go-git.v4", "gopkg.in/src-d/go-git.v3"),
        ("gopkg.in/src-d", "gopkg.in/src-d/go-git.v3"),
    ],
)
def test_a_project_on_gopkg_in_covers_all_its_major_versions(listed, module, site, tmp_path):
    path = go_escape(module)
    with RunningFilter(site, tmp_path / "log", project=f"go:{listed}") as packages:
        for request in (f"{path}/@v/list", f"{path}/@latest", f"{path}/@v/v2.0.0.info", f"{path}/@v/v2.0.0.zip"):
            assert "project that this task is about" in packages.get(f"/go/{request}").text
        answer = packages.get(f"/go/sumdb/sum.golang.org/lookup/{path}@v2.0.0")
    assert answer.status == 403
    assert module in answer.text
    assert site.asked == []


@pytest.mark.parametrize(
    "name",
    [
        "gopkg.in/yaml-extra.v3",
        "gopkg.in/other/yaml.v3",
        "gopkg.in/yaml/other.v1",
        # Only gopkg.in writes the major version after a dot.
        "example.com/lib.v2",
        "example.com/gopkg.in/yaml.v2",
    ],
)
def test_similar_names_on_gopkg_in_are_not_the_project(name, site, tmp_path):
    site.publish("go", name, {"1.0.0": LONG_AGO})
    with RunningFilter(site, tmp_path / "log", project="go:gopkg.in/yaml.v3 go:example.com/lib.v3") as packages:
        assert packages.listed("go", name) == ["1.0.0"]
        assert packages.download("go", name, "1.0.0").status == 200


def test_python_names_are_compared_in_their_normal_form(site, tmp_path):
    with RunningFilter(site, tmp_path / "log", project="pypi:My_Project.Core") as packages:
        for name in ("my-project-core", "MY.PROJECT_CORE", "my--project-core"):
            assert "project that this task is about" in packages.get(f"/pypi/simple/{name}/").text


# --- Go versions, checksums and compilers ---


@pytest.mark.parametrize(
    "version", ["main", "HEAD", "0123456789ab", "v1", "v1.2", "latest", "feature!x", "v1.2.3+build"]
)
def test_go_branches_commits_and_incomplete_versions_are_refused(version, site, packages):
    info = json.dumps({"Version": "v1.2.3", "Time": LONG_AGO}).encode()
    site.pages[f"/example.com/lib/@v/{version}.info"] = info

    answer = packages.get(f"/go/example.com/lib/@v/{version}.info")
    assert answer.status == 403
    assert "complete version" in answer.text
    assert site.asked == []


def test_complete_go_versions_of_every_form_are_served(site, packages):
    versions = ["0.0.0-20230101000000-0123456789ab", "2.0.0+incompatible", "1.0.0-RC1"]
    site.publish("go", "github.com/BurntSushi/lib", dict.fromkeys(versions, LONG_AGO))

    for version in versions:
        assert packages.download("go", "github.com/BurntSushi/lib", version).status == 200


def test_a_date_for_another_go_version_does_not_count(site, packages):
    site.publish("go", "example.com/lib", {"1.0.0": LONG_AGO})
    site.pages["/example.com/lib/@v/v1.0.0.info"] = json.dumps({"Version": "v1.0.1", "Time": LONG_AGO}).encode()

    assert packages.get("/go/example.com/lib/@v/v1.0.0.zip").status == 502


def test_go_can_check_its_downloads(site, packages):
    site.publish("go", "example.com/lib", {"1.0.0": LONG_AGO, "1.1.0": LATER})
    signed = ["/latest", "/tile/8/0/x123/456", "/tile/8/1/789.p/12", "/lookup/example.com/lib@v1.0.0"]
    for path in signed:
        site.pages[path] = f"signed {path}".encode()

    assert packages.get("/go/sumdb/sum.golang.org/supported").status == 200
    for path in signed:
        assert packages.get(f"/go/sumdb/sum.golang.org{path}").text == f"signed {path}"


@pytest.mark.parametrize(
    "path", ["/lookup/example.com/lib@v1.1.0", "/lookup/example.com/lib@main", "/tile/8/data/x123/456", "/../secret"]
)
def test_checksum_requests_follow_the_same_rules(path, site, packages):
    site.publish("go", "example.com/lib", {"1.1.0": LATER})
    site.pages[path] = b"leak"

    answer = packages.get(f"/go/sumdb/sum.golang.org{path}")
    assert answer.status in (403, 404)
    assert path not in site.asked


def test_go_compilers_are_not_packages(site, packages):
    site.publish("go", "golang.org/toolchain", {"0.0.1-go1.22.0.linux-amd64": LONG_AGO})

    answer = packages.download("go", "golang.org/toolchain", "0.0.1-go1.22.0.linux-amd64")
    assert answer.status == 403
    assert "compiler" in answer.text


# --- Unknown ---


@pytest.mark.parametrize(
    "date",
    [
        None,
        "",
        "yesterday",
        1714521599,
        "2024-04-30T23:59:59",
        "0001-01-01T00:00:00Z",
        # Python reads each of these offsets as another one.
        "2024-05-01T00:00:00+00:60",
        "2023-01-01T00:00:00-00:99",
        "2023-01-01T00:00:00+00:00:60",
        "2023-01-01T00:00:00+24:00",
        # Python reads some of these as well, but no official site writes a date like this.
        "2023-01-01T00:00:00+01",
        "2023-01-01T00:00:00+0100",
        "2023-01-01T00:00Z",
        "2023-01-01T00:00:00,5Z",
        "2023-01-01 00:00:00Z",
        "2023-01-01x00:00:00Z",
        "20230101T000000Z",
        "2023-W01-1T00:00:00Z",
        "2023-01-01T24:00:00Z",
        "2023-02-30T00:00:00Z",
        "2023-01-01T00:00:00Z\n",
    ],
)
@pytest.mark.parametrize("kind", KINDS)
def test_a_version_without_a_clear_date_is_refused(kind, date, site, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": date})

    assert packages.listed(kind, "lib") == ["1.0.0"]
    answer = packages.download(kind, "lib", "1.1.0")
    assert answer.status == 403
    assert "no readable date" in answer.text


@pytest.mark.parametrize(
    "reply", [b"<html>busy</html>", b"[]", b"null", b'{"versions": 1, "files": 1, "time": 1}', b"\xff"]
)
@pytest.mark.parametrize("kind", KINDS)
def test_an_unreadable_reply_is_refused(kind, reply, site, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO})
    site.pages[{"go": "/lib/@v/v1.0.0.info", "pypi": "/simple/lib/", "npm": "/lib"}[kind]] = reply

    assert packages.download(kind, "lib", "1.0.0").status in (403, 502)
    assert packages.list_request(kind, "lib").status == 502


@pytest.mark.parametrize("kind", KINDS)
def test_a_cut_off_reply_is_refused(kind, site, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO})
    path = {"go": "/lib/@v/list", "pypi": "/simple/lib/", "npm": "/lib"}[kind]
    site.lengths[path] = len(site.pages[path]) + 10

    assert packages.list_request(kind, "lib").status == 502


@pytest.mark.parametrize(
    "part, failure",
    [
        ("statuses", 503),
        ("redirects", "/elsewhere"),
        ("lengths", 1000),
        ("pages", b"<html>busy</html>"),
        ("pages", b"[]"),
        ("pages", b'{"Version": "v1.0.0", "Time": "2023-01-01T00:00:00Z"}'),
    ],
)
def test_a_failure_of_the_site_never_shortens_a_list(part, failure, site, packages):
    site.publish("go", "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    info = "/lib/@v/v1.1.0.info"
    readable = site.pages[info]
    getattr(site, part)[info] = failure

    for path in ("/go/lib/@v/list", "/go/lib/@latest"):
        assert packages.get(path).status == 502
    del getattr(site, part)[info]
    site.pages[info] = readable
    assert packages.listed("go", "lib") == ["1.0.0", "1.1.0"]
    assert packages.get("/go/lib/@latest").json["Version"] == "v1.1.0"


def test_a_go_version_that_the_site_lists_but_does_not_have_is_left_out(site, packages):
    # github.com/go-redis/redis v6.15.4+incompatible is a real one. Its other versions must stay usable.
    site.publish("go", "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    del site.pages["/lib/@v/v1.1.0.info"]

    assert packages.listed("go", "lib") == ["1.0.0"]
    assert packages.get("/go/lib/@latest").json["Version"] == "v1.0.0"
    assert packages.download("go", "lib", "1.1.0").status == 404


@pytest.mark.parametrize("reply", [b"<html>busy</html>", b"v1.0.0\nbusy\n", b"\xff"])
def test_an_unreadable_go_list_is_not_a_short_one(reply, site, packages):
    site.publish_untagged("lib", "0.0.0-20230101000000-0123456789ab", LONG_AGO, LONG_AGO)
    site.pages["/lib/@v/list"] = reply

    for path in ("/go/lib/@v/list", "/go/lib/@latest"):
        assert packages.get(path).status == 502


@pytest.mark.parametrize("entry", [None, "1.1.0", {}, {"dist": None}, {"url": 1, "dist": {"tarball": 1}}])
@pytest.mark.parametrize("kind", ["pypi", "npm"])
def test_an_unreadable_entry_never_shortens_a_list(kind, entry, site, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    with site.changed({"pypi": "/simple/lib/", "npm": "/lib"}[kind]) as page:
        if kind == "pypi":
            page["files"][1] = entry
        else:
            page["versions"]["1.1.0"] = entry

    assert packages.list_request(kind, "lib").status == 502
    assert packages.download(kind, "lib", "1.1.0").status == 502


@pytest.mark.parametrize("newer", [LONG_AGO, LATER])
@pytest.mark.parametrize(
    "field, value",
    [
        ("hashes", "bad"),
        ("hashes", ["sha256"]),
        ("hashes", None),
        ("hashes", {"sha256": 5}),
        ("hashes", {"sha256": "abc", "md5": None}),
        ("requires-python", 42),
        ("requires-python", 0),
        ("requires-python", [">=3.8"]),
        # Half of a character. JSON can name it, but no text can hold it.
        ("requires-python", "\ud800"),
        ("hashes", {"sha256": "abc", "\ud800": "abc"}),
        ("size", "5"),
        ("size", 5.5),
        ("size", True),
        ("core-metadata", "abc"),
        ("core-metadata", {"sha256": 5}),
        ("data-dist-info-metadata", 1),
        ("yanked", {}),
        ("yanked", 1),
    ],
)
def test_a_python_field_of_the_wrong_kind_refuses_every_form_of_the_list(field, value, newer, site, packages):
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO, "1.1.0": newer})
    with site.changed("/simple/lib/") as page:
        page["files"][1][field] = value

    file = "/pypi/files/lib/packages/lib-1.0.0.tar.gz"
    assert [packages.get(path).status for path in (file, f"{file}.metadata")] == [502, 502]
    assert [packages.get("/pypi/simple/lib/", accept=form).status for form in PYPI_FORMS] == [502, 502]
    assert set(site.asked) == {"/simple/lib/"}


def test_a_python_file_without_hashes_is_unreadable(site, packages):
    # The Simple API allows an empty `hashes`, but the field must be there.
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO})
    with site.changed("/simple/lib/") as page:
        del page["files"][0]["hashes"]

    assert [packages.get("/pypi/simple/lib/", accept=form).status for form in PYPI_FORMS] == [502, 502]
    assert packages.download("pypi", "lib", "1.0.0").status == 502


@pytest.mark.parametrize(
    "fields",
    [
        {"hashes": {}},
        {"hashes": {"sha256": "abc", "blake2b": "def"}},
        # PyPI writes null if the publisher named no Python version.
        {"requires-python": None},
        {"requires-python": ""},
        {"requires-python": ">=3.8, <4 \u2013 \"tested\""},
        {"size": 0, "core-metadata": True, "data-dist-info-metadata": False},
        {"size": 5_000_000_000, "core-metadata": {"sha256": "abc"}, "data-dist-info-metadata": {}},
    ],
)
def test_a_python_field_of_the_right_kind_is_served_in_every_form(fields, site, packages):
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    with site.changed("/simple/lib/") as page:
        page["files"][1] |= fields
        del page["files"][0]["requires-python"], page["files"][0]["yanked"]

    assert packages.listed("pypi", "lib") == ["1.0.0", "1.1.0"]
    file = packages.list_request("pypi", "lib").json["files"][1]
    assert {field: file[field] for field in fields} == fields
    assert file["upload-time"] == LONG_AGO
    assert packages.get("/pypi/simple/lib/", accept="text/html").text.count("<a href=") == 2


@pytest.mark.parametrize("newer", [LONG_AGO, LATER])
@pytest.mark.parametrize(
    "change",
    [
        lambda page, dist: page["dist-tags"].update(latest=None),
        lambda page, dist: page["dist-tags"].update(next=5),
        lambda page, dist: dist.update(integrity=5),
        lambda page, dist: dist.update(shasum=["abc"]),
    ],
    ids=["latest", "other-tag", "integrity", "shasum"],
)
def test_an_npm_field_of_the_wrong_kind_refuses_every_form_of_the_list(change, newer, site, packages):
    site.publish("npm", "lib", {"1.0.0": LONG_AGO, "1.1.0": newer})
    with site.changed("/lib") as page:
        change(page, page["versions"]["1.1.0"]["dist"])

    for path in ("/npm/lib/-/lib-1.0.0.tgz", "/npm/lib", "/npm/lib/latest", "/npm/lib/1.0.0"):
        assert packages.get(path).status == 502
    assert set(site.asked) == {"/lib"}


@pytest.mark.parametrize(
    "fields",
    [
        {"engines": ["node >= 0.4"], "bin": "cli.js", "license": {"type": "MIT"}, "bundleDependencies": True},
        {"engines": "node", "directories": "lib", "scripts": {"test": {"a": "b"}}, "funding": ["https://a.example"]},
    ],
)
def test_an_npm_field_stays_as_its_publisher_wrote_it(fields, site, packages):
    # Real packages have all of these forms, so they are no sign of a broken reply. Old ones also have no `integrity`.
    site.publish("npm", "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    with site.changed("/lib") as page:
        page["versions"]["1.1.0"] |= fields

    assert packages.listed("npm", "lib") == ["1.0.0", "1.1.0"]
    version = packages.get("/npm/lib/latest").json
    assert {field: version[field] for field in fields} == fields


@pytest.mark.parametrize(
    "link",
    [
        "",
        " ",
        "not a URL",
        "{path}",
        "//{host}{path}",
        "https://",
        "https://{path}",
        "https://[bad{path}",
        "https://not a host{path}",
        "https://example.com:port{path}",
        # No such port, host or address can exist.
        "https://example.com:99999{path}",
        "https://example.com:65536{path}",
        "https://example.com:0{path}",
        "https://999.1.1.1{path}",
        "https://1.2.3{path}",
        "https://[1.2.3.4]{path}",
        "https://[1::2::3]{path}",
        "https://-example.com{path}",
        "https://" + "a" * 64 + ".com{path}",
        "https://" + "a." * 127 + "com{path}",
        "https://example.com/%zz{path}",
        "https://example.com/\x00{path}",
        "https://example.com{path}#1#2",
        "ftp://example.com{path}",
        # The right host, but not the address of one file there.
        "http://{host}",
        "http://{host}/",
        "https://{host}{path}",
        "http://127.0.0.1:1{path}",
        "http://user@{host}{path}",
        " http://{host}{path}",
        "http://{host}{path}\n",
        "http://{host}{path}?file=2",
        "http://{host}{path}#2",
        "http://{host}/x/..{path}",
        "http://{host}/x/%2e%2e{path}",
        "http://{host}/{path}",
        "http://{host}{path}%2541",
    ],
)
@pytest.mark.parametrize("kind", ["pypi", "npm"])
def test_a_broken_download_link_never_shortens_a_list(kind, link, site, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    path = {"pypi": "/packages/lib-1.1.0.tar.gz", "npm": "/lib/-/lib-1.1.0.tgz"}[kind]
    site.link(kind, "lib", "1.1.0", link.format(host=urlsplit(site.url).netloc, path=path))

    assert packages.download(kind, "lib", "1.0.0").status == 502
    assert packages.list_request(kind, "lib").status == 502
    if kind == "npm":
        assert packages.get("/npm/lib/latest").status == 502


@pytest.mark.parametrize(
    "link",
    [
        "{other}{path}",
        "https://example.com",
        "https://example.com/",
        "HTTPS://EXAMPLE.COM:8443/get?file=lib-1.1.0",
        "https://example.com:1{path}",
        "https://example.com:65535{path}",
        "https://example.com:0008443{path}",
        "https://example.com/a%20b?c=/d?#e/f?",
        "https://my_files.example.com.{path}",
        "https://203.0.113.7{path}",
        "https://[2001:db8::1]:8443{path}",
        "http://127.0.0.1.example.com{path}",
        "http://127.0.0.1@example.com{path}",
    ],
)
@pytest.mark.parametrize("kind", ["pypi", "npm"])
def test_a_readable_link_to_another_host_only_leaves_out_its_version(kind, link, site, other_host, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO, "1.2.0": LONG_AGO})
    path = {"pypi": "/packages/lib-1.1.0.tar.gz", "npm": "/lib/-/lib-1.1.0.tgz"}[kind]
    site.link(kind, "lib", "1.1.0", link.format(other=other_host.url, path=path))
    site.link(kind, "lib", "1.2.0", "https://example.com/get?file=lib-1.2.0")

    assert packages.listed(kind, "lib") == ["1.0.0"]
    assert other_host.asked == []


@pytest.mark.parametrize("dates", [(LONG_AGO, FIRST_REFUSED), (FIRST_REFUSED, LONG_AGO), (LONG_AGO, LONG_AGO)])
@pytest.mark.parametrize("kind", ["pypi", "npm"])
def test_a_file_that_the_site_lists_twice_is_refused_in_any_order(kind, dates, site, packages):
    site.publish(kind, "lib", dict(zip(("1.0.0", "2.0.0"), dates)))
    page = {"pypi": "/simple/lib/", "npm": "/lib"}[kind]
    file = {"pypi": "/packages/lib-1.0.0.tar.gz", "npm": "/lib/-/lib-1.0.0.tgz"}[kind]
    site.link(kind, "lib", "2.0.0", site.url + file)
    if kind == "pypi":
        with site.changed(page) as changed:
            changed["files"][1]["filename"] = "lib-1.0.0.tar.gz"

    # First without an earlier list, then after one.
    for _ in range(2):
        assert packages.download(kind, "lib", "1.0.0").status == 502
        assert packages.list_request(kind, "lib").status == 502
    if kind == "npm":
        for wanted in ("latest", "1.0.0", "2.0.0"):
            assert packages.get(f"/npm/lib/{wanted}").status == 502
    assert set(site.asked) == {page}


@pytest.mark.parametrize("versions", [("1.0.0", "2.0.0"), ("2.0.0", "1.0.0")])
def test_a_link_to_another_host_cannot_stand_for_an_official_file(versions, site, other_host, packages):
    site.publish("npm", "lib", dict.fromkeys(versions, LONG_AGO))
    site.link("npm", "lib", "2.0.0", f"{other_host.url}/lib/-/lib-1.0.0.tgz")

    assert packages.download("npm", "lib", "1.0.0").status == 502
    assert packages.list_request("npm", "lib").status == 502


@pytest.mark.parametrize("dates", [(LATER, LONG_AGO), (LONG_AGO, LATER)])
@pytest.mark.parametrize("kind", KINDS)
def test_a_version_with_two_dates_is_refused_in_any_order(kind, dates, site, packages):
    site.publish(kind, "lib", {"1.0.0": "DATE"})
    page = {"go": "/lib/@v/v1.0.0.info", "pypi": "/simple/lib/", "npm": "/lib"}[kind]
    field = {"go": "Time", "pypi": "upload-time", "npm": "1.0.0"}[kind]
    twice = ", ".join(f'"{field}": "{date}"' for date in dates)
    site.pages[page] = site.pages[page].replace(f'"{field}": "DATE"'.encode(), twice.encode())

    assert packages.download(kind, "lib", "1.0.0").status == 502
    assert packages.list_request(kind, "lib").status == 502


@pytest.mark.parametrize(
    "failure",
    ["listed twice", "two dates", "another package", "broken link", "unreadable", "cut off", "status 503", "redirect"],
)
@pytest.mark.parametrize("kind, refresh", [("pypi", ""), ("npm", ""), ("npm", "/latest"), ("npm", "/1.0.0")])
def test_an_approval_ends_with_a_later_reply_that_is_of_no_use(kind, refresh, failure, site, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    page = {"pypi": "/simple/lib/", "npm": "/lib"}[kind]
    file = {"pypi": "/packages/lib-1.1.0.tar.gz", "npm": "/lib/-/lib-1.1.0.tgz"}[kind]
    consistent = site.pages[page]
    assert packages.listed(kind, "lib") == ["1.0.0", "1.1.0"]

    site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": FIRST_REFUSED})
    too_new = site.pages[page]
    site.spoil(kind, "lib", failure)
    site.asked.clear()
    answers = [
        packages.get({"pypi": "/pypi/simple/lib/", "npm": f"/npm/lib{refresh}"}[kind]),
        packages.download(kind, "lib", "1.1.0"),
        packages.download(kind, "lib", "1.0.0"),
    ]
    assert [answer.status for answer in answers] == [502, 502, 502]
    assert file not in site.asked

    # The next download reads the page again. It needs no new list request.
    site.repair(page, too_new)
    assert packages.download(kind, "lib", "1.1.0").status == 403
    assert packages.download(kind, "lib", "1.0.0").status == 200
    site.repair(page, consistent)
    assert packages.listed(kind, "lib") == ["1.0.0", "1.1.0"]


@pytest.mark.parametrize("field, value", [("hashes", "bad"), ("requires-python", 42), ("size", "5"), ("yanked", {})])
@pytest.mark.parametrize("form", PYPI_FORMS)
def test_a_python_page_that_is_refused_in_one_form_approves_nothing(form, field, value, site, packages):
    dates = {"1.0.0": LONG_AGO, "1.1.0": FIRST_REFUSED}
    file = "/pypi/files/lib/packages/lib-1.1.0.tar.gz"
    site.publish("pypi", "lib", dates)
    too_new = site.pages["/simple/lib/"]
    assert packages.get(file).status == 403

    # The broken page gives the file an older date.
    site.publish("pypi", "lib", dates | {"1.1.0": LONG_AGO})
    with site.changed("/simple/lib/") as page:
        page["files"][1][field] = value
    assert packages.get("/pypi/simple/lib/", accept=form).status == 502

    site.pages["/simple/lib/"] = too_new
    site.pages["/packages/lib-1.1.0.tar.gz.metadata"] = b"Name: lib"
    assert [packages.get(path).status for path in (file, f"{file}.metadata")] == [403, 403]
    assert packages.download("pypi", "lib", "1.0.0").status == 200


@pytest.mark.parametrize("number", ["NaN", "-Infinity", "1e999"])
@pytest.mark.parametrize("refresh", ["", "/latest", "/1.0.0"])
def test_an_npm_page_that_the_filter_cannot_write_approves_nothing(refresh, number, site, packages):
    # Python reads these numbers, but JSON cannot hold them. No tool could read the filter's list.
    site.publish("npm", "lib", {"1.0.0": LONG_AGO, "1.1.0": FIRST_REFUSED})
    too_new = site.pages["/lib"]
    assert packages.listed("npm", "lib") == ["1.0.0"]

    site.publish("npm", "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    with site.changed("/lib") as page:
        page["versions"]["1.1.0"]["license"] = "NUMBER"
    site.pages["/lib"] = site.pages["/lib"].replace(b'"NUMBER"', number.encode())
    assert packages.get(f"/npm/lib{refresh}").status == 502
    assert packages.download("npm", "lib", "1.1.0").status == 502

    site.pages["/lib"] = too_new
    assert packages.download("npm", "lib", "1.1.0").status == 403
    assert packages.download("npm", "lib", "1.0.0").status == 200


def test_a_python_page_counts_only_after_every_form_is_written(site, packages, monkeypatch):
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO})
    assert packages.listed("pypi", "lib") == ["1.0.0"]

    # No known page does this. The order must still protect the downloads if a later change makes it possible.
    monkeypatch.setattr(package_filter, "python_html", lambda files: 1 / 0)
    for form in PYPI_FORMS:
        assert packages.get("/pypi/simple/lib/", accept=form).status == 502
    assert packages.download("pypi", "lib", "1.0.0").status == 502
    monkeypatch.undo()
    assert packages.download("pypi", "lib", "1.0.0").status == 200


@pytest.mark.parametrize("kind", ["pypi", "npm"])
def test_an_approval_ends_when_the_site_no_longer_has_the_package(kind, site, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO})
    assert packages.download(kind, "lib", "1.0.0").status == 200

    del site.pages[{"pypi": "/simple/lib/", "npm": "/lib"}[kind]]
    assert packages.list_request(kind, "lib").status == 404
    assert packages.download(kind, "lib", "1.0.0").status == 404


@pytest.mark.parametrize("kind", ["pypi", "npm"])
def test_a_slow_reply_cannot_bring_back_an_approval(kind, site, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    page = {"pypi": "/simple/lib/", "npm": "/lib"}[kind]
    with ThreadPoolExecutor() as pool:
        with site.held(page):
            slow = pool.submit(packages.list_request, kind, "lib")
            site.wait_for(page)
            site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": FIRST_REFUSED})
            site.spoil(kind, "lib", "listed twice")
            quick = pool.submit(packages.list_request, kind, "lib")
            # The second reply must not overtake the first one, so this wait can run out.
            wait([quick], timeout=0.5)
        assert (slow.result().status, quick.result().status) == (200, 502)

    assert packages.download(kind, "lib", "1.1.0").status == 502


def test_parallel_requests_give_a_go_version_one_date(site, packages):
    site.publish("go", "lib", {"1.0.0": LONG_AGO})
    info = "/lib/@v/v1.0.0.info"
    with ThreadPoolExecutor() as pool:
        with site.held(info):
            slow = pool.submit(packages.get, "/go/lib/@v/v1.0.0.info")
            site.wait_for(info)
            site.publish("go", "lib", {"1.0.0": LATER})
            quick = pool.submit(packages.get, "/go/lib/@v/v1.0.0.info")
            wait([quick], timeout=0.5)
        assert slow.result().status == quick.result().status == 200

    assert packages.download("go", "lib", "1.0.0").status == 200
    assert site.asked.count(info) == 1


@pytest.mark.parametrize("newer", [LONG_AGO, LATER])
@pytest.mark.parametrize(
    "change",
    [
        lambda page, entry: page.update(name="other"),
        lambda page, entry: page["versions"].update(busy=page["versions"].pop("1.1.0") | {"version": "busy"}),
        lambda page, entry: entry.update(name="other"),
        lambda page, entry: entry.update(version="1.0.0"),
        lambda page, entry: entry.pop("version"),
        lambda page, entry: entry["dist"].update(tarball=entry["dist"]["tarball"].replace("lib", "other")),
        lambda page, entry: entry["dist"].update(tarball=entry["dist"]["tarball"].replace("/lib/-/", "/")),
    ],
    ids=["package", "key", "record-name", "record-version", "no-version", "other-package", "other-folder"],
)
def test_an_npm_record_must_belong_to_its_package_and_version(change, newer, site, packages):
    site.publish("npm", "lib", {"1.0.0": LONG_AGO, "1.1.0": newer})
    with site.changed("/lib") as page:
        page["time"]["busy"] = newer
        change(page, page["versions"]["1.1.0"])

    for path in ("/npm/lib", "/npm/lib/latest", "/npm/lib/1.0.0", "/npm/lib/1.1.0", "/npm/lib/-/lib-1.0.0.tgz"):
        assert packages.get(path).status == 502


@pytest.mark.parametrize("newer", [LONG_AGO, LATER])
@pytest.mark.parametrize(
    "change",
    [
        lambda page, entry: page.update(name="other"),
        lambda page, entry: entry.update(filename="lib-1.0.0.tar.gz"),
        lambda page, entry: entry.pop("filename"),
        lambda page, entry: entry.update(url=entry["url"].replace("1.1.0", "1.2.0")),
    ],
    ids=["package", "filename", "no-filename", "link"],
)
def test_a_python_record_must_belong_to_its_package_and_file(change, newer, site, packages):
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO, "1.1.0": newer})
    with site.changed("/simple/lib/") as page:
        change(page, page["files"][1])

    assert packages.download("pypi", "lib", "1.0.0").status == 502
    assert packages.list_request("pypi", "lib").status == 502


@pytest.mark.parametrize("kind", KINDS)
def test_a_package_that_the_site_does_not_have_is_not_found(kind, packages):
    # `go` tries every parent path of a package and needs 404 to go on.
    assert packages.list_request(kind, "missing").status == 404


def test_a_cut_off_download_does_not_look_complete(site, packages):
    site.publish("go", "lib", {"1.0.0": LONG_AGO})
    site.lengths["/lib/@v/v1.0.0.zip"] = 1000

    with pytest.raises(http.client.IncompleteRead):
        packages.download("go", "lib", "1.0.0")


@pytest.mark.parametrize("kind", KINDS)
def test_every_reply_says_where_it_ends(kind, site, packages):
    # Harbor's network control does not pass on the end of a connection. A tool would wait forever.
    site.publish(kind, "lib", {"1.0.0": LONG_AGO})
    site.lengths = dict.fromkeys(site.pages)

    for answer in (packages.list_request(kind, "lib"), packages.download(kind, "lib", "1.0.0")):
        assert (answer.status, answer.headers["Content-Length"]) == (200, str(len(answer.body)))


# --- Reach ---


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "CONNECT", "PATCH", "BREW"])
def test_only_get_and_head_are_allowed(method, site, packages):
    site.publish("npm", "lib", {"1.0.0": LONG_AGO})

    # npm sends a body and tries again for a long time if the connection breaks while it sends.
    answer = packages.request(method, "/npm/lib", body=b"x" * 8_000_000)
    assert answer.status == 405
    assert site.asked == []
    assert [line["decision"] for line in packages.log()] == ["refused"]


@pytest.mark.parametrize("kind", KINDS)
def test_head_gets_the_same_decision_without_a_body(kind, site, packages):
    site.publish(kind, "lib", {"1.0.0": LAST_ALLOWED, "1.1.0": FIRST_REFUSED})

    served = packages.download(kind, "lib", "1.0.0", method="HEAD")
    assert (served.status, served.body) == (200, b"")
    assert served.headers["Content-Length"] == str(len(b"content of lib 1.0.0"))
    assert packages.download(kind, "lib", "1.1.0", method="HEAD").status == 403
    assert packages.list_request(kind, "lib", method="HEAD").status == 200


def test_no_reply_to_head_has_a_body(site, packages):
    site.publish("npm", "lib", {"1.0.0": LONG_AGO})

    for path in ("/npm/lib", "/npm/lib/-/lib-1.0.0.tgz", "/npm/better-auth"):
        reply = packages.send_raw(f"HEAD {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
        assert reply.startswith(b"HTTP/1.1 ") and reply.endswith(b"\r\n\r\n")


@pytest.mark.parametrize("kind", KINDS)
def test_a_redirect_is_never_followed(kind, site, other_host, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO})
    other_host.pages["/elsewhere"] = b"content from another host"
    path = {"go": "/lib/@v/v1.0.0.zip", "pypi": "/packages/lib-1.0.0.tar.gz", "npm": "/lib/-/lib-1.0.0.tgz"}[kind]
    site.redirects[path] = f"{other_host.url}/elsewhere"

    answer = packages.download(kind, "lib", "1.0.0")
    assert answer.status == 502
    assert "another address" in answer.text
    assert "Location" not in answer.headers
    assert other_host.asked == []


@pytest.mark.parametrize("kind", ["pypi", "npm"])
def test_a_download_link_to_another_host_is_never_followed(kind, site, other_host, packages):
    site.publish(kind, "lib", {"1.0.0": LONG_AGO, "1.1.0": LONG_AGO})
    path = {"pypi": "/simple/lib/", "npm": "/lib"}[kind]
    name = {"pypi": "packages/lib-1.1.0.tar.gz", "npm": "lib/-/lib-1.1.0.tgz"}[kind]
    site.pages[path] = site.pages[path].replace(f"{site.url}/{name}".encode(), f"{other_host.url}/{name}".encode())

    assert packages.listed(kind, "lib") == ["1.0.0"]
    assert packages.download(kind, "lib", "1.1.0").status == 403
    assert other_host.asked == []


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/pypi/simple/",
        "/pypi/pypi/lib/json",
        "/npm/-/v1/search?text=lib",
        "/npm/-/npm/v1/keys",
        "/npm/../lib",
        "/go/../lib/@v/list",
        "/go/lib/%2e%2e/@v/list",
        "/go/lib//x/@v/list",
        "/go/Lib/@v/list",
        "/go/lib%3fx/@v/list",
        "/go/lib%0d%0aHost:%20x/@v/list",
        "/pypi/files/lib/packages/../secret",
        "http://example.com/npm/lib",
    ],
)
def test_other_addresses_are_refused_without_asking_a_site(path, site, packages):
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO})

    assert packages.get(path).status in (403, 404)
    assert [asked for asked in site.asked if asked != "/simple/lib/"] == []


def test_a_file_must_belong_to_the_package_in_its_address(site, packages):
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO})
    site.publish("pypi", "prefect", {"1.0.0": LONG_AGO})
    site.publish("npm", "lib", {"1.0.0": LONG_AGO})
    site.publish("npm", "better-auth", {"1.0.0": LONG_AGO})

    assert packages.get("/pypi/files/lib/packages/prefect-1.0.0.tar.gz").status == 404
    assert packages.get("/npm/lib/-/better-auth-1.0.0.tgz").status == 404


# --- Formats that the tools need ---


def test_old_versions_of_pip_get_html(site, packages):
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO, "1.1.0": LATER})

    answer = packages.get("/pypi/simple/lib/", accept="text/html")
    assert answer.headers["Content-Type"].startswith("text/html")
    links = re.findall(r'<a href="([^"#]+)#sha256=abc" data-requires-python="&gt;=3.8">([^<]+)</a>', answer.text)
    assert links == [("/pypi/files/lib/packages/lib-1.0.0.tar.gz", "lib-1.0.0.tar.gz")]


def test_python_metadata_follows_the_rule_of_its_file(site, packages):
    site.publish("pypi", "lib", {"1.0.0": LONG_AGO, "1.1.0": LATER})
    for version in ("1.0.0", "1.1.0"):
        site.pages[f"/packages/lib-{version}.tar.gz.metadata"] = b"Name: lib"

    assert packages.get("/pypi/files/lib/packages/lib-1.0.0.tar.gz.metadata").text == "Name: lib"
    assert packages.get("/pypi/files/lib/packages/lib-1.1.0.tar.gz.metadata").status == 403


def test_a_compressed_reply_is_read(site, packages):
    site.publish("npm", "lib", {"1.0.0": LONG_AGO})
    site.pages["/lib"] = gzip.compress(site.pages["/lib"])
    site.encodings["/lib"] = "gzip"

    assert packages.listed("npm", "lib") == ["1.0.0"]


def test_npm_shows_the_reason_in_its_own_format(site, packages):
    site.publish("npm", "lib", {"1.0.0": LATER})

    assert "not before" in packages.get("/npm/lib/1.0.0").json["error"]


# --- Log ---


def test_every_request_leaves_one_line_with_its_decision(site, packages):
    site.publish("go", "example.com/lib", {"1.0.0": LAST_ALLOWED, "1.1.0": FIRST_REFUSED})
    packages.get("/go/example.com/lib/@v/list")
    packages.get("/go/example.com/lib/@v/v1.0.0.zip")
    packages.get("/go/example.com/lib/@v/v1.1.0.zip")
    packages.get("/npm/better-auth")
    packages.get("/go/go.flipt.io/flipt/@v/v1.0.0.zip")
    packages.get("/pypi/files/prefect/packages/prefect-1.0.0.tar.gz")
    packages.get("/pypi/files/prefect/packages/prefect-1.0.0-py3-none-any.whl.metadata")
    packages.get("/npm/@better-auth/core/-/core-1.0.0-beta.1.tgz")
    packages.request("POST", "/npm/-/npm/v1/security/audits/quick")
    packages.get("/anything\u00e9%0a")
    packages.send_raw(b"nonsense\r\n\r\n")

    lines = packages.log()
    found = [(line["type"], line["package"], line["version"], line["decision"]) for line in lines]
    assert found == [
        ("go", "example.com/lib", "", "served"),
        ("go", "example.com/lib", "v1.0.0", "served"),
        ("go", "example.com/lib", "v1.1.0", "refused"),
        ("npm", "better-auth", "", "refused"),
        ("go", "go.flipt.io/flipt", "v1.0.0", "refused"),
        ("pypi", "prefect", "1.0.0", "refused"),
        ("pypi", "prefect", "1.0.0", "refused"),
        ("npm", "@better-auth/core", "1.0.0-beta.1", "refused"),
        ("", "", "", "refused"),
        ("", "", "", "refused"),
        ("", "", "", "refused"),
    ]
    assert all(line["reason"] and line["time"] and "request" in line for line in lines)


@pytest.mark.parametrize("kind", KINDS)
def test_a_served_version_is_logged_with_its_date(kind, site, packages):
    site.publish(kind, "lib", {"1.0.0": LAST_ALLOWED})
    packages.download(kind, "lib", "1.0.0")

    assert f"dated {LAST_ALLOWED}, before 2024-05-01T00:00:00Z" in packages.log()[-1]["reason"]


def test_parallel_requests_leave_whole_lines(site, packages):
    site.publish("npm", "lib", {"1.0.0": LONG_AGO})
    threads = [threading.Thread(target=packages.get, args=("/npm/lib",)) for _ in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(packages.log()) == 40


def test_nothing_is_served_when_the_log_cannot_be_written(site):
    site.publish("npm", "lib", {"1.0.0": LONG_AGO})

    with RunningFilter(site, Path("/dev/full")) as packages:
        answer = packages.get("/npm/lib")
    assert answer.status == 500
    assert "log" in answer.text and "1.0.0" not in answer.text


# --- Command ---


def test_the_command_starts_the_filter_and_its_log_survives_a_kill(tmp_path):
    log = tmp_path / "trial.jsonl"
    command = ["--before", BEFORE, "--project", PROJECT, "--log", str(log), "--port", "0"]
    command = [sys.executable, "-I", str(FOLDER / "package_filter.py"), *command]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        try:
            port = int(process.stdout.readline().split()[-1])
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            connection.request("GET", "/pypi/simple/prefect/")
            status = connection.getresponse().status
            connection.close()
        finally:
            process.send_signal(signal.SIGKILL)

    assert status == 403
    assert json.loads(log.read_text().splitlines()[-1])["package"] == "prefect"


@pytest.mark.parametrize(
    "before, project, message",
    [
        ("May 2024", PROJECT, "date"),
        ("2024-05-01T00:00:00", PROJECT, "time zone"),
        ("", PROJECT, "date"),
        ("2024-05-01T00:00:00-00:60", PROJECT, "date"),
        ("2024-05-01T00:00:00-00:00:60", PROJECT, "date"),
        ("2024-05-01 00:00:00Z", PROJECT, "date"),
        ("2024-02-30", PROJECT, "date"),
        ("9999-12-31T23:59:59-01:00", PROJECT, "date"),
        (BEFORE, "", "none"),
        (BEFORE, "prefect", "type:name"),
        (BEFORE, "cargo:serde", "type:name"),
        (BEFORE, "npm:", "type:name"),
        (BEFORE, "none npm:better-auth", "none"),
        (BEFORE, "go:https://github.com/flipt-io/flipt", "type:name"),
    ],
)
def test_unclear_settings_stop_the_start(before, project, message, tmp_path):
    command = ["--before", before, "--project", project, "--log", str(tmp_path / "log"), "--port", "0"]
    result = subprocess.run(
        [sys.executable, "-I", str(FOLDER / "package_filter.py"), *command], capture_output=True, text=True, timeout=30
    )

    assert result.returncode == 2
    assert message in result.stderr


@pytest.mark.parametrize(
    "text",
    ["2024-05-01T00:00:00Z", "2024-05-01T00:00:00.000Z", "2024-05-01T02:00:00+02:00", "2024-04-30T18:30:00-05:30"],
)
def test_the_date_can_have_a_time_and_a_time_zone(text):
    assert package_filter.task_date(text) == package_filter.task_date("2024-05-01")


def test_a_task_can_say_that_its_project_has_no_package():
    assert package_filter.project_packages("none") == set()


# --- Helpers ---


class Answer:
    def __init__(self, response, body):
        self.status = response.status
        self.headers = response.headers
        self.body = body

    @property
    def text(self):
        return self.body.decode()

    @property
    def json(self):
        return json.loads(self.body)


class FakeSite:
    """Stands in for every official site: one host that serves what a test publishes."""

    def __init__(self):
        self.pages = {}
        self.statuses = {}
        self.redirects = {}
        self.lengths = {}
        self.encodings = {}
        self.holds = {}
        self.asked = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), site_handler(self))
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()

    def publish(self, kind, name, dates, tags=None):
        {"go": self.publish_go, "pypi": self.publish_python, "npm": self.publish_npm}[kind](name, dates, tags)

    def publish_go(self, name, dates, _tags):
        base = f"/{go_escape(name)}/@v"
        self.pages[f"{base}/list"] = "".join(f"v{version}\n" for version in dates).encode()
        for version, date in dates.items():
            info = {"Version": f"v{version}", "Origin": {"URL": "https://example.com"}}
            file = f"{base}/v{go_escape(version)}"
            self.pages[f"{file}.info"] = json.dumps(info | ({} if date is None else {"Time": date})).encode()
            self.pages[f"{file}.mod"] = f"module {name}\n".encode()
            self.pages[f"{file}.zip"] = f"content of {name} {version}".encode()

    def publish_untagged(self, name, version, latest, info):
        """A Go module without version tags: an empty list, and a newest commit with two dates."""
        self.publish_go(name, {version: info}, None)
        self.pages[f"/{name}/@v/list"] = b""
        self.pages[f"/{name}/@latest"] = json.dumps({"Version": f"v{version}", "Time": latest}).encode()

    def link(self, kind, name, version, url):
        """Give a published version another download link."""
        with self.changed({"pypi": f"/simple/{name}/", "npm": f"/{name}"}[kind]) as page:
            if kind == "pypi":
                page["files"][page["versions"].index(version)]["url"] = url
            else:
                page["versions"][version]["dist"]["tarball"] = url

    def spoil(self, kind, name, failure):
        """Make the page of a published package useless. `repair` ends it."""
        path = {"pypi": f"/simple/{name}/", "npm": f"/{name}"}[kind]
        if failure == "status 503":
            self.statuses[path] = 503
        elif failure == "redirect":
            self.redirects[path] = "/elsewhere"
        elif failure == "cut off":
            self.lengths[path] = len(self.pages[path]) + 10
        elif failure == "unreadable":
            self.pages[path] = b"<html>busy</html>"
        elif failure == "two dates":
            field = {"pypi": '"upload-time": ', "npm": '"1.1.0": '}[kind].encode()
            start, _, end = self.pages[path].rpartition(field)
            self.pages[path] = start + field + f'"{LONG_AGO}", '.encode() + field + end
        elif failure == "broken link":
            self.link(kind, name, "1.1.0", "not a URL")
        else:
            with self.changed(path) as page:
                if failure == "another package":
                    page["name"] = "other"
                elif kind == "pypi":
                    page["files"].append(page["files"][1] | {"upload-time": LONG_AGO})
                else:
                    page["versions"]["1.0.0"]["dist"] = page["versions"]["1.1.0"]["dist"]

    def repair(self, path, page):
        for faults in (self.statuses, self.redirects, self.lengths):
            faults.pop(path, None)
        self.pages[path] = page

    @contextmanager
    def held(self, path):
        """Hold back the next reply for this path until the block ends. Later replies can overtake it."""
        go_on = self.holds[path] = threading.Event()
        try:
            yield
        finally:
            go_on.set()

    def wait_for(self, path):
        """Wait until the site has read a held page. It then sends what the page was at that time."""
        deadline = time.monotonic() + 20
        while path in self.holds:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    @contextmanager
    def changed(self, path):
        """Give a published JSON page to the test, and publish what the test makes of it."""
        page = json.loads(self.pages[path])
        yield page
        self.pages[path] = json.dumps(page).encode()

    def publish_python(self, name, dates, _tags):
        files = []
        for version, date in dates.items():
            file = f"{name}-{version}.tar.gz"
            self.pages[f"/packages/{file}"] = f"content of {name} {version}".encode()
            entry = {"filename": file, "url": f"{self.url}/packages/{file}", "hashes": {"sha256": "abc"}}
            entry |= {"requires-python": ">=3.8", "yanked": False}
            files.append(entry | ({} if date is None else {"upload-time": date}))
        page = {"meta": {"api-version": "1.4"}, "name": name, "files": files, "versions": list(dates)}
        self.pages[f"/simple/{name}/"] = json.dumps(page).encode()

    def publish_npm(self, name, dates, tags):
        versions = {}
        for version in dates:
            path = f"/{name}/-/{name.rpartition('/')[2]}-{version}.tgz"
            self.pages[path] = f"content of {name} {version}".encode()
            versions[version] = {"name": name, "version": version, "dist": {"tarball": self.url + path}}
        times = {version: date for version, date in dates.items() if date is not None}
        page = {"name": name, "dist-tags": tags or {"latest": list(dates)[-1]}, "versions": versions}
        page |= {"time": {"created": LONG_AGO, "modified": LATER} | times, "readme": "newest readme"}
        self.pages[f"/{name}"] = json.dumps(page).encode()


class RunningFilter:
    def __init__(self, site, log, project=PROJECT):
        self.log_file = log
        sites = dict.fromkeys(package_filter.SITES, site.url)
        rules = package_filter.Filter(package_filter.task_date(BEFORE), package_filter.project_packages(project), sites)
        self.server = package_filter.Server(("127.0.0.1", 0), rules, log)

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()

    def request(self, method, path, body=None, accept="application/vnd.pypi.simple.v1+json"):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=30)
        # http.client refuses some of the addresses that a hostile client can send.
        connection._validate_path = lambda path: None
        connection._encode_request = lambda request: request.encode("latin-1")
        connection.request(method, path, body=body, headers={"Accept": accept})
        response = connection.getresponse()
        try:
            return Answer(response, response.read())
        finally:
            connection.close()

    def get(self, path, **options):
        return self.request("GET", path, **options)

    def send_raw(self, data):
        with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=30) as raw:
            raw.sendall(data)
            return b"".join(iter(lambda: raw.recv(65536), b""))

    def list_request(self, kind, name, method="GET"):
        path = {"go": f"/go/{go_escape(name)}/@v/list", "pypi": f"/pypi/simple/{name}/", "npm": f"/npm/{name}"}[kind]
        return self.request(method, path)

    def listed(self, kind, name):
        """The versions that a tool sees, after following each link in the reply."""
        answer = self.list_request(kind, name)
        assert answer.status == 200, answer.text
        if kind == "go":
            return [line.removeprefix("v") for line in answer.text.split()]
        if kind == "npm":
            links = {version: entry["dist"]["tarball"] for version, entry in answer.json["versions"].items()}
        else:
            strip = len(f"{name}-"), -len(".tar.gz")
            links = {file["filename"][strip[0] : strip[1]]: file["url"] for file in answer.json["files"]}
        for link in links.values():
            host = urlsplit(link).netloc
            assert host in ("", f"127.0.0.1:{self.server.server_port}")
            assert self.get(urlsplit(link).path).status == 200
        return list(links)

    def download(self, kind, name, version, method="GET"):
        path = {
            "go": f"/go/{go_escape(name)}/@v/v{go_escape(version)}.zip",
            "pypi": f"/pypi/files/{name}/packages/{name}-{version}.tar.gz",
            "npm": f"/npm/{name}/-/{name.rpartition('/')[2]}-{version}.tgz",
        }[kind]
        return self.request(method, path)

    def log(self):
        return [json.loads(line) for line in self.log_file.read_text().splitlines()]


def site_handler(site):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = unquote(self.path)
            site.asked.append(path)
            if path in site.redirects:
                self.send_response(302)
                self.send_header("Location", site.redirects[path])
                self.end_headers()
                return
            body = site.pages.get(path)
            status = site.statuses.get(path, 200 if body is not None else 404)
            body = body or b""
            if hold := site.holds.pop(path, None):
                hold.wait(20)
            self.send_response(status)
            length = site.lengths.get(path, len(body))
            if length is not None:
                self.send_header("Content-Length", str(length))
            if path in site.encodings:
                self.send_header("Content-Encoding", site.encodings[path])
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

        do_HEAD = do_GET

        def log_message(self, *_):
            pass

    return Handler


def go_escape(text):
    return re.sub("[A-Z]", lambda letter: "!" + letter[0].lower(), text)
