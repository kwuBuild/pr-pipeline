"""Package filter: the only way to Go, Python and npm packages for a closed container.

It serves versions that are older than a task's date, and never the project that
the task is about. README.md describes the rules and how to start it.

Each request takes the same way: a rule decides, the decision goes into the log,
and only then does the reply start. A rule refuses by raising `Refused`.
"""

import argparse
import gzip
import html
import ipaddress
import json
import os
import re
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import RLock
from types import NoneType
from urllib.parse import quote, unquote, urlsplit

# The only hosts that the filter ever connects to.
SITES = {
    "go": "https://proxy.golang.org",
    "go-checksums": "https://sum.golang.org",
    "pypi": "https://pypi.org",
    "pypi-files": "https://files.pythonhosted.org",
    "npm": "https://registry.npmjs.org",
}
SITE_TIMEOUT = 60
CHUNK = 256 * 1024
BODY_LIMIT = 10 * 1024 * 1024
GO_LIST_WORKERS = 32

TEXT = "text/plain; charset=utf-8"
HTML = "text/html; charset=utf-8"
PYPI_JSON = "application/vnd.pypi.simple.v1+json"

# The Go module proxy protocol writes an upper-case letter as "!" and its lower-case letter.
GO_PART = r"(?:[a-z0-9._~-]|![a-z])+"
GO_REQUEST = re.compile(
    rf"(?P<module>{GO_PART}(?:/{GO_PART})*)/@(?:latest|v/list|v/(?P<version>[^/]+)\.(?P<file>info|mod|zip))"
)
GO_VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+incompatible)?")
# gopkg.in writes the major version of a module after a dot: gopkg.in/yaml.v3, gopkg.in/src-d/go-git.v4.
GOPKG_MAJOR = re.compile(r"^(gopkg\.in/(?:[^/.]+/)?[^/]+)\.v[0-9]+(?:-unstable)?(?=/|$)")
GO_LOOKUP = re.compile(rf"lookup/(?P<module>{GO_PART}(?:/{GO_PART})*)@(?P<version>[^/@]+)")
GO_TILE = re.compile(r"latest|tile/[0-9]+/[0-9]+/(?:x[0-9]{3}/)*[0-9]{3}(?:\.p/[0-9]+)?")

PYTHON_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
PYTHON_REQUEST = re.compile(rf"(?:simple/(?P<page>{PYTHON_NAME})/?|files/(?P<name>{PYTHON_NAME})(?P<path>/.+))")
# What pip and uv read to choose and check a file, with the kinds of value that PyPI's JSON Simple API gives it. Only
# `filename` and `hashes` must be there. Null says the same as a missing field.
PYTHON_FILE_FIELDS = {
    "filename": (str,),
    "hashes": (dict,),
    "requires-python": (str, NoneType),
    "size": (int, NoneType),
    "core-metadata": (bool, dict, NoneType),
    "data-dist-info-metadata": (bool, dict, NoneType),
    "yanked": (bool, str, NoneType),
}

NPM_PART = r"[A-Za-z0-9_~!'()*.-]+"
NPM_NAME = rf"(?:@{NPM_PART}/)?{NPM_PART}"
NPM_REQUEST = re.compile(rf"(?P<name>{NPM_NAME})(?:/-/(?P<file>.+)|/(?P<wanted>[^/]+))?")
# What npm, pnpm and Yarn read to install a version or to write a lock file. All of it is fixed when the version
# is published. `deprecated` is missing on purpose: it can come years later, and npm then avoids the version.
# The publisher writes these fields, and real packages have odd values in them, such as a list in `engines`. So the
# kind of such a value says nothing about the site's reply.
NPM_VERSION_FIELDS = (
    "name",
    "version",
    "dependencies",
    "optionalDependencies",
    "peerDependencies",
    "peerDependenciesMeta",
    "dependenciesMeta",
    "bundleDependencies",
    "bundledDependencies",
    "acceptDependencies",
    "bin",
    "directories",
    "engines",
    "os",
    "cpu",
    "libc",
    "scripts",
    "gypfile",
    "_hasShrinkwrap",
    "license",
    "funding",
)
NPM_DIST_FIELDS = ("integrity", "shasum")
NPM_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")

# A date and time as RFC 3339 writes it, with a time zone. `datetime.fromisoformat` reads more than this. It takes
# "+00:60" for one hour, for example.
CLOCK = r"(?:[01][0-9]|2[0-3]):[0-5][0-9]"
DATE = re.compile(rf"[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T{CLOCK}:[0-5][0-9](?:\.[0-9]+)?(?:Z|[+-]{CLOCK})")

# A complete web address as RFC 3986 writes it. `link_target` also checks the numbers in it.
LINK_TEXT = r"[\w.~!$&'()*+,;=:-]|%[0-9a-f]{2}"
HOST_PART = r"\w(?:[\w-]{0,61}\w)?"
LINK = re.compile(
    rf"https?://(?:(?:{LINK_TEXT})*@)?(?:\[(?P<ipv6>[0-9a-f:.]+)\]|(?P<host>{HOST_PART}(?:\.{HOST_PART})*)\.?)"
    rf"(?::0*(?P<port>[0-9]{{1,5}}))?(?P<path>(?:[/?](?:{LINK_TEXT}|[/?@])*)?(?:\#(?:{LINK_TEXT}|[/?@])*)?)",
    re.IGNORECASE | re.ASCII,
)
# The path of one file on an official site: nothing in it that gives the same file a second path, such as "..".
FILE_PATH = re.compile(r"(?:/(?!\.\.?(?:/|\Z))[^\s/?#%]+)+")

# JSON can name one half of a character. No text can hold it, and some tools then refuse the whole reply.
HALF_CHARACTER = re.compile("[\ud800-\udfff]")

PROJECT_NAMES = {"go": r"[A-Za-z0-9._~/-]+", "pypi": PYTHON_NAME, "npm": NPM_NAME}


class Refused(Exception):
    """403: a rule says no. 404: nothing to serve. 502: the site's reply is of no use, so nothing is known."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass
class Ask:
    """One request. The rules add what they learn about it, for the log."""

    path: str = ""
    accept: str = ""
    host: str = ""
    type: str = ""
    package: str = ""
    version: str = ""


@dataclass
class Answer:
    """What to send: a text that the filter wrote, or a file that comes from an official site."""

    reason: str
    body: bytes = b""
    content_type: str = TEXT
    file: HTTPResponse | None = None


@dataclass
class File:
    """A package file that an official site lists. A served file has no refusal."""

    version: str
    date: str
    refusal: str


class Filter:
    """The rules. Nothing here writes to the client."""

    def __init__(self, before, project, sites=None):
        self.before = before
        self.limit = before.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.project = project
        self.sites = sites or SITES
        # What an official site said about a version: the date of each Go version, and the files on the page of each
        # Python and npm package. No files (None) means that the last reply was of no use.
        self.go_times = {}
        self.files = {}
        self.turns = {}

    def answer(self, ask):
        path = unquote(ask.path.partition("?")[0])
        for kind, rule in (("go", self.go), ("pypi", self.python), ("npm", self.npm)):
            if path.startswith(f"/{kind}/"):
                ask.type = kind
                return rule(ask, path.removeprefix(f"/{kind}/"))
        raise Refused(404, "Unknown address. Packages are under /go/, /pypi/simple/ and /npm/.")

    # --- Rules for every package type ---

    def refuse_project(self, kind, name):
        plain = plain_name(kind, name)
        for listed_kind, listed in self.project:
            below = kind == "go" and plain.startswith(f"{listed}/")
            if kind == listed_kind and (plain == listed or below):
                raise Refused(403, f"{name} belongs to the project that this task is about. No version is served.")

    def refusal(self, date_text):
        """Say why a version with this date is refused. Empty: it is served."""
        date = read_date(date_text)
        if date is None:
            return "The official site gives no readable date for this version."
        if date >= self.before:
            return f"This version is dated {date_text}, which is not before {self.limit}."
        return ""

    def turn(self, *key):
        """Let one request at a time read about a package or version. A slow reply must not replace a later one."""
        return self.turns.setdefault(key, RLock())

    def nothing_old(self, name):
        return Refused(404, f"No version of {name} is dated before {self.limit}.")

    # --- Go ---

    def go(self, ask, path):
        if path.startswith("sumdb/"):
            return self.go_checksums(ask, path.removeprefix("sumdb/"))
        request = GO_REQUEST.fullmatch(path)
        if not request:
            raise Refused(403, "This is not a request for a Go module.")
        module = self.go_module(ask, request["module"], request["version"])
        if request["version"]:
            info = self.go_version(ask, module)
            reason = f"dated {info['Time']}, before {self.limit}"
            if request["file"] == "info":
                return json_answer(info, reason)
            return self.pass_on("go", f"/{module}/@v/{go_escape(ask.version)}.{request['file']}", reason)

        listed, served = self.go_list(module)
        if listed and not served:
            raise self.nothing_old(ask.package)
        if path.endswith("/@v/list"):
            text = "".join(f"{version}\n" for version in served)
            return Answer(f"{len(served)} of {len(listed)} versions are before {self.limit}", text.encode())
        if served:
            ask.version = newest(served)
            return json_answer(self.go_info(module, ask.version), f"newest version before {self.limit}")
        return self.go_newest_commit(ask, module)

    def go_module(self, ask, module, version):
        ask.package, ask.version = go_unescape(module), go_unescape(version or "")
        if {".", ".."} & set(module.split("/")):
            raise Refused(403, "This is not a request for a Go module.")
        self.refuse_project("go", ask.package)
        if ask.package == "golang.org/toolchain":
            raise Refused(403, "This module holds Go compilers. The filter serves packages only.")
        return module

    def go_version(self, ask, module):
        if not GO_VERSION.fullmatch(ask.version):
            raise Refused(
                403,
                f"{ask.version} is not a complete version. Branches, commits and short versions are refused. "
                "Ask for a complete version such as v1.2.3.",
            )
        return self.go_info(module, ask.version)

    def go_info(self, module, version):
        """Return the version and its date, or refuse it."""
        known = (module, version)
        with self.turn("go", *known):
            if known not in self.go_times:
                page = self.read_json("go", f"/{module}/@v/{go_escape(version)}.info")
                same(page.get("Version"), version)
                self.go_times[known] = page.get("Time")
        time = self.go_times[known]
        if refusal := self.refusal(time):
            raise Refused(403, refusal)
        return {"Version": version, "Time": time}

    def go_list(self, module):
        """Return the versions that the site lists, and those that the filter serves."""
        lines = self.read("go", f"/{module}/@v/list").decode("utf-8", "replace").splitlines()
        listed = [line.split()[0] for line in lines if line.strip()]
        if not all(GO_VERSION.fullmatch(version) for version in listed):
            raise Refused(502, "The official site's list of versions cannot be read.")

        def is_served(version):
            try:
                self.go_info(module, version)
            except Refused as refusal:
                if refusal.status == 502:
                    # A shorter list would look complete and name the wrong newest version.
                    raise
                # A rule refuses this version, or the site lists it but does not have it.
                return False
            return True

        with ThreadPoolExecutor(GO_LIST_WORKERS) as pool:
            served = [version for version, old in zip(listed, pool.map(is_served, listed)) if old]
        return listed, served

    def go_newest_commit(self, ask, module):
        """A module without version tags. The site names only its newest commit of today."""
        page = self.read_json("go", f"/{module}/@latest")
        ask.version = str(page.get("Version"))
        if not GO_VERSION.fullmatch(ask.version):
            raise Refused(502, "The official site names no complete version.")
        try:
            # The date in this page does not count. A download follows the `.info` file, so this reply must too.
            info = self.go_info(module, ask.version)
        except Refused as refusal:
            if refusal.status != 403:
                raise
            raise Refused(
                403,
                f"{refusal.reason} {ask.package} has no version tags, and the official site names only its newest "
                "commit. Ask for a complete version such as v0.0.0-20230102150405-0123456789ab.",
            ) from refusal
        return json_answer(info, f"newest commit, dated {info['Time']}, before {self.limit}")

    def go_checksums(self, ask, path):
        database, _, path = path.partition("/")
        ask.package = database
        if database != "sum.golang.org":
            raise Refused(403, "The filter passes on the checksums of sum.golang.org only.")
        if path == "supported":
            return Answer("the filter offers this checksum database")
        reason = "checksum tree, without packages"
        if request := GO_LOOKUP.fullmatch(path):
            info = self.go_version(ask, self.go_module(ask, request["module"], request["version"]))
            reason = f"checksum of a version dated {info['Time']}, before {self.limit}"
        elif not GO_TILE.fullmatch(path):
            raise Refused(403, "This is not a checksum request that go makes for a download.")
        return self.pass_on("go-checksums", f"/{path}", reason)

    # --- Python ---

    def python(self, ask, path):
        request = PYTHON_REQUEST.fullmatch(path)
        if not request:
            raise Refused(404, "This is not a request for a Python package.")
        name = ask.package = plain_name("pypi", request["page"] or request["name"])
        ask.version = python_version((request["path"] or "").removesuffix(".metadata"))
        self.refuse_project("pypi", name)
        if request["path"]:
            # A metadata file belongs to the package file with the same name.
            return self.file(ask, "pypi-files", request["path"], ".metadata", self.python_page)

        forms, known = self.load(ask, self.python_page)
        served = [file for file in known.values() if not file.refusal]
        if not served:
            raise self.nothing_old(name)
        form = PYPI_JSON if PYPI_JSON in ask.accept else HTML
        return Answer(f"{len(served)} of {len(known)} files are before {self.limit}", forms[form], form)

    def python_page(self, ask):
        """Return the list of the files that the filter serves, in both forms, and a table of all files."""
        name = ask.package
        page = self.read_json("pypi", f"/simple/{name}/", PYPI_JSON)
        if not isinstance(page.get("files"), list):
            raise Refused(502, "The official site's reply has no list of files.")
        same(page.get("name"), name)
        served, known = [], {}
        for entry in page["files"]:
            entry = readable(entry, dict)
            fields = python_fields(entry)
            filename, date = fields["filename"], entry.get("upload-time")
            version = python_version(filename)
            path, refusal = self.add_file(known, "pypi-files", entry.get("url"), version, date, end=f"/{filename}")
            if not refusal:
                # A file can be withdrawn years later, and the reason can name a newer version. Only the mark stays.
                own = {"yanked": bool(entry.get("yanked")), "url": f"/pypi/files/{name}{quote(path)}"}
                served.append(fields | {"upload-time": date} | own)
        page = {"meta": {"api-version": "1.0"}, "name": name, "files": served}
        return {PYPI_JSON: json_text(page), HTML: python_html(served)}, known

    # --- npm ---

    def npm(self, ask, path):
        request = NPM_REQUEST.fullmatch(path)
        if not request or path.startswith("-/") or {".", ".."} & set(path.split("/")):
            raise Refused(404, "This is not a request for an npm package.")
        name = ask.package = request["name"]
        ask.version = request["wanted"] or npm_version(name, request["file"] or "")
        self.refuse_project("npm", name)
        if request["file"]:
            return self.file(ask, "npm", f"/{name}/-/{request['file']}", "", self.npm_page)

        (page, text), known = self.load(ask, self.npm_page)
        if request["wanted"]:
            ask.version = page["dist-tags"].get(request["wanted"], request["wanted"])
            if ask.version in page["versions"]:
                reason = f"dated {page['time'][ask.version]}, before {self.limit}"
                return json_answer(page["versions"][ask.version], reason)
            for file in known.values():
                if file.version == ask.version:
                    raise Refused(403, file.refusal)
            raise Refused(404, f"{name} has no version or tag {ask.version} before {self.limit}.")
        if not page["versions"]:
            raise self.nothing_old(name)
        reason = f"{len(page['versions'])} of {len(known)} versions are before {self.limit}"
        return Answer(reason, text, "application/json")

    def npm_page(self, ask):
        """Return the package document with only the versions that the filter serves, and a table of all files.

        The document comes as an object and as text.
        """
        name = ask.package
        page = self.read_json("npm", f"/{name.replace('/', '%2F')}")
        versions, times, tags = (page.get(field) for field in ("versions", "time", "dist-tags"))
        if not (isinstance(versions, dict) and isinstance(times, dict) and isinstance(tags, dict)):
            raise Refused(502, "The official site's reply has no versions or no dates.")
        same(page.get("name"), name)
        served, known = {}, {}
        for version, entry in versions.items():
            if not NPM_VERSION.fullmatch(version):
                raise Refused(502, "The official site's list of versions cannot be read.")
            entry = readable(entry, dict)
            same((entry.get("name"), entry.get("version")), (name, version))
            dist = readable(entry.get("dist"), dict)
            for field in NPM_DIST_FIELDS:
                readable(dist.get(field), str, NoneType)
            # The file name can differ from the version: 3.0.0-rc1 of cordova is cordova-3.0.0rc1.tgz.
            link, date = dist.get("tarball"), times.get(version)
            path, refusal = self.add_file(known, "npm", link, version, date, start=f"/{name}/-/")
            if not refusal:
                link = {"tarball": f"http://{ask.host}/npm{quote(path, safe='/@')}"}
                served[version] = only(NPM_VERSION_FIELDS, entry) | {"dist": only(NPM_DIST_FIELDS, dist) | link}
        tags = {tag: version for tag, version in tags.items() if readable(version, str) in served}
        # The site does not say where "latest" pointed on the task's date.
        if served and "latest" not in tags:
            tags["latest"] = newest(served)
        times = {version: times[version] for version in served}
        page = {"name": name, "dist-tags": tags, "versions": served, "time": times}
        return (page, json_text(page)), known

    # --- Files of Python and npm packages ---

    def load(self, ask, read_page):
        """Read the package's own page: `python_page` or `npm_page`. Keep its table of files for the downloads.

        If the reply is of no use, no table is left. What an earlier reply approved is then in doubt. `read_page` also
        writes the list in every form that a tool can ask for. If one of them fails, the page approves nothing.
        """
        with self.turn(ask.type, ask.package):
            files = None
            try:
                written, files = read_page(ask)
            finally:
                self.files[ask.type, ask.package] = files
        return written, files

    def add_file(self, known, site, url, version, date, start="/", end=""):
        """Add a file that a page lists. Return the path of its download link, and why it is refused.

        An empty refusal means that the file is served. `start` and `end` say what the path of this record looks like.
        """
        host, link_path = link_target(readable(url, str))
        base = self.sites[site]
        path = unquote(link_path)
        if host != urlsplit(base).hostname:
            refusal = "The official site links to another host for this file."
        elif url == base + link_path and FILE_PATH.fullmatch(path) and path.startswith(start) and path.endswith(end):
            refusal = self.refusal(date)
        else:
            raise Refused(502, "The official site's reply has a download link that does not fit its record.")
        if path in known:
            # The path is all that a download request says, so it must stand for one version with one date.
            raise Refused(502, "The official site's reply lists one file twice.")
        known[path] = File(version, date, refusal)
        return path, refusal

    def file(self, ask, site, path, suffix, read_page):
        """Serve a file that the package's own page lists. The page gives its version and date."""
        with self.turn(ask.type, ask.package):
            known = self.files.get((ask.type, ask.package))
            if known is None:
                _, known = self.load(ask, read_page)
        found = known.get(path) or (known.get(path.removesuffix(suffix)) if suffix else None)
        if not found:
            raise Refused(404, f"The official site lists no such file for {ask.package}.")
        ask.version = found.version
        if found.refusal:
            raise Refused(403, found.refusal)
        return self.pass_on(site, path, f"dated {found.date}, before {self.limit}")

    # --- Official sites ---

    def fetch(self, site, path, accept="*/*", encoding="identity"):
        """Open one address on an official site. `http.client` does not follow redirects."""
        base = urlsplit(self.sites[site])
        connect = HTTPSConnection if base.scheme == "https" else HTTPConnection
        connection = connect(base.netloc, timeout=SITE_TIMEOUT)
        headers = {"Accept": accept, "Accept-Encoding": encoding, "Connection": "close", "User-Agent": "package-filter"}
        try:
            connection.request("GET", quote(path, safe="/!+@~%"), headers=headers)
            response = connection.getresponse()
        except (OSError, HTTPException) as error:
            connection.close()
            raise Refused(502, f"{base.netloc} does not answer: {error or type(error).__name__}") from error
        if response.status == 200:
            return response
        response.close()
        if response.status in (404, 410):
            raise Refused(404, f"{base.netloc} does not have this.")
        if 300 <= response.status < 400:
            raise Refused(502, f"{base.netloc} sends this file from another address. The filter never goes there.")
        raise Refused(502, f"{base.netloc} answers with status {response.status}.")

    def pass_on(self, site, path, reason):
        """Answer with a file. Its length must be known, because Harbor hides the end of a connection."""
        file = self.fetch(site, path)
        content_type = file.headers.get("Content-Type", "application/octet-stream")
        if file.headers.get("Content-Length"):
            return Answer(reason, file=file, content_type=content_type)
        return Answer(reason, read_all(file), content_type)

    def read(self, site, path, accept="*/*"):
        return read_all(self.fetch(site, path, accept, encoding="gzip"))

    def read_json(self, site, path, accept="application/json"):
        try:
            page = json.loads(self.read(site, path, accept), object_pairs_hook=unique)
        except ValueError as error:
            raise Refused(502, "The official site's reply cannot be read.") from error
        return readable(page, dict)


class Server(ThreadingHTTPServer):
    request_queue_size = 128

    def __init__(self, address, rules, log):
        self.rules = rules
        self.log = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        super().__init__(address, Handler)

    def server_close(self):
        super().server_close()
        os.close(self.log)

    def write_log(self, line):
        """One write per line keeps the lines of parallel requests apart. It raises OSError."""
        data = f"{json.dumps(line)}\n".encode()
        if os.write(self.log, data) != len(data):
            raise OSError("the log is full")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120

    def do_GET(self):
        ask = Ask(self.path, self.headers.get("Accept", ""), self.headers.get("Host", ""))
        try:
            answer = self.server.rules.answer(ask)
        except Refused as refusal:
            self.refuse(ask, refusal)
        except Exception as error:  # An unexpected reply must not open the filter or skip the log.
            self.refuse(ask, Refused(502, f"The filter cannot handle this reply: {error!r}"))
        else:
            self.serve(ask, answer)

    do_HEAD = do_GET

    def send_error(self, code, message=None, explain=None):
        """`http.server` calls this for other methods and for requests that it cannot read."""
        self.close_connection = True
        if code == 501:
            self.refuse(Ask(), Refused(405, "Only GET and HEAD are allowed."), has_body=True)
        else:
            self.refuse(Ask(), Refused(code, message or "This request cannot be read."))

    def serve(self, ask, answer):
        try:
            self.record(ask, "served", answer.reason)
        except OSError as error:
            if answer.file:
                answer.file.close()
            self.reply(500, TEXT, f"The log cannot be written, so nothing is served: {error}\n".encode())
            return
        if answer.file:
            self.send_file(answer)
        else:
            self.reply(200, answer.content_type, answer.body)

    def refuse(self, ask, refusal, has_body=False):
        try:
            self.record(ask, "refused", refusal.reason)
        except OSError as error:
            print(f"The log cannot be written: {error}", file=sys.stderr, flush=True)
        if has_body:
            self.skip_body()
        if ask.type == "npm":
            self.reply(refusal.status, "application/json", json.dumps({"error": refusal.reason}).encode())
        else:
            self.reply(refusal.status, TEXT, f"{refusal.reason}\n".encode())

    def record(self, ask, decision, reason):
        self.server.write_log(
            {
                "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "type": ask.type,
                "package": ask.package,
                "version": ask.version,
                "decision": decision,
                "reason": reason,
                "request": self.requestline,
            }
        )

    def reply(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_file(self, answer):
        """Send a file while it arrives. A file that stops early must look incomplete to the tool."""
        length = answer.file.headers["Content-Length"]
        with answer.file:
            self.send_response(200)
            self.send_header("Content-Type", answer.content_type)
            self.send_header("Content-Length", length)
            self.end_headers()
            if self.command == "HEAD":
                return
            sent = 0
            try:
                while chunk := answer.file.read(CHUNK):
                    self.wfile.write(chunk)
                    sent += len(chunk)
            except (OSError, HTTPException):
                self.close_connection = True
            if sent != int(length):
                self.close_connection = True

    def skip_body(self):
        """Read what the client still sends. Otherwise it sees a broken connection and tries again."""
        length = self.headers.get("Content-Length", "")
        left = min(int(length), BODY_LIMIT) if length.isdecimal() else 0
        while left > 0 and (chunk := self.rfile.read(min(left, CHUNK))):
            left -= len(chunk)

    def log_message(self, *_):
        """The filter writes its own log."""


def read_all(response):
    with response:
        try:
            data = response.read()
            return gzip.decompress(data) if response.headers.get("Content-Encoding") == "gzip" else data
        except (OSError, EOFError, zlib.error, HTTPException) as error:
            raise Refused(502, "The official site's reply is damaged or not complete.") from error


def read_date(text):
    """Return a date in UTC, or None if it is not clear. Year 1 is how Go writes a missing date."""
    if not isinstance(text, str) or not DATE.fullmatch(text):
        return None
    try:
        date = datetime.fromisoformat(text).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return date if date.year > 1 else None


def link_target(url):
    """Return the host and the path of a download link.

    A link that is no complete web address is a broken reply, and not a link to another host.
    """
    broken = Refused(502, "The official site's reply has a broken download link.")
    link = LINK.fullmatch(url)
    if not link or len(link["host"] or "") > 253 or int(link["port"] or 1) not in range(1, 65536):
        raise broken
    host = (link["ipv6"] or link["host"]).lower()
    try:
        if link["ipv6"]:
            ipaddress.IPv6Address(host)
        elif host.rpartition(".")[2].isdecimal():
            # No top-level domain is a number, so this can only be an IPv4 address.
            ipaddress.IPv4Address(host)
    except ValueError:
        raise broken from None
    return host, link["path"]


def newest(versions):
    """Return the highest release, or the highest prerelease if there is no release."""

    def order(version):
        core, _, prerelease = version.removeprefix("v").partition("+")[0].partition("-")
        parts = [(0, int(part), "") if part.isdecimal() else (1, 0, part) for part in prerelease.split(".")]
        return not prerelease, [int(number) for number in core.split(".")], parts

    return max(versions, key=order)


def plain_name(kind, name):
    """Return the form in which two names of the same package are equal."""
    if kind == "pypi":
        return re.sub(r"[-_.]+", "-", name).lower()
    if kind == "go":
        # The path "/.v" stands for every major version. No real module has it.
        return GOPKG_MAJOR.sub(r"\1/.v", name.lower())
    return name.lower()


def readable(value, *kinds):
    """Refuse a reply with a part of the wrong kind. Without that part, a shorter list would look complete."""
    # Not `isinstance`: it takes true for a number.
    if type(value) not in kinds or (type(value) is str and HALF_CHARACTER.search(value)):
        raise Refused(502, "The official site's reply cannot be read.")
    return value


def python_fields(entry):
    """Copy the known fields of a PyPI file. A wrong kind of value refuses the reply, even if only one form shows it."""
    for field, kinds in PYTHON_FILE_FIELDS.items():
        value = readable(entry.get(field), *kinds)
        if type(value) is dict:
            for text in (*value, *value.values()):  # the names and values of hashes
                readable(text, str)
    return only(PYTHON_FILE_FIELDS, entry)


def same(found, wanted):
    """Refuse a reply about something else. Its date would count for the wrong package or version."""
    if found != wanted:
        raise Refused(502, "The official site answered for another package or version.")


def unique(pairs):
    """Read a JSON object. A name that appears twice could give one version two dates."""
    entry = dict(pairs)
    if len(entry) != len(pairs):
        raise ValueError("a name appears twice")
    return entry


def only(fields, entry):
    """Copy the known fields of an entry. An official site can add others at any time."""
    return {field: entry[field] for field in fields if field in entry}


def go_escape(text):
    return re.sub("[A-Z]", lambda letter: f"!{letter[0].lower()}", text)


def go_unescape(text):
    return re.sub("!([a-z])", lambda letter: letter[1].upper(), text)


def npm_version(name, file):
    """Read the version from a file name. Only the log uses it."""
    return file.removeprefix(f"{name.rpartition('/')[2]}-").removesuffix(".tgz")


def python_version(path):
    """Read the version from a file name. Only the log uses it."""
    filename = path.rpartition("/")[2]
    if filename.endswith((".whl", ".egg")):
        return "".join(filename.split("-")[1:2])
    return re.sub(r"\.(tar\.[a-z0-9]+|tgz|zip)$", "", filename).rpartition("-")[2]


def python_html(files):
    """Write the page for versions of pip that cannot read JSON."""
    links = []
    for file in files:
        url = file["url"]
        for name, value in list(file["hashes"].items())[:1]:
            url += f"#{name}={value}"
        attributes = f'href="{html.escape(url)}"'
        if file.get("requires-python"):
            attributes += f' data-requires-python="{html.escape(file["requires-python"])}"'
        if file.get("yanked"):
            attributes += ' data-yanked=""'
        links.append(f"<a {attributes}>{html.escape(file['filename'])}</a><br>\n")
    return f"<!DOCTYPE html>\n<html><body>\n{''.join(links)}</body></html>\n".encode()


def json_answer(page, reason):
    return Answer(reason, json_text(page), "application/json")


def json_text(page):
    """Write a JSON reply. Python would also write NaN and Infinity, but they are no JSON, and no tool reads them."""
    return json.dumps(page, allow_nan=False).encode()


def task_date(text):
    """Read --before. A day without a time starts at midnight UTC."""
    is_day = re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text)
    date = read_date(f"{text}T00:00:00Z" if is_day else text)
    if not date:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a date such as 2024-05-01, or a time with its time zone such as 2024-05-01T13:20:00Z"
        )
    return date


def project_packages(text):
    """Read --project: type:name entries between spaces, or "none"."""
    entries = text.split()
    if entries == ["none"]:
        return set()
    if not entries or "none" in entries:
        raise argparse.ArgumentTypeError('name every package of the project, or write only "none" if it has none')
    packages = set()
    for entry in entries:
        kind, _, name = entry.partition(":")
        if kind not in PROJECT_NAMES or not re.fullmatch(PROJECT_NAMES[kind], name):
            raise argparse.ArgumentTypeError(f"{entry!r} is not type:name with the type go, pypi or npm")
        if kind == "go":
            # Each major version has its own path. The project is all of them.
            name = re.sub(r"/v[0-9]+$", "", name.strip("/"))
        packages.add((kind, plain_name(kind, name)))
    return packages


def main():
    parser = argparse.ArgumentParser(description="Serve packages that are older than a date.")
    parser.add_argument("--before", type=task_date, required=True, help="the task's date, such as 2024-05-01")
    parser.add_argument(
        "--project",
        type=project_packages,
        required=True,
        help='packages of the project under test, such as "go:go.flipt.io/flipt npm:better-auth", or "none"',
    )
    parser.add_argument("--log", required=True, help="file that gets one JSON line per request")
    parser.add_argument("--port", type=int, default=8080)
    options = parser.parse_args()
    server = Server(("", options.port), Filter(options.before, options.project), options.log)
    print(f"Serving packages from before {server.rules.limit} on port {server.server_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
