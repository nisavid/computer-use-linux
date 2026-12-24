#!/usr/bin/env python3
"""Regression tests for the fork release publisher and its workflows.

The publisher runs against an in-process stub of the GitHub REST endpoints it
uses and local bare Git remotes. It stages, publishes, and promotes a real
(non-synthetic) unit that the builder constructs from a stub runtime and a
fixture allocation receipt. Nothing here reaches GitHub, allocates a version,
or writes a real release, tag, asset, or ref.
"""

import ast
import base64
import contextlib
import copy
import email.message
import hashlib
import http.server
import importlib.util
import io
import itertools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import warnings
from pathlib import Path

# Git's repository-location variables, as a hook or wrapper may export them, would point the fixture's Git commands
# (`git -C <scratch repository>` included) at the caller's repository: they are dropped before any fixture is built.
GIT_LOCATION = subprocess.run(
    ["git", "rev-parse", "--local-env-vars"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True,
    env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")}).stdout.decode().split()
for variable in GIT_LOCATION:
    os.environ.pop(variable, None)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import fork_release_test as builder_tests  # noqa: E402

REAL = builder_tests.REAL
TAG = f"v{REAL}"
OWNER_REPO = "nisavid/computer-use-linux"
TOKEN = "fixture-token"
MISSING = object()  # a record field left out, as opposed to null
WORKFLOWS = ROOT / ".github/workflows"


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256(data):
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# A stub of the GitHub REST endpoints the publisher uses


def dispositions():
    """SIGTERM's and SIGINT's handlers, and which of the two are blocked: `main` leaves each as the caller set it,
    an inherited `SIG_IGN` included."""
    return (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT),
            {signal.SIGTERM, signal.SIGINT} & signal.pthread_sigmask(signal.SIG_BLOCK, []))


class Drop(Exception):
    """Close the connection without a response."""


class Stub:
    def __init__(self):
        self.lock = threading.RLock()
        self.releases, self.assets, self.tags, self.annotated = {}, {}, {}, {}
        self.commits = set()
        self.next_id = 100
        self.latest_id = None
        self.latest_override = None
        self.reason = None  # a reason phrase for every response, in place of the standard one
        self.loop = None  # a Location that the releases listing, and the location itself, redirect to
        self.asset_redirect = None  # a Location that every asset download redirects to, in place of the blob
        # operation -> "drop-before" | "drop-after" | "starter" | "garbage" | int status | (status, body) | "corrupt"
        self.faults = {}
        self.before = {}  # operation -> callable(stub), run once before the operation applies
        self.calls = []
        self.requests = []
        self.violations = []
        self.authorizations = []  # the Authorization header of each request, or None
        self.last_update = None
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def new_id(self):
        self.next_id += 1
        return self.next_id

    def add_release(self, *, draft=True, target=None, tag=TAG, prerelease=False):
        with self.lock:
            release_id = self.new_id()
            self.releases[release_id] = {"id": release_id, "tag_name": tag, "target_commitish": target,
                                         "name": tag, "draft": draft, "prerelease": prerelease, "assets": []}
            return release_id

    def add_asset(self, release_id, name, data, state="uploaded", digest=True):
        with self.lock:
            asset_id = self.new_id()
            self.assets[asset_id] = {"id": asset_id, "name": name, "data": data, "state": state,
                                     "size": len(data), "digest": f"sha256:{sha256(data)}" if digest else None,
                                     "release": release_id}
            self.releases[release_id]["assets"].append(asset_id)
            return asset_id

    def asset_json(self, asset_id):
        asset = self.assets[asset_id]
        return {key: asset[key] for key in ("id", "name", "state", "size", "digest")} | {
            "content_type": "application/octet-stream", "download_count": 0}

    def release_json(self, release_id):
        release = self.releases[release_id]
        return {key: release[key] for key in ("id", "tag_name", "target_commitish", "name", "draft", "prerelease")} | {
            "assets": [self.asset_json(asset) for asset in release["assets"]]}

    def count(self, operation):
        return sum(1 for call in self.calls if call == operation)

    def apply(self, operation, effect):
        """Apply one write under the configured fault; return its result or raise Drop."""
        self.calls.append(operation)
        hook = self.before.pop(operation, None)
        if hook:
            hook(self)
        fault = self.faults.pop(operation, None)
        if fault == "drop-before":
            raise Drop()
        if isinstance(fault, int):
            return fault, {"message": "injected failure"}
        if isinstance(fault, tuple):
            return fault
        result = effect(fault)
        if fault == "garbage":
            # The write applies, but its response body is not JSON.
            return result[0], b"<html>not json</html>", "bytes"
        if fault in ("drop-after", "starter"):
            raise Drop() if fault == "drop-after" else _Status(502)
        return result

    def handler(self):
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, status, body=b"", content_type="application/json", headers=None):
                if not isinstance(body, bytes):
                    body = json.dumps(body).encode()
                self.send_response(status, stub.reason)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def authorized(self, public):
                header = self.headers.get("Authorization")
                stub.authorizations.append(header)
                if public:
                    if header is not None:
                        stub.violations.append(f"authorization sent to public {self.path}")
                    return True
                if header != f"Bearer {TOKEN}":
                    self.reply(401, {"message": "Bad credentials"})
                    return False
                return True

            def body(self):
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def handle_any(self, method):
                parts = urllib.parse.urlsplit(self.path)
                path, query = urllib.parse.unquote(parts.path), urllib.parse.parse_qs(parts.query)
                payload = self.body() if method in ("POST", "PATCH") else b""
                stub.requests.append(f"{method} {path}")
                public = path.startswith(("/blob/", f"/{OWNER_REPO}/releases/download/"))
                if not self.authorized(public):
                    return
                try:
                    with stub.lock:
                        status, result, kind = self.route(method, path, query, payload)
                except Drop:
                    self.close_connection = True
                    return
                except _Status as status:
                    self.reply(status.code, {"message": "injected failure"})
                    return
                if kind == "redirect":
                    self.reply(302, b"", headers={"Location": result})
                elif kind == "bytes":
                    self.reply(status, result, "application/octet-stream")
                else:
                    self.reply(status, result)

            def route(self, method, path, query, payload):
                repo = f"/repos/{OWNER_REPO}"
                page = int(query.get("page", ["1"])[0])
                if stub.loop and method == "GET" and (path == f"{repo}/releases" or path.startswith(f"{repo}/loop/")):
                    return 302, stub.loop, "redirect"
                match = re.fullmatch(rf"{repo}/releases", path)
                if match and method == "GET":
                    if stub.faults.get("list-releases") == "garbage":
                        return 200, b"<html>not json</html>", "bytes"
                    if isinstance(stub.faults.get("list-releases"), tuple):
                        return (*stub.faults["list-releases"], "json")
                    items = [stub.release_json(i) for i in sorted(stub.releases, reverse=True)]
                    return 200, items[(page - 1) * 100:page * 100], "json"
                if match and method == "POST":
                    request = json.loads(payload)

                    def create(fault):
                        release_id = stub.add_release(draft=request["draft"], target=request["target_commitish"],
                                                      tag=request["tag_name"], prerelease=request["prerelease"])
                        return 201, stub.release_json(release_id), "json"
                    result = stub.apply("create", create)
                    return result if len(result) == 3 else (*result, "json")
                if path == f"{repo}/releases/latest":
                    if isinstance(stub.faults.get("latest"), tuple):
                        return (*stub.faults["latest"], "json")
                    latest = stub.latest_override or stub.latest_id
                    if latest is None:
                        return 404, {"message": "Not Found"}, "json"
                    return 200, stub.release_json(latest), "json"
                match = re.fullmatch(rf"{repo}/releases/(\d+)", path)
                if match:
                    release_id = int(match.group(1))
                    if release_id not in stub.releases:
                        return 404, {"message": "Not Found"}, "json"
                    if method == "GET":
                        if isinstance(stub.faults.get("get-release"), tuple):
                            return (*stub.faults["get-release"], "json")
                        if stub.faults.pop("get-release", None):
                            return 503, {"message": "injected read failure"}, "json"
                        return 200, stub.release_json(release_id), "json"
                    request = json.loads(payload)

                    def update(fault):
                        if release_id not in stub.releases:  # deleted just before the write applies
                            return 404, {"message": "Not Found"}, "json"
                        release = stub.releases[release_id]
                        stub.last_update = request
                        if request.get("draft") is True:
                            release["draft"] = True  # a published release goes back to draft; its tag stays
                        elif request.get("draft") is False and release["draft"]:
                            release["draft"] = False
                            if release["tag_name"] not in stub.tags:
                                stub.tags[release["tag_name"]] = {"sha": release["target_commitish"],
                                                                  "type": "commit"}
                            if request.get("make_latest", "true") == "true":
                                stub.latest_id = release_id
                        return 200, stub.release_json(release_id), "json"
                    result = stub.apply("unpublish" if request.get("draft") is True else "publish", update)
                    return result if len(result) == 3 else (*result, "json")
                match = re.fullmatch(rf"{repo}/releases/(\d+)/assets", path)
                if match:
                    if int(match.group(1)) not in stub.releases:
                        return 404, {"message": "Not Found"}, "json"
                    assets = stub.releases[int(match.group(1))]["assets"]
                    items = [stub.asset_json(a) for a in assets]
                    return 200, items[(page - 1) * 100:page * 100], "json"
                match = re.fullmatch(rf"/uploads{repo}/releases/(\d+)/assets", path)
                if match and method == "POST":
                    release_id, name = int(match.group(1)), query["name"][0]

                    def upload(fault):
                        if release_id not in stub.releases:  # deleted just before the upload applies
                            return 404, {"message": "Not Found"}, "json"
                        if any(stub.assets[a]["name"] == name for a in stub.releases[release_id]["assets"]):
                            return 422, {"message": "already_exists"}, "json"
                        if fault == "starter":
                            stub.add_asset(release_id, name, b"", state="starter")
                            return None
                        asset_id = stub.add_asset(release_id, name, payload)
                        return 201, stub.asset_json(asset_id), "json"
                    result = stub.apply(f"upload:{name}", upload)
                    return result if len(result) == 3 else (*result, "json")
                match = re.fullmatch(rf"{repo}/releases/assets/(\d+)", path)
                if match:
                    asset_id = int(match.group(1))
                    if self.headers.get("Accept") == "application/octet-stream":
                        # Real downloads redirect to another host; the publisher must drop authorization there.
                        return 302, stub.asset_redirect or f"http://localhost:{stub.port}/blob/{asset_id}", "redirect"
                    return 200, stub.asset_json(asset_id), "json"
                match = re.fullmatch(r"/blob/(\d+)", path)
                if match:
                    return 200, stub.assets[int(match.group(1))]["data"], "bytes"
                match = re.fullmatch(rf"/{OWNER_REPO}/releases/download/([^/]+)/([^/]+)", path)
                if match:
                    tag, name = match.groups()
                    fault = stub.faults.get(f"public:{name}")
                    for release in stub.releases.values():
                        if release["tag_name"] == tag and not release["draft"]:
                            for asset_id in release["assets"]:
                                if stub.assets[asset_id]["name"] == name:
                                    if isinstance(fault, int):
                                        return fault, {"message": "injected"}, "json"
                                    data = stub.assets[asset_id]["data"]
                                    return 200, data + (b"x" if fault == "corrupt" else b""), "bytes"
                    return 404, {"message": "Not Found"}, "json"
                match = re.fullmatch(rf"{repo}/git/ref/tags/(.+)", path)
                if match:
                    tag = stub.tags.get(match.group(1))
                    if tag is None:
                        return 404, {"message": "Not Found"}, "json"
                    return 200, {"ref": f"refs/tags/{match.group(1)}", "object": tag}, "json"
                match = re.fullmatch(rf"{repo}/git/tags/([0-9a-f]{{40}})", path)
                if match:
                    return 200, {"object": stub.annotated[match.group(1)]}, "json"
                match = re.fullmatch(rf"{repo}/git/commits/([0-9a-f]{{40}})", path)
                if match:
                    if match.group(1) in stub.commits:
                        return 200, {"sha": match.group(1)}, "json"
                    return 404, {"message": "Not Found"}, "json"
                return 404, {"message": f"no stub route for {method} {path}"}, "json"

            def do_GET(self):
                self.handle_any("GET")

            def do_POST(self):
                self.handle_any("POST")

            def do_PATCH(self):
                self.handle_any("PATCH")

        return Handler


class _Status(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


# --------------------------------------------------------------------------
# One real unit, constructed once


class Fixture:
    _instance = None

    @classmethod
    def get(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cul-fork-publish-test-")
        directory = Path(self.temporary.name)
        self.repo, candidates = builder_tests.make_source_repo(directory, [REAL])
        self.candidate = candidates[REAL]
        builder = builder_tests.load_builder(self.repo / ".agents/fork-release")
        builder_tests.stub_builder(builder, reported=lambda command: REAL)
        baseline = builder_tests.baseline_record(directory, self.repo, self.candidate)
        receipt = builder_tests.allocation_receipt(directory / "allocation.json", self.candidate, baseline)
        state = builder_tests.publication_state_record(directory / "state.json")
        self.unit = directory / "unit"
        status = builder_tests.construct(builder, self.repo, self.candidate, REAL, baseline, self.unit,
                                         "--allocation-receipt", str(receipt), "--publication-state", str(state))
        assert status == 0, "real fixture construction failed"
        self.manifest_bytes = (self.unit / "release-manifest.json").read_bytes()
        self.digest = sha256(self.manifest_bytes)
        self.manifest = json.loads(self.manifest_bytes)
        catalog_route = {"rule": "fixture", "identity": f"computer-use-linux@{REAL}", "result": "free"}
        catalog_receipt = builder_tests.allocation_receipt(
            directory / "catalog-allocation.json", self.candidate, baseline, routes={"catalog": catalog_route})
        self.catalog_unit = directory / "catalog-unit"
        status = builder_tests.construct(builder, self.repo, self.candidate, REAL, baseline, self.catalog_unit,
                                         "--allocation-receipt", str(catalog_receipt), "--publication-state", str(state))
        assert status == 0, "catalog-only fixture construction failed"
        self.catalog_manifest_bytes = (self.catalog_unit / "release-manifest.json").read_bytes()
        self.catalog_digest = sha256(self.catalog_manifest_bytes)
        self.catalog_manifest = json.loads(self.catalog_manifest_bytes)
        self.publisher_path = self.repo / ".agents/fork-release/publish.py"

    def assets(self):
        return {asset["name"]: (self.unit / asset["name"]).read_bytes() for asset in self.manifest["assets"]}

    def catalog_assets(self):
        return {asset["name"]: (self.catalog_unit / asset["name"]).read_bytes()
                for asset in self.catalog_manifest["assets"]}


def tearDownModule():
    if Fixture._instance is not None:
        Fixture._instance.temporary.cleanup()


# --------------------------------------------------------------------------
# Test base


PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")


def case_environment(environ):
    """The environment a case runs in: no inherited GitHub variables, and no proxy between the client and the stub."""
    clean = {key: value for key, value in environ.items()
             if not key.startswith("GITHUB_") and key.lower() not in PROXY_VARIABLES}
    return {**clean, "GITHUB_TOKEN": TOKEN}


class PublisherCase(unittest.TestCase):
    def setUp(self):
        # A caller may block SIGINT and SIGTERM, and the in-process signal tests send them to this process: each case
        # runs with both unblocked, and the caller's mask is restored after it.
        mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT, signal.SIGTERM})
        self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, mask)
        self.fixture = Fixture.get()
        self.publisher = load_module(self.fixture.publisher_path, f"publisher_{id(self)}")
        self.publisher.READBACK_DELAY = 0
        self.stub = Stub()
        self.addCleanup(self.stub.close)
        self.stub.commits.add(self.fixture.candidate)
        scratch = tempfile.TemporaryDirectory(prefix="cul-fork-publish-case-")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        self.env = unittest.mock.patch.dict(os.environ, case_environment(os.environ), clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.receipt_count = 0

    def tearDown(self):
        self.assertEqual(self.stub.violations, [])

    def receipt(self, kind, status="pass", digest=None, route=None, directory=None, observations=None, **identities):
        self.receipt_count += 1
        if observations is None:
            observations = {"fixture": True}
            if kind == "native":  # a native receipt names the runtime it qualified
                observations["runtime_sha256"] = self.fixture.manifest["runtime"]["sha256"]
        record = {"schema": "computer-use-linux/release-receipt/v1", "kind": kind, "status": status,
                  "manifest_sha256": self.fixture.digest if digest is None else digest,
                  "procedure_revision": "fixture", "invocation": {"fixture": self.receipt_count},
                  "observed_at": "2026-12-10T00:00:00Z",
                  "evidence": [], "prerequisite_receipts": [], "identities": dict(identities),
                  "observations": observations, "limitations": ["fixture"], "next_action": "none"}
        if route:
            record["identities"]["route"] = route
        path = (directory or self.tmp) / f"{kind}-{route or 'unit'}-{self.receipt_count}.json"
        path.write_text(json.dumps(record))
        return path

    def actions(self):
        """Run as the dispatched workflow would."""
        return unittest.mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true",
                                                     "GITHUB_WORKFLOW_REF": self.publisher.WORKFLOW_REF})

    def annotate(self, sha, target=None, kind="commit"):
        """Point the version's tag at an annotated tag object `sha` that peels to `target` (the candidate), an object
        of type `kind`."""
        self.stub.tags[TAG] = {"sha": sha, "type": "tag"}
        self.stub.annotated[sha] = {"sha": target or self.fixture.candidate, "type": kind}

    def run_cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = self.publisher.main([str(arg) for arg in args])
        return status, stdout.getvalue(), stderr.getvalue()

    def common(self, unit=None):
        return ["--api-url", self.stub.base, "--uploads-url", f"{self.stub.base}/uploads",
                "--download-base", self.stub.base, "--unit", unit or self.fixture.unit,
                "--manifest-sha256", self.fixture.digest]

    def operation(self, name, *extra, receipts=(), expect=0, unit=None, output=None):
        out = self.tmp / f"{name}-receipt-{len(list(self.tmp.iterdir()))}.json"
        args = [name, *self.common(unit), *extra, "--receipt-out", out]
        for path in receipts:
            args += ["--receipt", path]
        status, stdout, stderr = self.run_cli(*args)
        self.assertEqual(status, expect, stderr + stdout)
        receipt = json.loads(out.read_text())
        self.assertEqual(receipt["schema"], "computer-use-linux/release-receipt/v1")
        self.assertEqual(set(receipt), set(self.publisher.RECEIPT_KEYS))
        self.assertEqual(list(self.publisher.public_findings(receipt)), [], "an emitted receipt is not public-safe")
        if output is not None:
            output.update(stdout=stdout, stderr=stderr, text=out.read_text())
        return receipt, stderr

    def stage(self, expect=0, **kwargs):
        return self.operation("stage", receipts=[self.receipt("construction")], expect=expect, **kwargs)

    def reset(self):
        """Empty the stub GitHub, as a fresh repository with no releases."""
        stub = self.stub
        with stub.lock:
            for store in (stub.releases, stub.assets, stub.tags, stub.annotated, stub.faults, stub.before):
                store.clear()
            stub.calls.clear()
            stub.latest_id = stub.latest_override = stub.reason = stub.loop = None

    def publish_receipts(self, draft):
        return [draft, self.receipt("native"), self.receipt("route", route="account_zip"),
                self.receipt("route", route="catalog")]

    def save(self, receipt, name):
        path = self.tmp / name
        path.write_text(json.dumps(receipt))
        return path

    def staged_release(self):
        (release_id,) = [r for r in self.stub.releases if self.stub.releases[r]["tag_name"] == TAG]
        return release_id

    def asset_names(self, release_id):
        return sorted(self.stub.assets[a]["name"] for a in self.stub.releases[release_id]["assets"])

    def effects(self, receipt):
        return [(e["action"], e.get("outcome")) for e in receipt["observations"]["effects"]]

    EXTRA = {"id": 999999, "name": "unapproved.bin", "state": "uploaded", "size": 1, "digest": None}

    def embeds(self, edit, methods=("release", "releases_for_tag"), when=lambda: True):
        """Patch reads that embed the release's assets: while `when()`, each record naming the tag shows
        `edit(assets)` as its asset list (None removes the list)."""
        stack = contextlib.ExitStack()
        for method in methods:
            original = getattr(self.publisher.GitHub, method)

            def patched(instance, key, original=original):
                value = original(instance, key)

                def one(record):
                    if not (isinstance(record, dict) and record.get("tag_name") == TAG and when()):
                        return record
                    assets = edit(record.get("assets"))
                    return {k: v for k, v in record.items() if k != "assets"} | (
                        {} if assets is None else {"assets": assets})
                return [one(record) for record in value] if isinstance(value, list) else one(value)
            stack.enter_context(unittest.mock.patch.object(self.publisher.GitHub, method, patched))
        return stack

    release_id = None  # the receipted release, in the cases that stage one

    def record_shows(self, record, after=None, skip=None, **fields):
        """Make one record of the release, its own endpoint or the releases listing, show `fields` (once the stub has
        seen the operation `after`, when given, and after the first `skip` reads of that record): an edit that the
        other record has not caught up with."""
        method = "release" if record == "endpoint" else "releases_for_tag"
        original, reads = getattr(self.publisher.GitHub, method), []

        def edited(release):
            if release is None or release.get("id") != self.release_id or (after and after not in self.stub.calls):
                return release
            return release | fields

        def read(instance, key):
            reads.append(key)
            value = original(instance, key)
            if len(reads) <= (skip or 0):
                return value
            return [edited(release) for release in value] if isinstance(value, list) else edited(value)
        return unittest.mock.patch.object(self.publisher.GitHub, method, read)

    # One edit per fact that both release records carry; `check_release` names each.
    RECORD_EDITS = (("a prerelease", dict(prerelease=True), "is a prerelease"),
                    ("another target", dict(target_commitish="0" * 39 + "1"), "targets another commit"),
                    ("another tag name", dict(tag_name="v0.0.0"), "names another tag"))


# --------------------------------------------------------------------------
# stage


class StageTest(PublisherCase):
    def test_a_staged_draft_needs_every_read_of_its_assets_to_agree(self):
        # The asset agreement rule in stage's final pass: a record of the draft whose asset list lacks an asset the
        # run's own asset listing shows decides nothing alone. After an upload the run ends unknown; a rerun that
        # uploads nothing refuses. Reads before this run's uploads finish are not judged against the final state.
        def stale(assets):
            return assets[:-1] if assets else assets
        with self.embeds(stale, ("release",)):
            receipt, stderr = self.stage(expect=4)
        self.assertEqual((receipt["status"], receipt["next_action"]), ("unknown", self.publisher.ASSETS_DISAGREE))
        self.assertIn("at its own endpoint shows another asset list than the run's other reads, or none", stderr)
        self.stage()  # the reads agree again: a rerun passes, uploading nothing
        with self.embeds(stale, ("releases_for_tag",)):
            receipt, _ = self.stage(expect=2)
        self.assertEqual((receipt["status"], receipt["next_action"]), ("refused", self.publisher.ASSETS_DISAGREE))

    def test_no_request_to_the_loopback_stub_goes_through_a_proxy(self):
        # Every proxy variable points at a listener that records what reaches it. A whole stage, whose asset reads
        # redirect to another loopback host, still talks to the stub directly: no request, and no token, reaches the
        # proxy, on the first hop or after a redirect.
        seen = []

        class Proxy(http.server.BaseHTTPRequestHandler):
            def record(self):
                seen.append((self.command, self.path, self.headers.get("Authorization") is not None))
                self.send_response(502)
                self.end_headers()
            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = do_CONNECT = record

            def log_message(self, format, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        proxy = f"http://127.0.0.1:{server.server_address[1]}"
        with unittest.mock.patch.dict(os.environ, {name: proxy for name in (
                "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")}):
            receipt, _ = self.stage()
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(seen, [])

    def test_fresh_stage_creates_one_draft_with_every_approved_asset(self):
        receipt, _ = self.stage()
        release_id = self.staged_release()
        release = self.stub.releases[release_id]
        self.assertTrue(release["draft"])
        self.assertEqual(release["target_commitish"], self.fixture.candidate)
        self.assertEqual(self.asset_names(release_id), sorted(self.fixture.assets()))
        for asset_id in release["assets"]:
            asset = self.stub.assets[asset_id]
            self.assertEqual(asset["data"], self.fixture.assets()[asset["name"]])
        self.assertEqual(receipt["kind"], "draft")
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(receipt["manifest_sha256"], self.fixture.digest)
        self.assertEqual(receipt["identities"]["release_id"], release_id)
        self.assertIsNone(receipt["identities"]["tag"])
        self.assertEqual(self.effects(receipt), [("create-draft", "applied")] + [("upload", "applied")] * 3)
        self.assertNotIn(TAG, self.stub.tags, "staging must not create the tag")
        self.assertIsNone(self.stub.latest_id)

    def test_rerun_is_a_no_op(self):
        self.stage()
        calls = list(self.stub.calls)
        receipt, _ = self.stage()
        self.assertEqual(self.stub.calls, calls)
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(receipt["observations"]["draft"], "reconciled")

    def test_a_create_answer_that_is_not_the_requested_draft_fails_before_any_upload(self):
        original = self.publisher.GitHub.create_release

        def answer_shows_a_prerelease(instance, payload):
            return original(instance, payload) | {"prerelease": True}
        with unittest.mock.patch.object(self.publisher.GitHub, "create_release", answer_shows_a_prerelease):
            receipt, stderr = self.stage(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "GitHub's answer to draft creation shows that release [0-9]+ is a prerelease")
        self.assertEqual(self.effects(receipt), [("create-draft", "applied")])
        self.assertEqual([call for call in self.stub.calls if call.startswith("upload")], [])

    def test_a_draft_published_during_the_final_pass_is_not_recorded_as_staged(self):
        # The final pass reads the assets, the slowest step, before both release records: a competing run that
        # publishes the draft meanwhile is seen, and the receipt never records a state from an earlier read.
        self.stage()
        release_id = self.staged_release()
        original = self.publisher.verify_release_assets
        for label, upload, status in (("a rerun that writes nothing", False, "refused"),
                                      ("a run that uploads", True, "fail")):
            with self.subTest(label):
                self.stub.releases[release_id]["draft"] = True
                if upload:
                    del self.stub.assets[self.stub.releases[release_id]["assets"].pop()]
                checks = []

                def published_meanwhile(gh, checked, manifest):
                    checks.append(checked)
                    if len(checks) == 2:  # the final pass: a competing run publishes the draft
                        self.stub.releases[release_id]["draft"] = False
                    return original(gh, checked, manifest)
                with unittest.mock.patch.object(self.publisher, "verify_release_assets", published_meanwhile):
                    receipt, stderr = self.stage(expect=self.publisher.EXIT[status])
                self.assertEqual(receipt["status"], status)
                self.assertRegex(stderr, f"after staging, release {release_id} for {re.escape(TAG)} is already "
                                         "published")
                self.assertNotIn("release_state", receipt["observations"])
                self.assertEqual(self.effects(receipt), [("upload", "applied")] if upload else [])
        self.stub.releases[release_id]["draft"] = True
        receipt, _ = self.stage()
        self.assertEqual((receipt["status"], self.effects(receipt)), ("pass", []))
        self.assertEqual(receipt["observations"]["release_state"], "draft")

    def test_a_listing_that_lags_in_the_final_pass_names_stage_as_the_step_to_run_again(self):
        # A competing run publishes the draft during the final pass while the listing still shows it as a draft: the
        # two records disagree, and the refusal names stage, the step that met it, never publish.
        self.stage()
        self.release_id = release_id = self.staged_release()
        original, checks = self.publisher.verify_release_assets, []

        def published_meanwhile(gh, checked, manifest):
            checks.append(checked)
            if len(checks) == 2:  # the final pass
                self.stub.releases[release_id]["draft"] = False
            return original(gh, checked, manifest)
        with unittest.mock.patch.object(self.publisher, "verify_release_assets", published_meanwhile), \
                self.record_shows("listing", draft=True):
            receipt, stderr = self.stage(expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertRegex(stderr, f"after staging, release {release_id} is published at its own endpoint but a draft "
                                 "in the releases listing")
        self.assertRegex(receipt["next_action"], "read the release back with `observe`, and dispatch stage "
                                                 "again once it shows the same state at both")
        self.assertEqual(self.effects(receipt), [])

    def test_a_draft_published_while_staging_uploads_names_the_manual_repair(self):
        # Someone publishes the draft while stage uploads. An upload that lands on the published release cannot be
        # undone by staging: the run fails and names the repair by hand, and it never unpublishes the release.
        names = sorted(self.fixture.assets())

        def publish_every_release(stub):
            for release in stub.releases.values():
                release["draft"] = False
        for label, before in (("just before the last upload", names[-1]), ("just before the second upload", names[1])):
            with self.subTest(label):
                self.stub.releases.clear()
                self.stub.assets.clear()
                self.stub.calls.clear()
                self.stub.before[f"upload:{before}"] = publish_every_release
                receipt, _ = self.stage(expect=3)
                self.assertEqual(receipt["status"], "fail")
                self.assertEqual(receipt["next_action"], self.publisher.PUBLISHED_DURING_STAGING)
                uploads = names.index(before) + 1
                self.assertEqual(self.effects(receipt),
                                 [("create-draft", "applied")] + [("upload", "applied")] * uploads)
                self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_staged_record_retargeted_and_published_is_not_named_for_a_manual_draft(self):
        # After an upload, an ordinary edit retargets the staged record to another tag and publishes it. The record may
        # now serve another release, so the run never tells the operator to make it a draft.
        names = sorted(self.fixture.assets())

        def retarget_and_publish(stub):
            for release in stub.releases.values():
                release.update({"tag_name": "v9.9.9", "draft": False})
        for label, before in (("seen by the final pass", names[-1]), ("seen before the next upload", names[1])):
            with self.subTest(label):
                self.reset()
                self.stub.before[f"upload:{before}"] = retarget_and_publish
                receipt, _ = self.stage(expect=3)
                self.assertEqual(receipt["status"], "fail")
                self.assertEqual(receipt["next_action"], self.publisher.STAGED_RELEASE_MOVED)
                self.assertNotIn("make it a draft", receipt["next_action"])
                self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_final_pass_contradiction_is_reported_before_a_failed_read(self):
        # After the last upload, the draft is marked prerelease and the releases listing stops answering. The
        # confirmed contradiction decides the run, and the failed read is named beside it.
        last = sorted(self.fixture.assets())[-1]

        def prerelease_and_fail_the_listing(stub):
            for release in stub.releases.values():
                release["prerelease"] = True
            stub.faults["list-releases"] = (503, {"message": "injected"})
        self.stub.before[f"upload:{last}"] = prerelease_and_fail_the_listing
        receipt, stderr = self.stage(expect=3)
        release_id = receipt["identities"]["release_id"]
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, f"after staging, release {release_id} is a prerelease \\(a read also failed: ")
        self.assertEqual(self.effects(receipt)[0], ("create-draft", "applied"))

    def test_a_draft_retagged_or_retargeted_while_staging_uploads_fails(self):
        # Just before the last upload, an ordinary edit retags or retargets the draft, which stays a draft: the final
        # pass catches it and the run fails with a named next action, never `pass`.
        last, uploads = sorted(self.fixture.assets())[-1], len(self.fixture.assets())
        cases = (("retagged", {"tag_name": "v9.9.9"}, "the releases naming .* are \\[\\], not exactly the receipted",
                  self.publisher.RECONCILE_RELEASES),
                 ("retargeted", {"target_commitish": "e" * 40}, "draft \\d+ targets another commit than the candidate",
                  "Reconcile the draft: it was staged for another source."))
        for label, fields, pattern, action in cases:
            with self.subTest(label):
                self.reset()
                self.stub.before[f"upload:{last}"] = lambda stub, fields=fields: [
                    release.update(fields) for release in stub.releases.values()]
                receipt, stderr = self.stage(expect=3)
                self.assertEqual(receipt["status"], "fail")
                self.assertRegex(stderr, f"after staging, {pattern}")
                self.assertEqual(receipt["next_action"], action)
                self.assertEqual(self.effects(receipt),
                                 [("create-draft", "applied")] + [("upload", "applied")] * uploads)
                self.assertTrue(all(release["draft"] for release in self.stub.releases.values()))

    def test_a_draft_deleted_while_staging_uploads_never_passes(self):
        # Just before the last upload applies, the draft is deleted: GitHub answers the upload 404, and the final pass
        # shows no release for the tag, so the run fails. Deleted while that upload is in flight, after it applied and
        # with its answer lost, the upload's outcome is unknown, reading it back fails, and the run ends `unknown`.
        last = sorted(self.fixture.assets())[-1]
        with self.subTest("before the upload applies"):
            self.stub.before[f"upload:{last}"] = lambda stub: stub.releases.clear()
            receipt, stderr = self.stage(expect=3)
            self.assertEqual(receipt["status"], "fail")
            self.assertRegex(stderr, f"after staging, the releases naming {re.escape(TAG)} are \\[\\], not exactly "
                                     "the receipted")
            self.assertEqual(receipt["next_action"], self.publisher.RECONCILE_RELEASES)
            self.assertEqual(self.effects(receipt)[-1], ("upload", "rejected"))
        self.reset()
        with self.subTest("while the upload is in flight"):
            original = self.publisher.GitHub.upload_asset

            def applied_then_deleted(instance, released, name, data, content_type):
                try:
                    return original(instance, released, name, data, content_type)
                finally:
                    if name == last:
                        self.stub.releases.clear()
            self.stub.faults[f"upload:{last}"] = "drop-after"
            with unittest.mock.patch.object(self.publisher.GitHub, "upload_asset", applied_then_deleted):
                receipt, stderr = self.stage(expect=4)
            self.assertEqual(receipt["status"], "unknown")
            self.assertRegex(stderr, f"the upload of {re.escape(last)} has an unknown outcome, and reading it back "
                                     "failed")
            self.assertEqual(receipt["next_action"], "Read the draft's assets back before any further write.")
            self.assertEqual(self.effects(receipt)[-1], ("upload", "unknown"))

    def test_the_assets_of_a_deleted_release_answer_404(self):
        # As on GitHub, listing the assets of a release that no longer exists answers 404, which the publisher's client
        # raises as a failed read, never as an empty listing.
        release_id = self.stage()[0]["identities"]["release_id"]
        gh = self.publisher.GitHub(OWNER_REPO, TOKEN, self.stub.base, f"{self.stub.base}/uploads", self.stub.base)
        self.assertTrue(gh.release_assets(release_id))
        del self.stub.releases[release_id]
        with self.assertRaises(self.publisher.ApiError) as raised:
            gh.release_assets(release_id)
        self.assertRegex(str(raised.exception), f"releases/{release_id}/assets.* returned HTTP 404")

    def test_an_uncertain_upload_on_a_draft_published_meanwhile_names_the_publication(self):
        # Just before the last upload applies, the draft is published (or published and retargeted), and the upload's
        # outcome is uncertain. Each exit reads the release once by its ID, so the next action names the publication,
        # as the final pass would: make it a draft by hand while it is this run's, or escalate. A draft still a draft
        # keeps the asset-level action.
        last = sorted(self.fixture.assets())[-1]
        failing = self.publisher.GitHub.release_assets

        def unreadable(instance, released):
            if f"upload:{last}" in self.stub.calls:
                raise self.publisher.ApiError("GET", "releases/assets", 502)
            return failing(instance, released)
        cases = (("a starter", "starter", {"draft": False}, None, 3, "PUBLISHED_DURING_STAGING"),
                 ("a starter on a moved record", "starter", {"draft": False, "target_commitish": "e" * 40}, None, 3,
                  "STAGED_RELEASE_MOVED"),
                 ("an asset not visible", "drop-before", {"draft": False}, None, 4, "PUBLISHED_DURING_STAGING"),
                 ("a failed readback", "drop-after", {"draft": False}, unreadable, 4, "PUBLISHED_DURING_STAGING"),
                 ("a starter on a draft", "starter", {}, None, 3, "RECONCILE_ASSET"))
        for label, fault, fields, listing, expect, action in cases:
            with self.subTest(label):
                self.reset()
                self.stub.before[f"upload:{last}"] = lambda stub, fields=fields: [
                    release.update(fields) for release in stub.releases.values()]
                self.stub.faults[f"upload:{last}"] = fault
                with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", listing or failing):
                    receipt, _ = self.stage(expect=expect)
                self.assertEqual(self.effects(receipt)[-1], ("upload", "unknown"))
                self.assertEqual(receipt["next_action"], getattr(self.publisher, action))

    def test_an_upload_answer_that_does_not_name_the_asset_is_read_back(self):
        # GitHub answers an upload with a record that names no valid asset ID, another name, or an incomplete asset:
        # the upload is not taken as applied, it is read back, and it is never resent.
        original, names = self.publisher.GitHub.upload_asset, sorted(self.fixture.assets())
        for label, fields in (("another name", {"name": "other.zip"}), ("no ID", {"id": None}),
                              ("an incomplete state", {"state": "starter"})):
            with self.subTest(label):
                self.reset()

                def answer(instance, released, name, data, content_type, fields=fields):
                    return original(instance, released, name, data, content_type) | fields
                with unittest.mock.patch.object(self.publisher.GitHub, "upload_asset", answer):
                    receipt, _ = self.stage()
                self.assertEqual(self.effects(receipt), [("create-draft", "applied")]
                                 + [("upload", "unknown"), ("upload-readback", "visible")] * len(names))
                self.assertEqual(len([call for call in self.stub.calls if call.startswith("upload:")]), len(names))

    def test_no_upload_follows_an_uncertain_upload_whose_asset_is_listed_twice(self):
        # The first upload's answer is lost. Once the release lists that asset twice, in the readback of the upload or
        # in the listing read before a later upload, no further upload is sent and the run fails on the duplicate.
        names = sorted(self.fixture.assets())
        cases = (("in the readback", names[0], 1), ("in the last upload's readback", names[-1], 1),
                 ("before the next upload", names[0], 2))
        for label, name, from_read in cases:
            with self.subTest(label):
                self.reset()
                self.stub.faults[f"upload:{name}"] = "drop-after"
                listing, reads = self.publisher.GitHub.release_assets, []

                def doubled(instance, released, name=name, from_read=from_read, reads=reads):
                    listed = listing(instance, released)
                    if f"upload:{name}" in self.stub.calls:
                        reads.append(True)
                        mine = [asset for asset in listed if asset.get("name") == name]
                        if mine and len(reads) >= from_read:
                            listed = listed + [dict(mine[0], id=999990)]
                    return listed
                with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", doubled):
                    receipt, stderr = self.stage(expect=3)
                self.assertEqual([call for call in self.stub.calls if call.startswith("upload:")],
                                 [f"upload:{each}" for each in names[:names.index(name) + 1]])
                self.assertEqual(receipt["status"], "fail")
                self.assertEqual(receipt["next_action"], self.publisher.RECONCILE_ASSET)
                self.assertIn(f"the release lists {name!r}, whose upload had an unknown outcome, more than once",
                              stderr)
        with self.subTest("in a later upload's readback that does not show that upload's asset"):
            # The gate outranks the later upload's own unsettled readback: a duplicate fails the run, not the asset's
            # absence.
            self.reset()
            first, later = names[0], names[1]
            self.stub.faults.update({f"upload:{first}": "drop-after", f"upload:{later}": "drop-before"})
            listing = self.publisher.GitHub.release_assets

            def doubled_later(instance, released):
                listed = listing(instance, released)
                mine = [asset for asset in listed if asset.get("name") == first]
                if f"upload:{later}" in self.stub.calls and mine:
                    listed = listed + [dict(mine[0], id=999990)]
                return listed
            with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", doubled_later):
                receipt, stderr = self.stage(expect=3)
            self.assertEqual([call for call in self.stub.calls if call.startswith("upload:")],
                             [f"upload:{first}", f"upload:{later}"])
            self.assertEqual(receipt["status"], "fail")
            self.assertEqual(receipt["next_action"], self.publisher.RECONCILE_ASSET)
            self.assertIn(f"the release lists {first!r}, whose upload had an unknown outcome, more than once", stderr)
            self.assertNotIn("is not visible", stderr)

    def test_a_draft_published_before_the_pre_upload_read_withholds_the_upload(self):
        # A publication between the upload loop's asset listing and its read of the draft withholds the upload. With
        # no asset of this run on the release, the next action is staging's own, not the make-it-a-draft repair.
        name = sorted(self.fixture.assets())[0]
        for label, created in (("an existing draft", False), ("a draft this run created", True)):
            with self.subTest(label):
                self.reset()
                if not created:
                    self.stage()
                    release_id = self.staged_release()
                    del self.stub.assets[self.stub.releases[release_id]["assets"].pop(0)]
                self.stub.calls.clear()
                original, listed = self.publisher.GitHub.release_assets, []

                def published_after_the_listing(instance, released):
                    listed.append(released)
                    if len(listed) == 2:  # the upload loop's listing: publication follows it, before the release read
                        self.stub.releases[released]["draft"] = False
                    return original(instance, released)
                with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", published_after_the_listing):
                    receipt, stderr = self.stage(expect=3 if created else 2)
                release_id = receipt["identities"]["release_id"]
                self.assertRegex(stderr, f"release {release_id} for {re.escape(TAG)} is already published")
                self.assertEqual(self.effects(receipt), [("create-draft", "applied")] if created else [])
                self.assertEqual(receipt["status"], "fail" if created else "refused")
                self.assertNotEqual(receipt["next_action"], self.publisher.PUBLISHED_DURING_STAGING)
                self.assertEqual([call for call in self.stub.calls if call.startswith("upload")], [])

    def test_partial_upload_resumes_only_the_missing_assets(self):
        release_id = self.stub.add_release(target=self.fixture.candidate)
        first = sorted(self.fixture.assets())[0]
        kept = self.stub.add_asset(release_id, first, self.fixture.assets()[first])
        receipt, _ = self.stage()
        self.assertEqual(self.staged_release(), release_id)
        self.assertIn(kept, self.stub.releases[release_id]["assets"])
        self.assertEqual(self.stub.count(f"upload:{first}"), 0)
        self.assertEqual(self.effects(receipt), [("upload", "applied")] * 2)

    def test_a_changed_asset_is_refused_and_preserved(self):
        release_id = self.stub.add_release(target=self.fixture.candidate)
        name = sorted(self.fixture.assets())[0]
        changed = self.stub.add_asset(release_id, name, b"different bytes")
        receipt, stderr = self.stage(expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertRegex(stderr, "differs from the manifest")
        self.assertEqual(self.stub.releases[release_id]["assets"], [changed])
        self.assertEqual(self.stub.assets[changed]["data"], b"different bytes")
        self.assertEqual([c for c in self.stub.calls if c.startswith("upload")], [])

    def test_a_changed_asset_without_a_provider_digest_is_caught_by_retrieval(self):
        release_id = self.stub.add_release(target=self.fixture.candidate)
        name = sorted(self.fixture.assets())[0]
        original = self.fixture.assets()[name]
        same_size = bytes([original[0] ^ 1]) + original[1:]
        self.stub.add_asset(release_id, name, same_size, digest=False)
        _, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "retrieved bytes hash to")

    def test_unapproved_and_incomplete_assets_refuse(self):
        release_id = self.stub.add_release(target=self.fixture.candidate)
        self.stub.add_asset(release_id, "notes.txt", b"extra")
        _, stderr = self.stage(expect=2)
        # The provider's name for it stays in the local detail; the message names the asset by its ID.
        self.assertRegex(stderr, r"refused: the release holds an unapproved asset \(ID \d+\)\n.*'notes.txt'")
        self.stub.releases[release_id]["assets"].clear()
        name = sorted(self.fixture.assets())[0]
        self.stub.add_asset(release_id, name, b"", state="starter")
        _, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "incomplete upload")

    def test_release_state_refusals(self):
        cases = [
            ("published", dict(draft=False, target=self.fixture.candidate), "already published"),
            ("prerelease", dict(target=self.fixture.candidate, prerelease=True), "is a prerelease"),
            ("other source", dict(target="f" * 40), "targets another commit than the candidate"),
        ]
        for label, release, pattern in cases:
            with self.subTest(label):
                self.stub.releases.clear()
                self.stub.add_release(**release)
                _, stderr = self.stage(expect=2)
                self.assertRegex(stderr, pattern)
                self.assertNotIn("create", self.stub.calls)

    def test_two_releases_for_the_tag_refuse(self):
        self.stub.add_release(target=self.fixture.candidate)
        self.stub.add_release(target=self.fixture.candidate)
        _, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "2 releases name")

    def test_a_competing_draft_created_alongside_fails(self):
        self.stub.before["create"] = lambda stub: stub.add_release(target=self.fixture.candidate)
        receipt, stderr = self.stage(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "competing writer")
        self.assertEqual([c for c in self.stub.calls if c.startswith("upload")], [])

    def create_answering(self, answer):
        """The create applies, but its answer is `answer` rather than the created release."""
        self.stub.before["create"] = lambda stub: stub.add_release(target=self.fixture.candidate)
        self.stub.faults["create"] = (201, answer)

    def assert_read_back_not_repeated(self, receipt):
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(self.stub.count("create"), 1)
        self.assertEqual(self.effects(receipt)[:2], [("create-draft", "unknown"), ("create-draft-readback", "visible")])
        self.assertEqual(self.asset_names(self.staged_release()), sorted(self.fixture.assets()))

    def test_a_create_answer_without_a_release_id_is_read_back_not_repeated(self):
        self.create_answering({})
        receipt, _ = self.stage()
        self.assert_read_back_not_repeated(receipt)

    def test_a_create_answer_with_an_invalid_release_id_is_read_back_not_repeated(self):
        self.create_answering({"id": "101", "tag_name": TAG, "draft": True})
        receipt, _ = self.stage()
        self.assert_read_back_not_repeated(receipt)

    def test_a_created_draft_the_listing_does_not_show_yet_is_unknown(self):
        original = self.publisher.GitHub.releases_for_tag

        def lagging(instance, tag):
            return [] if "create" in self.stub.calls else original(instance, tag)

        with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", lagging):
            receipt, stderr = self.stage(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, "not visible in the listing")
        self.assertNotRegex(stderr, "competing")
        # `observe` lists by tag, so the wait has a way out for a draft another writer retagged: a read by its ID.
        self.assertIn(self.publisher.CREATED_NOT_VISIBLE, receipt["next_action"])
        self.assertIn("read it by its ID (`gh api repos/<owner>/<repo>/releases/<release-id>`)",
                      self.publisher.CREATED_NOT_VISIBLE)
        self.assertIn(self.publisher.ESCALATE, self.publisher.CREATED_NOT_VISIBLE)
        # Staging again is advised only once a read by ID with push access shows the draft gone, twice.
        self.assertIn("with a credential that has push access to the repository", self.publisher.CREATED_NOT_VISIBLE)
        self.assertIn("Stage again only once that read returns 404 and a second read returns 404 again.",
                      self.publisher.CREATED_NOT_VISIBLE)
        self.assertEqual([c for c in self.stub.calls if c.startswith("upload")], [])
        self.stage()  # once the listing shows the draft, staging reconciles it without creating another
        self.assertEqual(self.stub.count("create"), 1)

    def test_a_competing_upload_of_the_same_bytes_is_reconciled(self):
        name = sorted(self.fixture.assets())[1]
        data = self.fixture.assets()[name]
        self.stub.before[f"upload:{name}"] = lambda stub: stub.add_asset(self.staged_release(), name, data)
        receipt, _ = self.stage()
        self.assertIn(("upload", "rejected"), self.effects(receipt))

    def test_a_competing_upload_of_other_bytes_fails_and_is_preserved(self):
        name = sorted(self.fixture.assets())[1]
        self.stub.before[f"upload:{name}"] = lambda stub: stub.add_asset(self.staged_release(), name, b"other")
        receipt, stderr = self.stage(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "differs from the manifest")
        (asset,) = [a for a in self.stub.assets.values() if a["name"] == name]
        self.assertEqual(asset["data"], b"other")

    def test_an_unknown_create_is_read_back_not_repeated(self):
        self.stub.faults["create"] = "drop-after"
        receipt, _ = self.stage()
        self.assertEqual(self.stub.count("create"), 1)
        self.assertEqual(self.effects(receipt)[:2], [("create-draft", "unknown"), ("create-draft-readback", "visible")])
        self.stage()
        self.assertEqual(self.stub.count("create"), 1)

    def test_an_interrupted_create_names_the_restage_route(self):
        def interrupted(instance, payload):
            raise KeyboardInterrupt()

        with unittest.mock.patch.object(self.publisher.GitHub, "create_release", interrupted):
            receipt, _ = self.stage(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.effects(receipt), [("create-draft", "sent")])
        self.assertIn("Read the release, tag, and assets back with `observe`", receipt["next_action"])
        # A creation write with no release ID may have applied while the listing lags: it is not proof of absence.
        action = receipt["next_action"]
        self.assertIn("shows no release for the tag and this receipt records no draft-creation write, stage again",
                      action)
        self.assertIn("A draft-creation write without a release ID (`sent` or `unknown`) may have applied", action)
        self.assertIn("wait at least a minute, and stage again only if a second `observe` still shows no release",
                      action)
        self.assertIn("each write step refuses until the one the passing draft receipt does not name is removed by "
                      "hand; then rerun that step", action)
        self.assertIn("(Publisher, Recover, in docs/agents/release-unit.md)", action)
        self.assertIn("wait until `observe` shows", action)
        self.assertIn(self.publisher.CREATED_NOT_VISIBLE, action)

    def test_both_exits_of_an_unknown_create_name_the_stage_recovery(self):
        self.stub.faults["create"] = "drop-before"
        receipt, _ = self.stage(expect=4)
        self.assertEqual(receipt["next_action"], self.publisher.readback_action("stage"))
        # The same create whose readback fails ends with the same recovery.
        self.stub.faults["create"] = "drop-before"
        self.stub.before["create"] = lambda stub: stub.faults.__setitem__("list-releases", "garbage")
        receipt, stderr = self.stage(expect=4)
        self.assertRegex(stderr, "reading it back failed")
        self.assertEqual(self.effects(receipt), [("create-draft", "unknown")])
        self.assertEqual(receipt["next_action"], self.publisher.readback_action("stage"))

    def test_an_unknown_create_whose_first_readback_shows_two_releases_fails_before_any_upload(self):
        self.stub.faults["create"] = "drop-after"
        competitor, seen = [], []
        self.stub.before["create"] = lambda stub: competitor.append(stub.add_release(target=self.fixture.candidate))
        original = self.publisher.GitHub.releases_for_tag

        def lagging(instance, tag):
            releases = original(instance, tag)
            if "create" not in self.stub.calls:
                return releases
            if seen:  # every later listing lags behind the competing draft
                return [release for release in releases if release["id"] not in competitor]
            seen.append([release["id"] for release in releases])
            return releases

        with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", lagging):
            receipt, stderr = self.stage(expect=3)
        self.assertEqual(len(seen[0]), 2)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "unknown outcome, and the releases naming .* are .*: a competing writer created")
        self.assertEqual(self.effects(receipt), [("create-draft", "unknown")])
        self.assertEqual([c for c in self.stub.calls if c.startswith("upload")], [])
        self.assertIn("(Publisher, Recover, in docs/agents/release-unit.md)", receipt["next_action"])

    def test_an_unknown_create_judges_the_release_it_takes_from_the_first_listing(self):
        # The create's answer is lost, and the first listing that shows a release shows it published; later listings
        # show a draft again (stale or lagging). The release this run takes is judged as that first listing shows
        # it, so the run fails before any upload; it never passes on the later draft read. Control: when every
        # listing shows it published, the run fails the same way.
        original = self.publisher.GitHub.releases_for_tag
        for label, published_reads in (("one published read", 1), ("every read published", 99)):
            with self.subTest(label):
                self.reset()
                self.stub.faults["create"] = "drop-after"
                served = []

                def listing(instance, tag, published_reads=published_reads, served=served):
                    listed = original(instance, tag)
                    if listed and len(served) < published_reads and "create" in self.stub.calls:
                        served.append(True)
                        return [dict(item, draft=False) for item in listed]
                    return listed
                with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", listing):
                    receipt, stderr = self.stage(expect=3)
                self.assertEqual(receipt["status"], "fail")
                self.assertRegex(stderr, "unknown outcome, and release .* is already published")
                self.assertEqual(self.effects(receipt), [("create-draft", "unknown")])
                self.assertEqual([c for c in self.stub.calls if c.startswith("upload")], [])

    def test_an_unknown_create_with_nothing_visible_stops_unknown(self):
        self.stub.faults["create"] = "drop-before"
        receipt, _ = self.stage(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.stub.count("create"), 1)
        self.assertEqual(self.stub.releases, {})

    def test_an_unreadable_create_response_is_read_back_not_refused(self):
        self.stub.faults["create"] = "garbage"
        receipt, _ = self.stage()
        self.assertEqual(self.stub.count("create"), 1)
        self.assertEqual(self.effects(receipt)[:2], [("create-draft", "unknown"), ("create-draft-readback", "visible")])

    def test_an_unknown_upload_is_read_back_not_repeated(self):
        name = sorted(self.fixture.assets())[2]
        self.stub.faults[f"upload:{name}"] = "drop-after"
        receipt, _ = self.stage()
        self.assertEqual(self.stub.count(f"upload:{name}"), 1)
        self.assertIn(("upload-readback", "visible"), self.effects(receipt))
        self.stub.faults.clear()
        self.stub.releases.clear()
        self.stub.assets.clear()
        self.stub.faults[f"upload:{name}"] = "drop-before"
        receipt, _ = self.stage(expect=4)
        self.assertEqual(self.stub.count(f"upload:{name}"), 2)  # one in each staging run, never a retry within one
        self.assertNotIn(name, self.asset_names(self.staged_release()))

    def shows_once(self, extra, when):
        """Patch the asset listing: the first read for which `when(stub calls, reads so far)` holds also lists
        `extra(listed)`."""
        original, shown, reads = self.publisher.GitHub.release_assets, [], []

        def listing(instance, release_id):
            listed = original(instance, release_id)
            reads.append(release_id)
            if not shown and when(self.stub.calls, len(reads)):
                shown.append(True)
                return listed + [extra(listed)]
            return listed
        return unittest.mock.patch.object(self.publisher.GitHub, "release_assets", listing), shown

    def test_an_asset_listed_once_by_the_upload_gate_or_poll_is_judged_then(self):
        # Another writer's asset under an unapproved name, or an approved name listed twice, shows in one read of the
        # upload loop and is gone by the final pass. That read is judged as the final pass judges the listing, and
        # no further upload follows: `refused` before any write of this run, otherwise `fail`. A later read never
        # replaces it, so the run never passes.
        names = sorted(self.fixture.assets())
        unapproved = lambda listed: dict(self.EXTRA)  # noqa: E731
        twice = lambda listed: dict(listed[0])  # noqa: E731
        # The first listing read is the check before the loop; the next is the gate before the first upload.
        cases = (("gate, after the draft's creation", unapproved, lambda calls, reads: reads == 2, None, False,
                  "fail", 0),
                 ("gate, after an upload", unapproved, lambda calls, reads: reads == 3, None, False, "fail", 1),
                 ("gate, an approved name twice", twice, lambda calls, reads: reads == 3, None, False, "fail", 1),
                 ("gate, before any write", unapproved, lambda calls, reads: reads == 2, None, True, "refused", 0),
                 ("poll of an uncertain upload", unapproved, lambda calls, reads: f"upload:{names[0]}" in calls,
                  "drop-after", False, "fail", 1))
        for label, extra, when, fault, existing, status, uploads in cases:
            with self.subTest(label):
                self.reset()
                if existing:  # a draft this run reconciles: the listing before the loop is read unpatched
                    self.stub.add_release(target=self.fixture.candidate)
                if fault:
                    self.stub.faults[f"upload:{names[0]}"] = fault
                patch, shown = self.shows_once(extra, when)
                with patch:
                    receipt, stderr = self.stage(expect=self.publisher.EXIT[status])
                self.assertEqual(shown, [True])
                self.assertEqual(receipt["status"], status)
                self.assertEqual(len([c for c in self.stub.calls if c.startswith("upload:")]), uploads)
                self.assertRegex(stderr, "unapproved asset|more than once")
                self.assertIn(receipt["next_action"], (self.publisher.RECONCILE_UNAPPROVED,
                                                       self.publisher.RECONCILE_ASSET))

    def test_an_asset_size_that_is_not_an_integer_fails_staging(self):
        # A JSON size of another type that Python compares equal (36049.0 == 36049) is not the manifest's size: staging
        # stops on it, so it issues no passing draft receipt that publish would refuse as it loads.
        listing = self.publisher.GitHub.release_assets

        def floats(instance, release_id):
            return [dict(asset, size=float(asset["size"])) for asset in listing(instance, release_id)]
        self.reset()
        with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", floats):
            receipt, stderr = self.stage(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertIn("differs from the manifest: its size differs from", stderr)

    def test_the_upload_gate_names_a_publication_only_after_an_upload_of_this_run(self):
        # The upload gate refuses another writer's unapproved asset in the same read in which the release turns
        # published. Before any upload of this run, the stop keeps the gate's own next action: no asset of this run
        # can be on the release, so the run never tells the operator to make it a draft. After one, it names the
        # manual repair.
        def unapproved_and_published(listed):
            for release in self.stub.releases.values():
                release["draft"] = False
            return dict(self.EXTRA)
        cases = (("before any write", True, 2, "refused", 0, self.publisher.RECONCILE_UNAPPROVED),
                 ("after the draft's creation", False, 2, "fail", 0, self.publisher.RECONCILE_UNAPPROVED),
                 ("after an upload", False, 3, "fail", 1, self.publisher.PUBLISHED_DURING_STAGING))
        for label, existing, reads_at, status, uploads, action in cases:
            with self.subTest(label):
                self.reset()
                if existing:
                    self.stub.add_release(target=self.fixture.candidate)
                patch, shown = self.shows_once(unapproved_and_published, lambda calls, reads: reads == reads_at)
                with patch:
                    receipt, stderr = self.stage(expect=self.publisher.EXIT[status])
                self.assertEqual(shown, [True])
                self.assertEqual((receipt["status"], receipt["next_action"]), (status, action))
                self.assertEqual(len([c for c in self.stub.calls if c.startswith("upload:")]), uploads)
                self.assertIn("unapproved asset", stderr)

    def test_an_uncertain_upload_that_lands_under_an_unapproved_name_fails(self):
        # This run's upload, its answer lost, lands under a name the manifest does not approve: the readback's listing
        # confirms an unapproved asset, which outranks the uploaded name not being visible, so the run fails at once.
        name, original = sorted(self.fixture.assets())[0], self.publisher.GitHub.upload_asset

        def renaming(instance, release_id, asset, data, content_type):
            if asset != name:
                return original(instance, release_id, asset, data, content_type)
            original(instance, release_id, "renamed.bin", data, content_type)
            raise self.publisher.UnknownOutcome("injected")
        with unittest.mock.patch.object(self.publisher.GitHub, "upload_asset", renaming):
            receipt, stderr = self.stage(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(self.effects(receipt)[-1], ("upload", "unknown"))
        self.assertRegex(stderr, "has an unknown outcome, and the release holds an unapproved asset")
        self.assertNotIn("is not visible", stderr)
        self.assertEqual(receipt["next_action"], self.publisher.RECONCILE_UNAPPROVED)

    def test_a_failed_upload_that_leaves_a_starter_asset_fails(self):
        name = sorted(self.fixture.assets())[0]
        self.stub.faults[f"upload:{name}"] = "starter"
        receipt, stderr = self.stage(expect=3)
        self.assertRegex(stderr, "incomplete upload")
        self.assertEqual(self.stub.count(f"upload:{name}"), 1)
        # The uncertain upload is judged before any further write: no other asset is uploaded after it.
        self.assertEqual([c for c in self.stub.calls if c.startswith("upload:")], [f"upload:{name}"])

    def test_an_unknown_upload_whose_visible_bytes_differ_fails_before_another_write(self):
        name = sorted(self.fixture.assets())[0]
        original = self.publisher.GitHub.upload_asset

        def corrupting(instance, release_id, asset, data, content_type):
            original(instance, release_id, asset, b"x" + data if asset == name else data, content_type)
            if asset == name:
                raise self.publisher.UnknownOutcome("injected")

        with unittest.mock.patch.object(self.publisher.GitHub, "upload_asset", corrupting):
            receipt, stderr = self.stage(expect=3)
        self.assertRegex(stderr, "differs from the manifest")
        self.assertEqual([c for c in self.stub.calls if c.startswith("upload:")], [f"upload:{name}"])

    def test_an_unknown_upload_whose_bytes_cannot_be_read_stays_unknown(self):
        name = sorted(self.fixture.assets())[0]
        self.stub.faults[f"upload:{name}"] = "drop-after"
        publisher = self.publisher

        def unreadable(instance, asset_id):
            raise publisher.ApiError("GET", f"releases/assets/{asset_id}", 0, b"injected")

        with unittest.mock.patch.object(self.publisher.GitHub, "asset_bytes", unreadable):
            receipt, _ = self.stage(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(receipt["observations"]["result"], "reading it back failed")
        self.assertEqual([c for c in self.stub.calls if c.startswith("upload:")], [f"upload:{name}"])

    def test_stale_or_missing_source_refuses_before_any_write(self):
        self.stub.tags[TAG] = {"sha": "e" * 40, "type": "commit"}
        _, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "source is stale")
        self.stub.tags.clear()
        annotated = "d" * 40
        self.stub.tags[TAG] = {"sha": annotated, "type": "tag"}
        self.stub.annotated[annotated] = {"sha": "e" * 40, "type": "commit"}
        _, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "source is stale")
        self.stub.tags.clear()
        self.stub.commits.clear()
        _, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "is not in nisavid/computer-use-linux")
        self.assertEqual(self.stub.calls, [])

    def test_an_existing_tag_at_the_candidate_is_accepted(self):
        self.stub.tags[TAG] = {"sha": self.fixture.candidate, "type": "commit"}
        receipt, _ = self.stage()
        self.assertEqual(receipt["identities"]["tag"]["commit"], self.fixture.candidate)

    def test_unit_and_receipt_preconditions_refuse_before_any_request(self):
        cases = []
        status, _, stderr = self.run_cli("stage", *self.common()[:-1], "0" * 64,
                                         "--receipt", self.receipt("construction"))
        cases.append((status, stderr, "differs from the reviewed digest"))
        status, _, stderr = self.run_cli("stage", *self.common())
        cases.append((status, stderr, "requires a passing construction receipt"))
        status, _, stderr = self.run_cli("stage", *self.common(), "--receipt",
                                         self.receipt("construction", digest="1" * 64))
        cases.append((status, stderr, "binds another manifest"))
        status, _, stderr = self.run_cli("stage", *self.common(), "--receipt",
                                         self.receipt("construction", status="unknown"))
        cases.append((status, stderr, "status is 'unknown'"))
        status, _, stderr = self.run_cli("stage", *self.common(), "--repository", "agent-sh/computer-use-linux",
                                         "--receipt", self.receipt("construction"))
        cases.append((status, stderr, "serves only"))
        for status, stderr, pattern in cases:
            with self.subTest(pattern):
                self.assertEqual(status, 2, stderr)
                self.assertRegex(stderr, pattern)
        self.assertEqual(self.stub.requests, [])

    def test_a_receipt_missing_a_field_refuses(self):
        path = self.receipt("construction")
        record = json.loads(path.read_text())
        del record["limitations"]
        path.write_text(json.dumps(record))
        status, _, stderr = self.run_cli("stage", *self.common(), "--receipt", path)
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "must hold exactly")

    def test_a_construction_receipt_with_no_observations_refuses_offline(self):
        empty = self.receipt("construction", observations={})
        status, _, stderr = self.run_cli("check", "--operation", "stage", *self.common()[6:], "--receipt", empty)
        self.assertEqual(status, 2, stderr)
        self.assertRegex(stderr, "the construction receipt has no observations")
        _, stderr = self.operation("stage", receipts=[empty], expect=2)
        self.assertRegex(stderr, "the construction receipt has no observations")
        self.assertEqual(self.stub.requests, [])
        status, _, stderr = self.run_cli("check", "--operation", "stage", *self.common()[6:],
                                         "--receipt", self.receipt("construction"))
        self.assertEqual(status, 0, stderr)

    def test_a_receipt_that_is_not_public_safe_refuses(self):
        cases = [
            ("a host path", {"observations": {"log": "/home/someone/build.log"}}, "a filesystem path"),
            ("an account address", {"identities": {"account": "someone@example.com"}}, "an email address"),
            ("another URL", {"evidence": ["https://example.com/private"]}, "a URL outside this repository"),
            ("a token", {"observations": {"token": "ghp_" + "a" * 36}}, "a credential"),
            ("a repository URL with a query",
             {"evidence": ["https://github.com/nisavid/computer-use-linux/releases?access_token=xyz"]},
             "a URL with a query, a fragment, or an @ sign"),
            ("a repository URL with userinfo",
             {"evidence": ["https://token@github.com/nisavid/computer-use-linux/releases"]},
             "a URL with a query, a fragment, or an @ sign"),
            ("a multi-line body", {"observations": {"body": "line one\nline two"}}, "a control"),
        ]
        for label, override, pattern in cases:
            with self.subTest(label):
                path = self.receipt("construction")
                record = json.loads(path.read_text())
                for key, value in override.items():
                    record[key] = value
                path.write_text(json.dumps(record))
                status, _, stderr = self.run_cli("stage", *self.common(), "--receipt", path)
                self.assertEqual(status, 2, stderr)
                self.assertRegex(stderr, f"not public-safe: {pattern}")
        self.assertEqual(self.stub.requests, [])

    def test_receipts_named_by_digest_come_only_from_the_supplied_directories(self):
        artifact = self.tmp / "unit-artifact"
        (artifact / "nested").mkdir(parents=True)
        construction = self.receipt("construction", directory=artifact / "nested")
        self.receipt("native", directory=artifact)  # present, but not named: ignored
        digest = sha256(construction.read_bytes())
        receipt, _ = self.operation("stage", "--receipt-dir", artifact, "--receipt-sha256", digest)
        self.assertEqual(receipt["prerequisite_receipts"][0]["sha256"], digest)
        status, _, stderr = self.run_cli("stage", *self.common(), "--receipt-dir", artifact,
                                         "--receipt-sha256", "f" * 64)
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "no supplied receipt has the digest")

    def test_an_altered_unit_refuses(self):
        unit = self.tmp / "unit"
        shutil.copytree(self.fixture.unit, unit)
        name = sorted(self.fixture.assets())[0]
        (unit / name).write_bytes(b"altered")
        _, stderr = self.stage(expect=2, unit=unit)
        self.assertRegex(stderr, "builder refuses the unit")
        self.assertEqual(self.stub.requests, [])

    def test_a_synthetic_unit_is_ineligible(self):
        repo, candidates = builder_tests.make_source_repo(self.tmp, [builder_tests.SYNTHETIC])
        baseline = builder_tests.baseline_record(self.tmp, repo, candidates[builder_tests.SYNTHETIC])
        unit = self.tmp / "synthetic"
        builder = load_module(repo / ".agents/fork-release/build.py", "synthetic_builder")
        builder_tests.stub_builder(builder, reported=lambda command: builder_tests.SYNTHETIC)
        self.assertEqual(builder_tests.construct(builder, repo, candidates[builder_tests.SYNTHETIC],
                                                 builder_tests.SYNTHETIC, baseline, unit, "--synthetic"), 0)
        digest = sha256((unit / "release-manifest.json").read_bytes())
        args = self.common(unit)
        args[args.index("--manifest-sha256") + 1] = digest
        status, _, stderr = self.run_cli("stage", *args, "--receipt", self.receipt("construction", digest=digest))
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "synthetic unit is ineligible")

    def test_the_unit_archive_input_extracts_only_plain_files(self):
        archive = self.tmp / "release-unit.tar"
        with tarfile.open(archive, "w") as tar:
            for path in sorted(self.fixture.unit.iterdir()):
                tar.add(path, arcname=path.name)
        args = self.common()
        args[args.index("--unit"):args.index("--unit") + 2] = ["--unit-archive", archive]
        status, _, stderr = self.run_cli("check", "--operation", "stage", *args[6:],
                                         "--receipt", self.receipt("construction"))
        self.assertEqual(status, 0, stderr)
        bad = self.tmp / "bad.tar"
        with tarfile.open(bad, "w") as tar:
            link = tarfile.TarInfo("release-manifest.json")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(link)
        status, _, stderr = self.run_cli("check", "--operation", "stage", "--unit-archive", bad,
                                         "--manifest-sha256", self.fixture.digest)
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "not a plain top-level file")

    def test_a_publisher_that_differs_from_its_revision_refuses(self):
        original = self.fixture.publisher_path.read_bytes()
        self.addCleanup(self.fixture.publisher_path.write_bytes, original)
        self.fixture.publisher_path.write_bytes(original + b"\n# edit\n")
        _, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "differs from revision")
        status, _, stderr = self.run_cli("check", "--operation", "stage", *self.common()[6:],
                                         "--receipt", self.receipt("construction"))
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "differs from revision")
        self.assertEqual(self.stub.requests, [])

    def test_a_replacement_ref_does_not_hide_a_changed_publisher_file(self):
        # A replacement ref in the checkout maps the revision, or the committed publisher file, to an object that holds
        # the edited file. The publisher compares its files with the revision's own tree, as the builder does, and
        # still refuses.
        repo, env = self.fixture.repo, builder_tests.git_env()
        path = self.fixture.publisher_path.relative_to(repo).as_posix()
        original = self.fixture.publisher_path.read_bytes()
        self.addCleanup(self.fixture.publisher_path.write_bytes, original)
        self.fixture.publisher_path.write_bytes(original + b"\n# edit\n")

        def git(*args, **extra):
            return builder_tests.sh("git", "-C", repo, *args, env={**env, **extra}).stdout.decode().strip()
        head, committed, blob = git("rev-parse", "HEAD"), git("rev-parse", f"HEAD:{path}"), git("hash-object", "-w",
                                                                                                "--", path)
        mode, index = git("ls-tree", "HEAD", "--", path).split()[0], str(self.tmp / "twin.index")
        git("read-tree", "HEAD", GIT_INDEX_FILE=index)
        git("update-index", "--cacheinfo", f"{mode},{blob},{path}", GIT_INDEX_FILE=index)
        twin = git("commit-tree", git("write-tree", GIT_INDEX_FILE=index), "-p", head, "-m", "twin")
        for label, replaced, replacement in (("the revision", head, twin), ("the committed file", committed, blob)):
            with self.subTest(label):
                git("replace", replaced, replacement)
                try:
                    status, _, stderr = self.run_cli("check", "--operation", "stage", *self.common()[6:],
                                                     "--receipt", self.receipt("construction"))
                finally:
                    git("replace", "-d", replaced)
                self.assertEqual(status, 2, stderr)
                self.assertRegex(stderr, "differs from revision")
        self.assertEqual(self.stub.requests, [])

    def test_writes_run_only_in_the_dispatched_workflow(self):
        args = ["--api-url", "https://api.github.invalid", "--unit", self.fixture.unit,
                "--manifest-sha256", self.fixture.digest, "--receipt", self.receipt("construction")]
        status, _, stderr = self.run_cli("stage", *args)
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "runs only in .github/workflows/fork-release-publish.yml dispatched from main")
        with unittest.mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true",
                                                   "GITHUB_WORKFLOW_REF": f"{OWNER_REPO}/.github/workflows/"
                                                                          "other.yml@refs/heads/main"}):
            status, _, stderr = self.run_cli("stage", *args)
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "refused")


def assert_new_candidate(case, action):
    """A workflow mismatch's next action is a new candidate from main, never a change to workflow files."""
    case.assertTrue(action.startswith("Cut a new candidate from main and requalify it."), action)
    case.assertNotRegex(action.lower(), "restor|remov|delet|revert|roll|drop|hold workflow")


class WorkflowFilesTest(PublisherCase):
    """stage refuses a candidate whose workflow files differ from the dispatched revision, before any request."""

    def test_differing_workflow_files_refuse_stage_and_its_check(self):
        paths = [self.receipt("construction")]
        change_workflows(self, self.fixture.repo)
        receipt, stderr = self.operation("stage", receipts=paths, expect=2)
        self.assertRegex(stderr, "carries other .github/workflows files than the dispatched revision")
        assert_new_candidate(self, receipt["next_action"])
        self.assertEqual(self.effects(receipt), [])
        status, _, stderr = self.run_cli("check", "--operation", "stage", *self.common()[6:],
                                         *sum((["--receipt", path] for path in paths), []))
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "carries other .github/workflows files")
        self.assertEqual(self.stub.requests, [])

    def test_a_replacement_ref_does_not_hide_the_candidates_workflow_files(self):
        # A replacement ref in the checkout maps the candidate to a commit with the dispatched revision's workflow
        # files. The publisher reads the candidate's own tree, as the builder does, and still refuses.
        paths = [self.receipt("construction")]
        candidate = self.fixture.candidate
        change_workflows(self, self.fixture.repo)
        repo, env = self.fixture.repo, builder_tests.git_env()
        twin = builder_tests.sh("git", "-C", repo, "commit-tree", "HEAD^{tree}", "-p", candidate, "-m", "twin",
                                env=env).stdout.decode().strip()
        builder_tests.sh("git", "-C", repo, "replace", candidate, twin, env=env)
        self.addCleanup(builder_tests.sh, "git", "-C", repo, "replace", "-d", candidate, env=env)
        status, _, stderr = self.run_cli("check", "--operation", "stage", *self.common()[6:],
                                         *sum((["--receipt", path] for path in paths), []))
        self.assertEqual(status, 2, stderr)
        self.assertRegex(stderr, "carries other .github/workflows files")

    def test_every_workflow_mismatch_is_sent_to_a_new_candidate(self):
        # Every refusal of a candidate whose workflow files differ from main's, in stage and before publish's write, and
        # whether or not the candidate carries the publisher's workflow, says to cut a new candidate from main and
        # requalify it. None says to restore, delete, or roll back workflow files: main's hold the publisher's own.
        repo, env = self.tmp / "workflows", builder_tests.git_env()
        builder_tests.sh("git", "init", "--quiet", "--template=", repo, env=env)
        workflows = repo / ".github/workflows"
        workflows.mkdir(parents=True)
        commits = []
        for name in ("ci.yml", "fork-release-publish.yml", "extra.yml"):
            (workflows / name).write_text(f"name: {name}\non: workflow_dispatch\n")
            builder_tests.commit_all(repo, f"add {name}")
            commits.append(builder_tests.sh("git", "-C", repo, "rev-parse", "HEAD").stdout.decode().strip())
        cases = (("a candidate older than the publisher", commits[0], commits[1]),
                 ("a candidate with the publisher", commits[1], commits[2]))
        for (label, candidate, dispatched), operation in itertools.product(cases, ("stage", "publish")):
            with self.subTest(label, operation=operation), \
                    unittest.mock.patch.object(self.publisher, "repository_top", lambda: str(repo)), \
                    unittest.mock.patch.dict(os.environ, {"GITHUB_SHA": dispatched}):
                with self.assertRaises(self.publisher.Stop) as caught:
                    # stage refuses as it compares; publish records the comparison and refuses just before its write.
                    workflows = self.publisher.check_workflows(candidate, dispatched, operation)
                    self.publisher.require_workflows_match(workflows, candidate)
                assert_new_candidate(self, caught.exception.next_action)

    def test_the_checkout_is_read_without_the_callers_git_location_variables(self):
        # A hook or wrapper may export Git's repository-location variables for another repository: the publisher still
        # reads its own checkout, records its revision, and compares its workflow files. The other repository shares
        # no object with the checkout, so each of those Git calls fails or differs if it reads that repository.
        repo, decoy = self.fixture.repo, self.tmp / "decoy"
        head = builder_tests.sh("git", "-C", repo, "rev-parse", "HEAD").stdout.decode().strip()
        tree = builder_tests.sh("git", "-C", repo, "rev-parse", f"{self.fixture.candidate}:.github/workflows")
        builder_tests.sh("git", "init", "--quiet", "--template=", decoy, env=builder_tests.git_env())
        builder_tests.commit_all(decoy, "decoy: another repository")
        paths = [self.receipt("construction")]
        for label, work_tree in (("the decoy's", decoy), ("this checkout's", repo)):
            with self.subTest(work_tree=label), unittest.mock.patch.dict(
                    os.environ, {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(work_tree)}):
                self.assertEqual(self.publisher.publisher_identity(), head)
                status, stdout, stderr = self.run_cli("check", "--operation", "stage", *self.common()[6:],
                                                      *sum((["--receipt", path] for path in paths), []))
                self.assertEqual(status, 0, stderr)
                checked = json.loads(stdout)
                self.assertEqual((checked["procedure_revision"], checked["workflows_tree"]),
                                 (head, tree.stdout.decode().strip()))
        self.assertLessEqual(set(GIT_LOCATION), set(self.publisher.GIT_LOCATION))


def change_workflows(case, repo):
    """Commit a workflow change on top of the fixture's checkout, as a later commit to main would."""
    (repo / ".github/workflows/extra.yml").write_text("name: extra\non: workflow_dispatch\n")
    builder_tests.commit_all(repo, "fixture: change a workflow after the candidate")
    case.addCleanup(builder_tests.sh, "git", "-C", repo, "checkout", "--quiet", "--detach", "HEAD~1",
                    env=builder_tests.git_env())


class PublicLogTest(PublisherCase):
    """In Actions, the log and the receipt hold no provider body, command stderr, or host path."""

    MARKER = "PRIVATE-MARKER"

    def assert_public(self, output):
        for where in ("stdout", "stderr", "text"):
            self.assertNotIn(self.MARKER, output[where], where)
            self.assertNotIn(str(self.tmp), output[where], where)

    def test_a_rejected_write_keeps_the_provider_body_out_of_the_log(self):
        self.stub.faults["create"] = (422, {"message": f"{self.MARKER} at {self.tmp}/secret"})
        output = {}
        with self.actions():
            receipt, _ = self.stage(expect=2, output=output)
        self.assertEqual(receipt["status"], "refused")
        self.assert_public(output)
        self.assertEqual(json.loads(output["stdout"])["status"], "refused")

    def test_a_failed_push_keeps_git_stderr_out_of_the_log(self):
        promote = PromoteTest("test_promotion_creates_an_absent_ref_at_the_catalog_commit")
        promote.__dict__.update({key: value for key, value in self.__dict__.items()})
        PromoteTest.prepare(promote)

        original = self.publisher.GIT
        # A push the remote refused (its porcelain line marks the ref `!`) ends fail; one that exits non-zero with no
        # such line ends unknown. Neither lets Git's error output reach the log.
        for refused, expect, status in ((True, 3, "fail"), (False, 4, "unknown")):
            with self.subTest(status):
                def failing(command, env, refused=refused):
                    if "push" in command:
                        stdout = f"To remote\n!\t{command[-1]}\t[rejected] (stale info)\nDone\n" if refused else ""
                        return subprocess.CompletedProcess(command, 1, stdout.encode(),
                                                           f"{self.MARKER} {self.tmp}".encode())
                    return original(command, env)
                self.publisher.GIT = failing
                output = {}
                with self.actions():
                    receipt, _ = promote.promote(expect=expect, output=output)
                self.assertEqual(receipt["status"], status)
                self.assert_public(output)


# Generic credentials that no listed credential shape matches, and the secret part of each.
PLANTS = ("token=abc123", "password: hunter2")
SECRET_PARTS = ("abc123", "hunter2")


class OutsideTextTest(PublisherCase):
    """No outside text reaches a receipt or the Actions log: receipt text is built only from fixed text and values
    the publisher validated.

    Each test plants a generic credential, one that no listed credential shape matches, in one source of outside
    text, runs an operation as the dispatched workflow would, and requires that no part of it reaches the receipt,
    the Actions log, or the summary. The shape check is the second line of defence and cannot catch these.
    """

    def planted(self, plant, command, *extra, receipts=(), args=None, env=None, parts=SECRET_PARTS):
        """Run one operation in Actions mode; return (exit status, receipt) once no part of `plant` is anywhere."""
        out = self.tmp / f"planted-{len(list(self.tmp.iterdir()))}.json"
        argv = [command, *(self.common() if args is None else args), *extra, "--receipt-out", out]
        for path in receipts:
            argv += ["--receipt", path]
        variables = {"GITHUB_ACTIONS": "true", "GITHUB_WORKFLOW_REF": self.publisher.WORKFLOW_REF, **(env or {})}
        with unittest.mock.patch.dict(os.environ, variables):
            status, stdout, stderr = self.run_cli(*argv)
        text = out.read_text()
        for where, value in (("receipt", text), ("summary", stdout), ("log", stderr)):
            for part in (plant, *parts):
                self.assertNotIn(part, value, f"{part!r} reached the {where}")
        receipt = json.loads(text)
        self.assertEqual(list(self.publisher.public_findings(receipt)), [])
        return status, receipt

    def stage_planted(self, plant, **kwargs):
        return self.planted(plant, "stage", receipts=[self.receipt("construction")], **kwargs)

    def test_a_provider_response_body_and_reason_phrase_stay_out(self):
        for plant in PLANTS:
            body = {"message": plant, "errors": [{"code": plant}], "documentation_url": plant}
            for label, fault, outcome in (("rejected write", ("create", (422, body)), "refused"),
                                          ("unknown write", ("create", (502, body)), "unknown"),
                                          ("failed read", ("list-releases", (500, body)), "refused")):
                with self.subTest(plant=plant, case=label):
                    self.reset()
                    self.stub.reason = plant
                    self.stub.faults[fault[0]] = fault[1]
                    _, receipt = self.stage_planted(plant)
                    self.assertEqual(receipt["status"], outcome)

    def test_a_redirect_location_stays_out(self):
        for plant in PLANTS:
            with self.subTest(plant=plant):
                self.reset()
                self.stub.loop = (f"{self.stub.base}/repos/{OWNER_REPO}/loop/"
                                  f"{urllib.parse.quote(plant, safe='=:')}")
                _, receipt = self.stage_planted(plant)
                self.assertEqual(receipt["status"], "refused")

    def test_a_base_url_path_stays_out(self):
        for plant in PLANTS:
            # A base URL whose path holds the repository, then outside text; the port is closed.
            base = f"http://127.0.0.1:1/{OWNER_REPO}/{plant}"
            for option in ("--api-url", "--uploads-url", "GITHUB_API_URL"):
                with self.subTest(plant=plant, option=option):
                    self.reset()
                    args, env = self.common(), None
                    if option == "GITHUB_API_URL":
                        del args[args.index("--api-url"):args.index("--api-url") + 2]
                        env = {"GITHUB_API_URL": base}
                    else:
                        args[args.index(option) + 1] = base
                    _, receipt = self.stage_planted(plant, args=args, env=env)
                    self.assertIn(receipt["status"], ("refused", "unknown"))

    def test_provider_release_fields_stay_out(self):
        for plant in PLANTS:
            for field in ("id", "target_commitish"):
                with self.subTest(plant=plant, field=field):
                    self.reset()
                    release_id = self.stub.add_release(target=self.fixture.candidate)
                    self.stub.releases[release_id][field] = plant
                    _, receipt = self.stage_planted(plant)
                    self.assertEqual(receipt["status"], "refused")
            # The listing is valid; only the read of that one release answers with another ID. As a draft, the answer
            # differs only in its ID; as a published release, a message about its state would name the planted ID.
            for state, change in (("a draft", {}), ("published", {"draft": False})):
                with self.subTest(plant=plant, field=f"id in the answer to a single-release read, {state}"):
                    self.reset()
                    release_id = self.stub.add_release(target=self.fixture.candidate)
                    self.stub.faults["get-release"] = (200, self.stub.release_json(release_id) | {"id": plant} | change)
                    _, receipt = self.stage_planted(plant)
                    self.assertEqual(receipt["status"], "refused")
                    self.assertEqual(receipt["observations"]["result"],
                                     f"GET releases/{release_id} returned another release ID")
                    self.assertEqual([c for c in self.stub.calls if c.startswith("upload")], [])
            with self.subTest(plant=plant, field="id in the answer to a create"):
                self.reset()
                self.stub.faults["create"] = (201, {"id": plant, "tag_name": TAG, "draft": True})
                _, receipt = self.stage_planted(plant)
                self.assertEqual(receipt["status"], "unknown")
            with self.subTest(plant=plant, field="id in the answer to the publication update"):
                # GitHub's answer to the update is the one release record no read validates before it is judged.
                self.reset()
                receipt, _ = self.stage()
                draft = self.save(receipt, "draft.json")
                release_id = receipt["identities"]["release_id"]
                original = self.publisher.GitHub.update_release

                def forged(instance, released, payload):
                    return original(instance, released, payload) | {"id": plant, "prerelease": True}
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", forged):
                    _, receipt = self.planted(plant, "publish", receipts=self.publish_receipts(draft))
                # An answer with no valid ID does not show the write applied, and its other facts are judged as a
                # read's: this one shows a prerelease, so the run ends unknown, and the planted ID stays out.
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.effects(receipt), [("publish", "unknown")])
                self.assertEqual(receipt["identities"]["release_id"], release_id)
            with self.subTest(plant=plant, field="latest id"):
                self.reset()
                receipt, _ = self.stage()
                draft = self.save(receipt, "draft.json")
                other = self.stub.add_release(tag="v9.9.9", draft=False)
                self.stub.releases[other]["id"] = plant
                self.stub.latest_override = other
                self.planted(plant, "publish", receipts=self.publish_receipts(draft))

    def test_the_release_check_names_only_the_release_it_was_given(self):
        # `check_release` judges records that no read has validated, so whatever a record holds stays out of its
        # messages: they name only the validated ID the caller passes.
        manifest = self.fixture.manifest
        for plant in PLANTS:
            for value in (plant, [plant]):
                for draft in (True, False):
                    for field in ("id", "tag_name", "prerelease", "draft", "target_commitish"):
                        if field == "target_commitish" and not draft:
                            continue  # a published release's target is not judged
                        record = {"id": 7, "tag_name": TAG, "prerelease": False, "draft": draft,
                                  "target_commitish": manifest["candidate_commit"], field: value}
                        with self.subTest(plant=plant, value=type(value).__name__, draft=draft, field=field):
                            with self.assertRaises(self.publisher.Stop) as raised:
                                self.publisher.check_release(record, manifest, draft, 7)
                            for part in (plant, *SECRET_PARTS):
                                self.assertNotIn(part, str(raised.exception))
                                self.assertNotIn(part, raised.exception.next_action)
                            self.assertRegex(str(raised.exception), r"^(release|draft) 7\b")

    def test_provider_asset_fields_stay_out(self):
        name = sorted(self.fixture.assets())[0]
        data = self.fixture.assets()[name]
        for plant in PLANTS:
            for field in ("name", "id", "state", "size", "digest"):
                with self.subTest(plant=plant, field=field):
                    self.reset()
                    release_id = self.stub.add_release(target=self.fixture.candidate)
                    asset_id = self.stub.add_asset(release_id, name, data)
                    self.stub.assets[asset_id][field] = plant
                    _, receipt = self.stage_planted(plant)
                    self.assertEqual(receipt["status"], "refused")

    def test_provider_tag_fields_stay_out(self):
        candidate, tag_object = self.fixture.candidate, "a" * 40
        for plant in PLANTS:
            cases = {"tag object of an annotated ref": ({"sha": plant, "type": "tag"}, {}),
                     "commit of a lightweight ref": ({"sha": plant, "type": "commit"}, {}),
                     "object type": ({"sha": candidate, "type": plant}, {}),
                     "peeled object": ({"sha": tag_object, "type": "tag"},
                                       {tag_object: {"sha": plant, "type": "commit"}}),
                     "peeled type": ({"sha": tag_object, "type": "tag"},
                                     {tag_object: {"sha": candidate, "type": plant}})}
            for label, (ref, annotated) in cases.items():
                with self.subTest(plant=plant, case=label):
                    self.reset()
                    self.stub.tags[TAG] = ref
                    self.stub.annotated.update(annotated)
                    _, receipt = self.stage_planted(plant)
                    self.assertIn(receipt["status"], ("refused", "unknown"))
            # The longest chain the client peels: the object its last read returns is validated too.
            for field, last in (("ID", {"sha": plant, "type": "commit"}), ("type", {"sha": candidate, "type": plant})):
                with self.subTest(plant=plant, case=f"eighth peeled {field}", operation="stage"):
                    self.reset()
                    self.chain(last)
                    _, receipt = self.stage_planted(plant)
                    self.assertEqual(receipt["status"], "refused")
                with self.subTest(plant=plant, case=f"eighth peeled {field}", operation="publish"):
                    self.reset()
                    receipt, _ = self.stage()
                    draft = self.save(receipt, "draft.json")
                    self.chain(last)
                    _, published = self.planted(plant, "publish", receipts=self.publish_receipts(draft))
                    self.assertEqual(published["status"], "refused")

    def chain(self, last, depth=8):
        """Point the tag at `depth` annotated tag objects in a row; the last one names `last`."""
        objects = [f"{index:x}" * 40 for index in range(1, depth + 1)]
        self.stub.tags[TAG] = {"sha": objects[0], "type": "tag"}
        for here, there in zip(objects, objects[1:]):
            self.stub.annotated[here] = {"sha": there, "type": "tag"}
        self.stub.annotated[objects[-1]] = last

    def test_the_longest_tag_chain_still_peels(self):
        self.reset()
        self.chain({"sha": self.fixture.candidate, "type": "commit"})
        receipt, _ = self.stage()
        self.assertEqual(receipt["identities"]["tag"], {"tag_object": "1" * 40, "tag_object_type": "tag",
                                                        "commit": self.fixture.candidate})
        self.reset()
        self.chain({"sha": self.fixture.candidate, "type": "commit"}, depth=9)
        receipt, _ = self.stage(expect=2)
        self.assertIn("does not peel to a commit", receipt["observations"]["result"])

    def test_input_receipt_text_stays_out(self):
        for plant in PLANTS:
            with self.subTest(plant=plant, case="an unknown kind"):
                self.planted(plant, "stage", receipts=[self.receipt("construction"), self.receipt(plant)])
            with self.subTest(plant=plant, case="a repeated unknown kind"):
                self.planted(plant, "stage", receipts=[self.receipt("construction"), self.receipt(plant),
                                                       self.receipt(plant)])
            with self.subTest(plant=plant, case="a repeated unknown route"):
                self.planted(plant, "stage", receipts=[self.receipt("construction"),
                                                       self.receipt("route", route=plant),
                                                       self.receipt("route", route=plant)])
            with self.subTest(plant=plant, case="a key beside a refused value"):
                path = self.receipt("construction")
                record = json.loads(path.read_text())
                record["observations"] = {plant: "/home/someone/build.log"}
                path.write_text(json.dumps(record))
                self.planted(plant, "stage", receipts=[path])
            with self.subTest(plant=plant, case="a recorded tag object"):
                self.reset()
                receipt, _ = self.stage()
                receipt["identities"]["tag"] = {"tag_object": plant, "tag_object_type": "commit"}
                draft = self.save(receipt, "draft.json")
                _, published = self.planted(plant, "publish", receipts=self.publish_receipts(draft))
                self.assertEqual(published["status"], "refused")

    def test_command_line_values_stay_out(self):
        for plant in PLANTS:
            with self.subTest(plant=plant, option="--manifest-sha256"):
                args = self.common()
                args[args.index("--manifest-sha256") + 1] = plant
                self.planted(plant, "stage", receipts=[self.receipt("construction")], args=args)
            with self.subTest(plant=plant, option="--repository"):
                self.planted(plant, "stage", "--repository", plant, receipts=[self.receipt("construction")])

    def test_workflow_environment_values_stay_out(self):
        for plant in PLANTS:
            for variable in ("GITHUB_WORKFLOW_REF", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA",
                             "GITHUB_REF"):
                with self.subTest(plant=plant, variable=variable):
                    self.reset()
                    self.stage_planted(plant, env={variable: plant})

    def test_the_builders_diagnostics_stay_out(self):
        for plant in PLANTS:
            with self.subTest(plant=plant):
                unit = self.tmp / f"unit-{PLANTS.index(plant)}"
                shutil.copytree(self.fixture.unit, unit)
                manifest = json.loads((unit / "release-manifest.json").read_text())
                manifest[plant] = plant
                data = json.dumps(manifest).encode()
                (unit / "release-manifest.json").write_bytes(data)
                args = self.common(unit)
                args[args.index("--manifest-sha256") + 1] = sha256(data)
                _, receipt = self.planted(plant, "stage", args=args,
                                          receipts=[self.receipt("construction", digest=sha256(data))])
                self.assertRegex(receipt["observations"]["result"], "builder refuses the unit")

    def test_an_archive_entry_name_stays_out(self):
        # A name of the archive's safe shape (`abc123`) is outside text too.
        for plant in (*PLANTS, "abc123", "hunter2"):
            with self.subTest(plant=plant):
                archive = self.tmp / f"bad-{len(list(self.tmp.iterdir()))}.tar"
                with tarfile.open(archive, "w") as tar:
                    link = tarfile.TarInfo(plant)
                    link.type, link.linkname = tarfile.SYMTYPE, "release-manifest.json"
                    tar.addfile(link)
                args = self.common()
                args[args.index("--unit"):args.index("--unit") + 2] = ["--unit-archive", archive]
                _, receipt = self.planted(plant, "stage", args=args, receipts=[self.receipt("construction")])
                self.assertRegex(receipt["observations"]["result"], "not a plain top-level file")

    def test_unexpected_exception_text_stays_out(self):
        for plant in PLANTS:
            with self.subTest(plant=plant, where="an unexpected error"):
                self.reset()
                with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag",
                                                side_effect=RuntimeError(plant)):
                    _, receipt = self.stage_planted(plant)
                self.assertEqual(receipt["status"], "refused")
            with self.subTest(plant=plant, where="a connection error during a write"):
                self.reset()
                original = self.publisher.GitHub._send

                def failing(instance, method, url, *args, **kwargs):
                    if method == "POST":
                        raise OSError(plant)
                    return original(instance, method, url, *args, **kwargs)
                with unittest.mock.patch.object(self.publisher.GitHub, "_send", failing):
                    _, receipt = self.stage_planted(plant)
                self.assertEqual(receipt["status"], "unknown")

    def test_git_output_stays_out(self):
        PromoteTest.prepare(self)
        original_run, original_git, original_subprocess = self.publisher.run, self.publisher.GIT, subprocess.run

        def replying(command, plant, stdout=True):
            # No newline on stderr: a control character would let the shape check withhold it on its own.
            text = f"{plant}\n".encode() if stdout else plant.encode()
            return subprocess.CompletedProcess(command, 0 if stdout else 1, text if stdout else b"",
                                               b"" if stdout else text)

        def ls_remote(plant):
            return lambda command, env: (subprocess.CompletedProcess(
                command, 0, f"{plant}\trefs/heads/latest-stable\n".encode(), b"")
                if "ls-remote" in command else original_git(command, env))

        def via_run(match, plant):
            return lambda command, what, env=None: plant if match(command) else original_run(command, what, env=env)

        def via_subprocess(match, plant, stdout=True):
            return lambda command, *args, **kwargs: replying(command, plant, stdout) if match(command) else \
                original_subprocess(command, *args, **kwargs)

        def push_failing(plant, refused=True):
            # A refused push marks the ref `!` in its porcelain output; a silent one exits non-zero without it.
            def push(command, env):
                if "push" not in command:
                    return original_git(command, env)
                stdout = f"!\t{command[-1]}\t[rejected] (stale info)\n" if refused else ""
                return subprocess.CompletedProcess(command, 1, stdout.encode(), plant.encode())
            return push

        cases = {
            "the checkout revision": ("absent", "run", lambda p: via_run(lambda c: c[-1] == "HEAD^{commit}", p)),
            "the workflows tree": ("absent", "subprocess", lambda p: via_subprocess(
                lambda c: c[-1].endswith(":.github/workflows"), p)),
            "the listed stable ref": ("absent", "GIT", ls_remote),
            "the catalog commit": ("absent", "run", lambda p: via_run(lambda c: c[-1] == "refs/heads/catalog", p)),
            # promote's own fetch of the bundle, in its scratch repository (the builder fetches it too, earlier)
            "a fetch's stderr": ("absent", "subprocess", lambda p: via_subprocess(
                lambda c: "fetch" in c and any(str(word).endswith("catalog.git") for word in c), p, stdout=False)),
            "the derived promotion commit": ("seed", "subprocess", lambda p: via_subprocess(
                lambda c: "commit-tree" in c, p)),
            "a push's stderr": ("absent", "GIT", push_failing),
            "a silent push's stderr": ("absent", "GIT", lambda p: push_failing(p, refused=False)),
            "the read-back commit": ("absent", "run", lambda p: via_run(lambda c: c[-1] == "refs/heads/readback", p)),
            "the read-back parents": ("absent", "run", lambda p: via_run(lambda c: "--parents" in c, p)),
        }
        for plant in PLANTS:
            for label, (preimage, where, make) in cases.items():
                with self.subTest(plant=plant, case=label):
                    self.set_stable(None)
                    if preimage == "seed":
                        preimage = PromoteTest.seed_stable(self)
                    replacement = make(plant)
                    if where == "run":
                        patch = unittest.mock.patch.object(self.publisher, "run", replacement)
                    elif where == "GIT":
                        patch = unittest.mock.patch.object(self.publisher, "GIT", replacement)
                    else:
                        patch = unittest.mock.patch.object(subprocess, "run", replacement)
                    with patch:
                        status, _ = self.planted(plant, "promote", "--stable-preimage", preimage, "--git-remote",
                                                 self.remote, receipts=PromoteTest.promote_receipts(self))
                    self.assertNotEqual(status, 0)

    def set_stable(self, commit):
        PromoteTest.set_stable(self, commit)

    def stable(self):
        return PromoteTest.stable(self)

    def make_commit(self, message, parent=None):
        return PromoteTest.make_commit(self, message, parent)


class PublicTextTest(unittest.TestCase):
    """A URL of this repository is exempt from the path and other-URL checks, never from the credential checks.

    No receipt the publisher emits holds a URL, so no query shape is allowed: a repository URL carries a path only,
    never a query, a fragment, or an `@` (userinfo included). A bare repository URL may end in `.git` and in sentence
    punctuation.
    """

    REPO_URLS = ("https://github.com/nisavid/computer-use-linux",
                 "https://api.github.com/repos/nisavid/computer-use-linux",
                 "https://uploads.github.com/repos/nisavid/computer-use-linux")
    SECRETS = {
        "a token in the query": "{url}/releases?token=ghp_abcdefgh12345678",
        "a token in the fragment": "{url}/releases/tag/v1.2.3#ghp_abcdefgh12345678",
        "a token in the path": "{url}/releases/ghp_abcdefgh12345678",
        "a fine-grained token": "{url}/git/ref?github_pat_11ABCDEFG",
        "x-access-token": "{url}/releases?auth=x-access-token:abc",
        "an encoded bearer": "{url}/releases?auth=Bearer%20abcdefgh",
        "an email address": "{url}/releases/download/v1.2.3/someone@example.com",
    }
    PUBLIC = (
        "https://github.com/nisavid/computer-use-linux/releases/tag/v0.1.0-fork.1",
        "https://github.com/nisavid/computer-use-linux/releases/download/v0.1.0-fork.1/computer-use-linux.zip",
        "https://github.com/nisavid/computer-use-linux/actions/runs/123456789/attempts/1",
        "https://api.github.com/repos/nisavid/computer-use-linux/releases/42/assets",
        "https://uploads.github.com/repos/nisavid/computer-use-linux/releases/42/assets",
        "https://github.com/nisavid/computer-use-linux/blob/0123456789abcdef0123456789abcdef01234567/README.md",
        # The builder's runtime download URL, with the tag's `+` encoded.
        "https://github.com/nisavid/computer-use-linux/releases/download/v0.7.11%2Bfrom.0.7.10/runtime.tar.gz",
        "https://github.com/nisavid/computer-use-linux",
        "see https://github.com/nisavid/computer-use-linux/releases/tag/v0.1.0-fork.1 for details",
        # Bare repository URLs: the clone URL, and the URL before a space or sentence punctuation.
        "https://github.com/nisavid/computer-use-linux.git",
        "clone https://github.com/nisavid/computer-use-linux.git, then build",
        "(https://github.com/nisavid/computer-use-linux.git)",
        "see https://github.com/nisavid/computer-use-linux for details",
        "see https://github.com/nisavid/computer-use-linux.",
        "see https://github.com/nisavid/computer-use-linux. Then publish.",
        "the fork (https://github.com/nisavid/computer-use-linux) publishes it",
        "\"https://github.com/nisavid/computer-use-linux\"",
        "'https://github.com/nisavid/computer-use-linux';",
        "https://github.com/nisavid/computer-use-linux: the fork",
        "https://github.com/nisavid/computer-use-linux, then",
        "https://api.github.com/repos/nisavid/computer-use-linux.",
    )

    @classmethod
    def setUpClass(cls):
        cls.publisher = load_module(ROOT / ".agents/fork-release/publish.py", "publisher_public_text")

    def test_every_manual_draft_instruction_carries_the_identity_condition(self):
        # Making a release a draft by hand is told only for a record that still reads as this run's release; any other
        # record may serve another release now, and the operator escalates instead.
        instructions = {name: value for name, value in vars(self.publisher).items()
                        if isinstance(value, str) and re.search(r"draft[^.]* by hand", value)}
        self.assertEqual(set(instructions), {"MAKE_DRAFT_BY_HAND", "MAY_BE_PUBLIC", "PUBLISHED_DURING_STAGING",
                                             "CONFIRM_BEFORE_REVERT", "INTERRUPTED_BEFORE_REVERT"})
        for name, value in instructions.items():
            with self.subTest(name):
                self.assertIn(self.publisher.THIS_RELEASE, value)
                self.assertIn("escalate for a recorded maintainer decision", value)
                self.assertIn(self.publisher.ESCALATE, value)
        # A record that no longer reads as this run's release is never named for a manual draft, and the escalation is
        # the shared one.
        moved = sorted(name for name, value in vars(self.publisher).items()
                       if isinstance(value, str) and name != "MOVED" and self.publisher.MOVED in value)
        self.assertEqual(moved, ["PUBLISH_ANSWER_MOVED", "PUBLISH_FIRST_PASS_MOVED", "PUBLISH_READBACK_MOVED",
                                 "REVERT_ANSWER_MOVED", "REVERT_CHECK_MOVED", "REVERT_READBACK_MOVED",
                                 "STAGED_RELEASE_MOVED"])
        for name in moved + ["UNREAD_ESCALATION"]:  # nor is a record that was not read
            with self.subTest(name):
                value = getattr(self.publisher, name)
                self.assertNotRegex(value, r"draft[^.]* by hand")
                self.assertIn(self.publisher.ESCALATE, value)

    def test_a_credential_inside_a_repository_url_is_not_public_safe(self):
        for url in self.REPO_URLS:
            for label, template in self.SECRETS.items():
                text = template.format(url=url)
                with self.subTest(label, url=url):
                    self.assertIsNotNone(self.publisher.unsafe_reason(text), text)
                    record = {"evidence": [text], "observations": {"url": text}}
                    self.assertEqual(len(list(self.publisher.public_findings(record))), 2, text)
                    self.assertEqual(self.publisher.redact(record),
                                     {"evidence": ["withheld: not public-safe"],
                                      "observations": {"url": "withheld: not public-safe"}})

    def test_ordinary_repository_urls_stay_public_safe(self):
        for text in self.PUBLIC:
            with self.subTest(text):
                self.assertIsNone(self.publisher.unsafe_reason(text))
                self.assertEqual(list(self.publisher.public_findings({"url": text})), [])
                self.assertEqual(self.publisher.redact({"url": text}), {"url": text})

    NOT_PATH_ONLY = {
        "a token query on the bare name": "{url}?token=abc",
        "a fragment on the bare name": "{url}#x",
        "an @ on the bare name": "{url}@x",
        "a fragment on the clone URL": "{url}.git#latest-stable",
        "a query on the clone URL": "{url}.git?x=1",
        "an access token query": "{url}/releases?access_token=xyz",
        "a token query": "{url}/releases?token=abc",
        "an unlisted query": "{url}/releases?foo=bar",
        "a paging query": "{url}/releases/42/assets?per_page=100&page=2",
        "an upload name query": "{url}/releases/42/assets?name=a.tar.gz",
        "an empty query": "{url}/releases?",
        "a fragment": "{url}/releases/tag/v1.2.3#readme",
        "an @ after the host": "{url}/releases@example",
    }
    USERINFO = (
        "https://token@github.com/nisavid/computer-use-linux/releases",
        "https://user:secret@api.github.com/repos/nisavid/computer-use-linux/releases",
        "https://x-access@uploads.github.com/repos/nisavid/computer-use-linux/releases/1/assets",
    )

    def assert_refused_everywhere(self, text):
        self.assertEqual(self.publisher.unsafe_reason(text), "a URL with a query, a fragment, or an @ sign", text)
        record = {"evidence": [text], "observations": {"url": text}}
        self.assertEqual([reason for _, reason in self.publisher.public_findings(record)],
                         ["a URL with a query, a fragment, or an @ sign"] * 2, text)
        self.assertEqual(self.publisher.redact(record), {"evidence": ["withheld: not public-safe"],
                                                         "observations": {"url": "withheld: not public-safe"}})

    def test_a_repository_url_with_a_query_or_fragment_is_refused_and_withheld(self):
        for url in self.REPO_URLS:
            for label, template in self.NOT_PATH_ONLY.items():
                with self.subTest(label, url=url):
                    self.assert_refused_everywhere(template.format(url=url))

    def test_a_url_with_userinfo_is_refused_and_withheld(self):
        for text in self.USERINFO:
            with self.subTest(text):
                self.assert_refused_everywhere(text)

    def test_a_longer_repository_name_is_not_this_repository(self):
        for text in ("https://github.com/nisavid/computer-use-linux-other/releases",
                     "https://github.com/nisavid/computer-use-linux.example.com/x",
                     "https://github.com/nisavid/computer-use-linux._x",
                     "https://github.com/nisavid/computer-use-linux.gitx",
                     "https://github.com/nisavid/computer-use-linux.git.x",
                     "https://github.com/nisavid/computer-use-linux.git-other/x",
                     "https://github.com/nisavid/computer-use-linux.x/releases"):
            with self.subTest(text):
                self.assertEqual(self.publisher.unsafe_reason(text), "a URL outside this repository")

    def test_a_repository_url_does_not_hide_a_path_or_another_url_after_it(self):
        for text in ("https://github.com/nisavid/computer-use-linux /home/someone/log",
                     "https://github.com/nisavid/computer-use-linux https://example.com/x"):
            with self.subTest(text):
                self.assertIsNotNone(self.publisher.unsafe_reason(text))


# --------------------------------------------------------------------------
# publish


# --------------------------------------------------------------------------
# Class checks: the sites each check covers are found in the publisher's own code


def own_nodes(node):
    """The nodes under `node` that belong to it, not to a function or class defined inside it."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield child
        yield from own_nodes(child)


def statement_chains(function):
    """Map the id of each node of `function`'s own body to the statements that enclose it: one (statement list,
    index) pair per level, outermost first. A node in a statement's header (a test, a value, an iterator) has that
    statement's chain; a node in one of its blocks has a longer one."""
    chains = {}

    def block(statements, chain):
        for index, statement in enumerate(statements):
            here = chain + ((id(statements), index),)
            chains[id(statement)] = here
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for value in ast.iter_fields(statement):
                value = value[1]
                items = value if isinstance(value, list) else [value]
                if items and isinstance(items[0], ast.stmt):
                    block(items, here)
                elif items and isinstance(items[0], ast.excepthandler):
                    for handler in items:
                        for node in ast.walk(handler.type) if handler.type else ():
                            chains.setdefault(id(node), here)
                        block(handler.body, here + ((id(handler), 0),))
                else:
                    for item in items:
                        if isinstance(item, ast.AST):
                            for node in ast.walk(item):
                                chains.setdefault(id(node), here)
    block(function.body, ())
    return chains


def dominates(chains, first, then):
    """Whether `first` runs on every path that reaches `then` within one function, read from the statement
    structure alone: `first` lies in a statement before the one that holds `then` in a statement list that encloses
    both, or in the header of a statement that holds `then`. Exceptions, loops, and short-circuit operators are not
    modelled."""
    a, b = chains.get(id(first), ()), chains.get(id(then), ())
    if b[:len(a)] == a:
        return (first.lineno, first.col_offset) <= (then.lineno, then.col_offset)
    level = len(a) - 1
    return len(b) > level and a[:level] == b[:level] and a[level][0] == b[level][0] and a[level][1] < b[level][1]


def position(node):
    return node.lineno, node.col_offset


class PublisherCode:
    """The publisher's functions, read with `ast`, and the facts that the two class checks find in them."""

    FACTS = {"assets", "downloads", "endpoint", "listing", "tag"}
    # The pass's producers turn each read into its fact's value or problem, and the finders order the problems: they
    # end no run themselves on a pass's behalf, so the checks judge the code that uses them.
    PRODUCERS = {"release_snapshot", "snapshot_problems"}
    FINDERS = {"first_contradiction", "require_snapshot", "confirmed_contradiction"}
    NOTES = {"failed_reads", "also_failed"}

    def __init__(self, path):
        self.text = path.read_text()
        self.tree = ast.parse(self.text)
        self.functions, self.parent = {}, {}

        def collect(node, prefix, parent):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = f"{prefix}{child.name}"
                    self.functions[name], self.parent[name] = child, parent
                    collect(child, f"{name}.", name)
                elif not isinstance(child, ast.ClassDef):
                    collect(child, prefix, parent)
        collect(self.tree, "", None)
        self.noreturn = {name for name, function in self.functions.items() if "." not in name
                         and function.returns is not None and ast.unparse(function.returns).endswith("NoReturn")}
        self.constants = {}
        module = load_module(path, f"class_checks_{id(self)}")
        for node in self.tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                value = getattr(module, node.targets[0].id, None)
                if isinstance(value, str):
                    self.constants[node.targets[0].id] = value
        self.this_release = module.THIS_RELEASE
        self.values = self.pass_values()

    def resolve(self, caller, name):
        """The function a bare name calls from `caller`: a function nested in it or in an enclosing one, or a
        module-level one."""
        scope = caller
        while scope is not None:
            if f"{scope}.{name}" in self.functions:
                return f"{scope}.{name}"
            scope = self.parent[scope]
        return name if name in self.functions else None

    def excluded(self, name):
        root = name.split(".")[0]
        return root in self.PRODUCERS | self.FINDERS | self.NOTES

    # -- (a) a pass's values

    def value_of(self, expression, env, returns):
        """The pass value an expression holds: (kind, partial, single), a tuple of them, or None. `kind` is `pass`
        (a Snapshot), `problems` (its judgment), `fact` (one read), or `problem` (one fact's problem)."""
        if isinstance(expression, ast.Name):
            return env.get(expression.id)
        if isinstance(expression, ast.Tuple):
            return tuple(self.value_of(item, env, returns) for item in expression.elts)
        if isinstance(expression, ast.Attribute) and expression.attr in self.FACTS:
            base = self.value_of(expression.value, env, returns)
            if isinstance(base, tuple) and len(base) == 3 and base[0] == "pass":
                return ("fact", base[1], base[2])
            return None
        if isinstance(expression, ast.Subscript):
            base = self.value_of(expression.value, env, returns)
            if isinstance(base, tuple) and len(base) == 3 and base[0] == "problems":
                return ("problem", base[1], base[2])
            return None
        if not isinstance(expression, ast.Call):
            return None
        func = expression.func
        if isinstance(func, ast.Attribute) and func.attr == "get":
            base = self.value_of(func.value, env, returns)
            if isinstance(base, tuple) and len(base) == 3 and base[0] == "problems":
                return ("problem", base[1], base[2])
            return None
        if not isinstance(func, ast.Name):
            return None
        if func.id == "release_snapshot":
            return ("pass", False, False)
        if func.id == "Snapshot":
            read = [arg for arg in expression.args if not (isinstance(arg, ast.Name) and arg.id == "UNREAD")]
            return ("pass", False, len(read) == 1)
        if func.id == "snapshot_problems" and expression.args:
            base = self.value_of(expression.args[0], env, returns)
            partial, single = (base[1], base[2]) if isinstance(base, tuple) and len(base) == 3 else (False, False)
            return ("problems", partial, single)
        return returns.get(func.id)

    def bind(self, target, value, env):
        if isinstance(target, ast.Name):
            if isinstance(value, tuple) and len(value) == 3 and isinstance(value[0], str):
                env[target.id] = value
        elif isinstance(target, ast.Tuple) and isinstance(value, tuple) and len(value) == len(target.elts) and not (
                len(value) == 3 and isinstance(value[0], str)):
            for item, part in zip(target.elts, value):
                self.bind(item, part, env)

    def pass_values(self):
        """{function: {name: (kind, partial, single)}}, from the producers' results through assignments, loops,
        returns, and calls with a pass value as an argument; the function a pass hands its partial state to
        (`release_snapshot(..., contain=...)`) takes a partial pass."""
        params = {name: {} for name in self.functions}
        for name, function in self.functions.items():
            for node in own_nodes(function):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                        and node.func.id == "release_snapshot":
                    for keyword in node.keywords:
                        if keyword.arg == "contain" and isinstance(keyword.value, ast.Name):
                            callee = self.resolve(name, keyword.value.id)
                            if callee:
                                params[callee][self.functions[callee].args.args[0].arg] = ("pass", True, False)
        envs, returns = {}, {}
        for _ in range(10):
            changed = False
            for name, function in self.functions.items():
                env = dict(params[name])
                local = {key.rsplit(".", 1)[-1]: value for key, value in returns.items()
                         if self.resolve(name, key.rsplit(".", 1)[-1]) == key}
                for _ in range(3):
                    for node in own_nodes(function):
                        if isinstance(node, ast.Assign):
                            value = self.value_of(node.value, env, local)
                            for target in node.targets:
                                self.bind(target, value, env)
                        elif isinstance(node, ast.For) and isinstance(node.iter, (ast.Tuple, ast.List)):
                            values = [self.value_of(item, env, local) for item in node.iter.elts]
                            values = [value for value in values if value]
                            if values:
                                self.bind(node.target, values[0], env)
                for node in own_nodes(function):
                    if isinstance(node, ast.Return) and node.value is not None:
                        value = self.value_of(node.value, env, local)
                        if value and returns.get(name) != value:
                            returns[name], changed = value, True
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                        callee = self.resolve(name, node.func.id)
                        if callee is None or self.excluded(callee):
                            continue
                        args = self.functions[callee].args.args
                        pairs = list(zip([arg.arg for arg in args], node.args))
                        pairs += [(keyword.arg, keyword.value) for keyword in node.keywords if keyword.arg]
                        for param, argument in pairs:
                            value = self.value_of(argument, env, local)
                            if isinstance(value, tuple) and len(value) == 3 and isinstance(value[0], str) \
                                    and params[callee].get(param) != value:
                                params[callee][param], changed = value, True
                envs[name] = env
            if not changed:
                break
        return envs

    # -- (a) failed reads that end a run

    def guarded(self, function, node, name):
        """Whether `node` lies in the block of an `if` whose test requires `isinstance(name, Stop)`: there, `name`
        is a confirmed contradiction, not a failed read."""
        for statement in own_nodes(function):
            if not isinstance(statement, ast.If):
                continue
            tests = statement.test.values if isinstance(statement.test, ast.BoolOp) and isinstance(
                statement.test.op, ast.And) else [statement.test]
            if any(isinstance(test, ast.Call) and isinstance(test.func, ast.Name) and test.func.id == "isinstance"
                   and isinstance(test.args[0], ast.Name) and test.args[0].id == name
                   and ast.unparse(test.args[1]) == "Stop" for test in tests):
                if any(child is node for body in statement.body for child in ast.walk(body)):
                    return True
        return False

    def carries_failed_read(self, function, env, expression):
        """Whether `expression` raises, or names in its text, a read that failed: the `error` of a read, or a
        problem not known to be a contradiction. Notes that name failed reads beside a contradiction, and a pass
        that reads one fact alone, are not counted."""
        def walk(node):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in self.NOTES:
                return
            yield node
            for child in ast.iter_child_nodes(node):
                yield from walk(child)
        for node in walk(expression):
            if isinstance(node, ast.Attribute) and node.attr == "error":
                value = self.value_of(node.value, env, {})
                if isinstance(value, tuple) and len(value) == 3 and value[0] in ("fact", "problem") and not value[2]:
                    return True
            if isinstance(node, (ast.Name, ast.Subscript)) and isinstance(node.ctx, ast.Load):
                value = self.value_of(node, env, {})
                if isinstance(value, tuple) and len(value) == 3 and value[0] == "problem" and not value[2] and not (
                        isinstance(node, ast.Name) and self.guarded(function, node, node.id)):
                    return True
        return False

    def failed_read_exits(self, name):
        """The raises, and calls of functions that never return, through which `name` ends a run on a failed read
        of a pass."""
        function, env = self.functions[name], self.values[name]
        exits = []
        for node in own_nodes(function):
            if isinstance(node, ast.Raise) and node.exc is not None:
                if self.carries_failed_read(function, env, node.exc):
                    exits.append(node)
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and isinstance(
                    node.value.func, ast.Name) and node.value.func.id in self.noreturn:
                if self.carries_failed_read(function, env, node.value):
                    exits.append(node)
        return exits

    def judges(self):
        """Every function that holds a value of a pass over the release, apart from its producers and finders."""
        return sorted(name for name, env in self.values.items() if env and not self.excluded(name))

    def failed_read_violations(self):
        """Each failed-read exit that no finder of the pass's contradictions dominates, or that a function holding a
        partial pass makes before the pass reads its later facts."""
        violations = []
        for name in self.judges():
            function, env = self.functions[name], self.values[name]
            chains = statement_chains(function)
            finders = [node for node in own_nodes(function) if isinstance(node, ast.Call)
                       and isinstance(node.func, ast.Name) and node.func.id in self.FINDERS]
            partial = any(value[1] for value in env.values())
            for exit in self.failed_read_exits(name):
                where = f"{name}:{exit.lineno}: {ast.unparse(exit).splitlines()[0]}"
                # A finder counts only after the latest binding of the pass values the exit uses: one that judged an
                # earlier pass says nothing of this one.
                names = {node.id for node in ast.walk(exit) if isinstance(node, ast.Name) and node.id in env}
                binds = [node for node in own_nodes(function) if isinstance(node, (ast.Assign, ast.For))
                         and any(isinstance(target, ast.Name) and target.id in names
                                 for bound in (node.targets if isinstance(node, ast.Assign) else [node.target])
                                 for target in ast.walk(bound))
                         and dominates(chains, node, exit)]
                after = max(map(position, binds), default=(0, 0))
                if partial:
                    violations.append(f"{where} (a partial pass: its later facts are not yet read)")
                elif not any(dominates(chains, finder, exit) and position(finder) > after for finder in finders):
                    violations.append(f"{where} (no finder of the pass's contradictions comes first)")
        return violations

    # -- (a) the results of the value-returning finders

    VALUE_FINDERS = {"first_contradiction", "confirmed_contradiction"}

    @staticmethod
    def reaches(chains, first, then):
        """Whether `then` comes after `first` on some path through one function: at the first level where their
        enclosing statements differ, both lie in one statement list and `first` is earlier. A node in another branch
        of an `if` or a `try` is not reached. Loops and exceptions are not modelled."""
        a, b = chains.get(id(first), ()), chains.get(id(then), ())
        for x, y in zip(a, b):
            if x != y:
                return x[0] == y[0] and x[1] < y[1]
        return position(first) < position(then)

    def uses(self, function, chains, node, name):
        """The references to `name` that come after `node` on a path through `function`, earliest first."""
        return sorted((ref for ref in own_nodes(function) if isinstance(ref, ast.Name) and ref.id == name
                       and self.reaches(chains, node, ref)), key=position)

    @staticmethod
    def parents(function):
        return {id(child): node for node in [function, *own_nodes(function)] for child in ast.iter_child_nodes(node)}

    def bound_name(self, parents, call):
        """The name an assignment binds to `call`'s result, through `not`, or None."""
        node = parents.get(id(call))
        if isinstance(node, ast.UnaryOp):
            node = parents.get(id(node))
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            return node.targets[0].id
        return None

    def guarding_tests(self, function, node):
        """The tests of the `if` statements whose body holds `node`."""
        return [statement.test for statement in own_nodes(function) if isinstance(statement, ast.If)
                and any(child is node for body in statement.body for child in ast.walk(body))]

    def finder_result_violations(self):
        """Each value-returning finder whose result is not kept, or is replaced before it is read; and each failed-read
        exit that such a finder dominates but whose enclosing `if` does not read the finder's result."""
        violations = []
        for name in self.judges():
            function = self.functions[name]
            chains, parents = statement_chains(function), self.parents(function)
            kept = {}
            for node in own_nodes(function):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                        and node.func.id in self.VALUE_FINDERS:
                    where = f"{name}:{node.lineno}: {node.func.id}"
                    bound = self.bound_name(parents, node)
                    uses = self.uses(function, chains, node, bound) if bound else []
                    if bound is None:
                        violations.append(f"{where} (its result is not kept)")
                    elif not uses or not isinstance(uses[0].ctx, ast.Load):
                        violations.append(f"{where} (its result is {'replaced' if uses else 'never read'} first)")
                    else:
                        kept[id(node)] = (node, bound)
            for exit in self.failed_read_exits(name):
                finders = [(node, bound) for node, bound in kept.values() if dominates(chains, node, exit)]
                tests = self.guarding_tests(function, exit)
                if finders and not any(isinstance(ref, ast.Name) and ref.id == bound
                                       for test in tests for ref in ast.walk(test) for _, bound in finders):
                    violations.append(f"{name}:{exit.lineno}: {ast.unparse(exit).splitlines()[0][:100]} (no test "
                                      "of the finder's result encloses it)")
        return violations

    # -- (b) the choke point for conclusions about this run's release

    # The functions where every conclusion about this run's release goes through `conclude`, and publish's first pass:
    # its statements from the first pass's read up to the decision whether an earlier run published the release.
    COVERED = ("contain_publication", "classify_publication", "return_to_draft", "withhold_revert")
    FIRST_PASS = ("first", "already")
    CONCLUSIONS = {"conclude", "require_ours", "withhold_revert", "return_to_draft"}
    # The identity gates each function must hold: `conclude`'s claim, `require_ours`'s, in `contain_publication` the
    # records the pass already read (GitHub's answer to the update and the endpoint) before a revert, the answer
    # before the withheld revert for its asset list, before the exit for an unread endpoint and changed assets, and
    # before the exit for an unknown outcome, and in `return_to_draft` the read just before the revert and GitHub's
    # answer to it.
    GATES = {"conclude": 1, "require_ours": 1, "contain_publication": 4, "return_to_draft": 2}
    EMITTERS = {"Stop", "refuse", "require"}
    # The publisher's own functions that turn whatever a call inside the function they are handed raises (an
    # `ApiError` or a `Stop`) into a value: a call inside a lambda handed to one of them emits nothing.
    CATCHERS = {"problem_of", "attempt"}
    # The `require_ours` calls each covered site must hold: publish's first pass (one loop over its records),
    # GitHub's answer to the update and the readback pass in `classify_publication`, and the readback after a revert.
    IDENTITY_CHECKS = {"contain_publication": 0, "classify_publication": 2, "return_to_draft": 1,
                       "withhold_revert": 0, "publish (first pass)": 1}
    # A claim about the release's state, or a next action for it.
    CLAIM = re.compile(r"reads as (a draft|published|absent)|still reads|a draft again|is published|by hand|escalat|"
                       r"promotion is withheld|publish again|read (it|the release) back", re.IGNORECASE)
    # The sites in the covered functions that emit without `conclude`, each exempt by name.
    EXEMPT = {
        "Reconcile the tag": "tag-level: the confirmed contradiction of the tag, which says nothing of the release's "
                             "state",
        "problem.next_action": "the forward of a confirmed contradiction's own next action: routing that path through "
                               "conclude would let a failed read hide a confirmed contradiction, which is the 589 "
                               "class",
        "require_snapshot": "publish's first pass: the shared pre-write check (another release naming the tag, a state "
                            "disagreement, absence, a prerelease, or a failed read, each with its own next action, "
                            "such as the documented way out for a second release), exempt only after the loop that "
                            "runs `require_ours` on every record the pass read, so a record that moved has already "
                            "been escalated through conclude",
    }
    # Exempt by name and outside the choke point: none of them may appear in a covered function.
    OUTSIDE = {
        "RECONCILE_ASSET": "asset-level: it names an exposed asset, never the release's state",
        "RESTORE_PROMOTED_TAG": "tag-level: promote's repair of the stable tag",
        "readback_action": "generic: the recovery read for a failed read, which claims nothing about the release",
    }

    def covered_nodes(self):
        """{covered site: its own nodes, docstrings left out}."""
        def body(function):
            skip = function.body[0] if function.body and isinstance(function.body[0], ast.Expr) and isinstance(
                function.body[0].value, ast.Constant) else None
            return [node for statement in function.body if statement is not skip
                    for node in [statement, *own_nodes(statement)]]
        sites = {name: body(self.functions[name]) for name in self.COVERED}
        statements = self.functions["publish"].body
        names = [next((target.id for target in statement.targets if isinstance(target, ast.Name)), None)
                 if isinstance(statement, ast.Assign) else None for statement in statements]
        first, last = names.index(self.FIRST_PASS[0]), names.index(self.FIRST_PASS[1])
        sites["publish (first pass)"] = [node for statement in statements[first:last]
                                         for node in [statement, *own_nodes(statement)]]
        return sites

    @staticmethod
    def caught(nodes, node):
        """Whether `node` raises an exception that a handler of a `try` around it catches by name: no emission."""
        if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and isinstance(node.exc.func, ast.Name)):
            return False
        return any(isinstance(statement, ast.Try) and any(child is node for body in statement.body
                                                          for child in ast.walk(body))
                   and any(handler.type is not None and node.exc.func.id in {
                       name.id for name in ast.walk(handler.type) if isinstance(name, ast.Name)}
                       for handler in statement.handlers) for statement in nodes)

    def emitters(self):
        """`EMITTERS` and every function of the publisher, apart from the choke point and `CATCHERS`, that calls one,
        directly or through another (calls inside a lambda handed to a catcher, and calls of a parameter, left out)."""
        found = set(self.EMITTERS)
        while True:
            more = {name for name, function in self.functions.items() if "." not in name
                    and name not in found | self.CATCHERS | self.CONCLUSIONS | {"conclude"}
                    and any(called in found for called in self.calls(list(own_nodes(function)), function).values())}
            if not more:
                return found
            found |= more

    def calls(self, nodes, function=None):
        """{id of a call: the name it calls} for the calls by name among `nodes` that can raise into them: not inside
        a lambda handed to a catcher, and not of one of `function`'s parameters."""
        params = {arg.arg for arg in ast.walk(function.args) if isinstance(arg, ast.arg)} if function else set()
        caught = {id(inner) for node in nodes if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                  and node.func.id in self.CATCHERS for argument in node.args if isinstance(argument, ast.Lambda)
                  for inner in ast.walk(argument)}
        return {id(node): node.func.id for node in nodes if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name) and id(node) not in caught and node.func.id not in params}

    def after_identity_loop(self, node):
        """Whether `node`, in publish, follows a loop over `release_reads(...)` whose body calls `require_ours`."""
        publish = self.functions["publish"]
        chains = statement_chains(publish)
        return any(isinstance(loop, ast.For) and ast.unparse(loop.iter).startswith("release_reads(")
                   and any(isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                           and call.func.id == "require_ours" for body in loop.body for call in ast.walk(body))
                   and dominates(chains, loop, node) for loop in own_nodes(publish))

    def exemption(self, node, site=None):
        """The name of the exemption that covers an emitting call or raise, or None."""
        call = node.exc if isinstance(node, ast.Raise) else node
        if site == "publish (first pass)" and isinstance(call, ast.Call) and isinstance(call.func, ast.Name) \
                and call.func.id == "require_snapshot" and self.after_identity_loop(call):
            return "require_snapshot"
        if isinstance(call, ast.Call) and len(call.args) >= 3:
            action = call.args[2]
            if isinstance(action, ast.Constant) and str(action.value).startswith("Reconcile the tag"):
                return "Reconcile the tag"
            if ast.unparse(action) == "problem.next_action":
                return "problem.next_action"
        return None

    def choke_point_violations(self):
        """Each site in a covered function that emits, names a claim or next action, or uses a name kept outside the
        choke point, other than through `conclude`; and the exemptions found, by name."""
        claims = {name for name, value in self.constants.items() if self.CLAIM.search(value)}
        emitters = self.emitters()
        violations, exempt = [], []
        for site, nodes in self.covered_nodes().items():
            inside = set()
            function = self.functions.get(site)
            if function is not None:
                roots = function.body
            else:
                roots = [node for node in nodes if isinstance(node, ast.stmt)]
            for root in roots:
                for node in ast.walk(root):
                    if node is not function and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        violations.append(f"{site}:{node.lineno}: {node.name} (a nested definition, which the check "
                                          "does not follow)")
            calls = self.calls(nodes, function)
            for node in nodes:
                emits = isinstance(node, ast.Raise) or calls.get(id(node)) in emitters
                if emits and self.caught(nodes, node):
                    inside |= {id(child) for child in ast.walk(node)}
                    continue
                if emits and id(node) not in inside:
                    if isinstance(node, ast.Raise) and node.exc is not None:
                        inside |= {id(child) for child in ast.walk(node.exc)}
                    reason = self.exemption(node, site)
                    if reason:
                        exempt.append((site, reason))
                        inside |= {id(child) for child in ast.walk(node)}
                        continue
                    violations.append(f"{site}:{node.lineno}: {ast.unparse(node).splitlines()[0][:90]} (emits "
                                      "outside conclude)")
            for node in nodes:
                if id(node) in inside:
                    continue
                if isinstance(node, ast.Name) and (node.id in claims or node.id in self.OUTSIDE):
                    violations.append(f"{site}:{node.lineno}: {node.id} (a claim or next action outside conclude)")
                elif isinstance(node, ast.Constant) and isinstance(node.value, str) and self.CLAIM.search(node.value):
                    violations.append(f"{site}:{node.lineno}: {node.value[:60]!r} (a claim or next action outside "
                                      "conclude)")
        return sorted(set(violations)), sorted(exempt)

    def gate_violations(self):
        """Each identity result (`still_ours`) in a covered site, in `conclude`, or in `require_ours` that gates no
        conclusion: not in the test of an `if` whose body concludes, nor kept in a name that such a test reads first.
        Each function in `GATES` must hold exactly that many gates, and each covered site exactly the `require_ours`
        calls `IDENTITY_CHECKS` pins."""
        violations = []
        for site, nodes in self.covered_nodes().items():
            count = sum(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "require_ours" for node in nodes)
            if count != self.IDENTITY_CHECKS[site]:
                violations.append(f"{site}: {count} require_ours calls, not {self.IDENTITY_CHECKS[site]}")
        sites = {name: self.functions[name] for name in (*self.COVERED, "conclude", "require_ours", "publish")}
        for name, function in sites.items():
            chains, parents = statement_chains(function), self.parents(function)
            ifs = [node for node in own_nodes(function) if isinstance(node, ast.If)]

            def concludes(statement, name=name):
                return any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                           and node.func.id in self.CONCLUSIONS for body in statement.body
                           for node in ast.walk(body)) or (name == "conclude" and any(
                               isinstance(node, ast.Raise) and "claim" in ast.unparse(node)
                               for body in statement.body for node in ast.walk(body)))
            gates = 0
            for call in own_nodes(function):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id == "still_ours"):
                    continue
                tested = [statement for statement in ifs if any(node is call for node in ast.walk(statement.test))]
                bound = self.bound_name(parents, call)
                uses = self.uses(function, chains, call, bound) if bound else []
                read = [statement for statement in ifs if any(ref in uses for ref in ast.walk(statement.test))]
                if any(concludes(statement) for statement in tested) or (
                        uses and isinstance(uses[0].ctx, ast.Load) and any(concludes(statement) for statement in read)):
                    gates += 1
                else:
                    violations.append(f"{name}:{call.lineno}: {ast.unparse(call)} (its result gates no conclusion)")
            if name in self.GATES and gates != self.GATES[name]:
                violations.append(f"{name}: {gates} identity gates, not {self.GATES[name]}")
        return violations


# One or more corruptions of each receipt identity field an operation reads, each of which `check` must refuse.
IDENTITY_CORRUPTIONS = {
    ("draft", "release_id"): (lambda value: None, lambda value: str(value)),
    ("draft", "assets"): (lambda value: [],
                          lambda value: [{k: v for k, v in value[0].items() if k != "id"}] + value[1:]),
    ("draft", "tag"): (lambda value: "v1", lambda value: {"tag_object": "x", "tag_object_type": "commit"}),
    ("publication", "release_id"): (lambda value: None,),
    ("publication", "tag_object"): (lambda value: None, lambda value: "x"),
    ("publication", "tag_object_type"): (lambda value: None, lambda value: "blob"),
}

# A corruption of each field of a receipted asset that publish compares with the release (`RECEIPT_ASSET_FIELDS`):
# `check` must refuse each, since no release could match the receipt.
ASSET_CORRUPTIONS = {
    "id": (lambda asset: {k: v for k, v in asset.items() if k != "id"},
           lambda asset: {**asset, "id": str(asset["id"])}),
    "name": (lambda asset: {**asset, "name": "other.zip"},),
    "size": (lambda asset: {k: v for k, v in asset.items() if k != "size"},
             lambda asset: {**asset, "size": asset["size"] + 1},
             lambda asset: {**asset, "size": float(asset["size"])}),  # equal as a number, never as a receipted key
    "state": (lambda asset: {k: v for k, v in asset.items() if k != "state"},
              lambda asset: {**asset, "state": "starter"}),
}


def enclosing(tree):
    """{node: the innermost function or class definition holding it, by qualified name}."""
    owner = {}

    def walk(node, name):
        for child in ast.iter_child_nodes(node):
            inner = f"{name}.{child.name}" if name and isinstance(child, (ast.FunctionDef, ast.ClassDef)) else (
                child.name if isinstance(child, (ast.FunctionDef, ast.ClassDef)) else name)
            owner[child] = name
            walk(child, inner)
    walk(tree, None)
    return owner


class ClassCheckTest(unittest.TestCase):
    """Two classes of fault, read from the publisher's own code, not from a list of known sites: (a) a run ended on a
    failed read before the pass's confirmed contradictions, checked in every judge of a pass; (b) a conclusion about
    this run's release that no identity check of its latest read decides, checked in the functions behind the choke
    point. What each check finds, and what it does not, is stated in its docstring."""

    @classmethod
    def setUpClass(cls):
        cls.code = PublisherCode(ROOT / ".agents/fork-release/publish.py")

    def test_no_pass_ends_a_run_on_a_failed_read_before_its_contradictions(self):
        """Every function that holds a value of a pass over the release (a Snapshot, its problems, one of its facts,
        or one fact's problem, followed through assignments, loops, returns, and calls) is a judge of that pass. A
        judge may end a run on a failed read (raising it, or naming it in a stop) only where a finder of the pass's
        confirmed contradictions has run first; a judge that holds a partial pass, before the pass reads its later
        facts, never may. Covered: every raise, and every call of a function that never returns, in such a judge.
        Not covered: a check that reads one fact alone (the second read of the assets before a revert, which has no
        other fact to hide); a fact's own ordering inside the producer (`snapshot_problems`, `verify_release_assets`,
        and `anonymous_downloads`, which the behavior tests cover); dominance through exceptions, loops, or
        short-circuit operators."""
        self.assertGreaterEqual(len(self.code.judges()), 6, self.code.judges())
        self.assertEqual(self.code.failed_read_violations(), [])

    def test_every_finder_result_decides_the_exits_it_dominates(self):
        """A value-returning finder (`first_contradiction`, `confirmed_contradiction`) is used, not only called: its
        result is kept in a name that is read before it is replaced, and a failed-read exit that it dominates lies in
        an `if` whose test reads that name. Covered: every such finder in a judge of a pass. Not covered: what the
        test computes from the name (a test that reads it and ignores it passes), and paths through loops or
        exceptions."""
        self.assertEqual(self.code.finder_result_violations(), [])

    def test_every_conclusion_in_the_covered_functions_goes_through_the_choke_point(self):
        """In `contain_publication`, `classify_publication`, `return_to_draft`, `withhold_revert`, and publish's first
        pass, nothing emits (a `raise`, or a call of `Stop`, `refuse`, `require`, or a publisher function that calls
        one, directly or through another), no string or module constant names a claim about the release's state or a
        next action for it, and no function or class is defined, except through `conclude` or a site exempt by name
        in `EXEMPT`, each with its reason. A raise that a handler of its own `try` catches, and a call inside a lambda
        handed to `problem_of` or `attempt`, is no emission. The first pass's `require_snapshot` is exempt only after
        its loop of `require_ours` over every record the pass read. The names in `OUTSIDE` (asset-level, tag-level,
        and generic next actions) are exempt and used only outside these functions. Covered: a new emitting site in a
        covered function, directly or through a helper, and the first pass's identity loop moved after its shared
        check. Not covered: which read, kind, or status a site hands `conclude`, and which next action `conclude`
        itself chooses (the behavior tests check those for each site); a claim worded outside `CLAIM`; a call of a
        method or of a value that is not a publisher function by name; and the functions outside the choke point
        (stage, promote, main, and publish after its first pass)."""
        violations, exempt = self.code.choke_point_violations()
        self.assertEqual(violations, [])
        self.assertEqual(exempt, [("classify_publication", "Reconcile the tag"),
                                  ("classify_publication", "problem.next_action"),
                                  ("publish (first pass)", "require_snapshot")])
        self.assertEqual(set(self.code.EXEMPT) | set(self.code.OUTSIDE),
                         {"Reconcile the tag", "problem.next_action", "require_snapshot", "RECONCILE_ASSET",
                          "RESTORE_PROMOTED_TAG", "readback_action"})

    def test_every_identity_result_gates_a_conclusion(self):
        """`conclude` emits a claim only in the body of the `if` whose test is `still_ours` on the read it was given,
        and `require_ours` concludes only in the body of one; in the covered functions every `still_ours` result
        decides whether a conclusion follows (directly in an `if` test, or kept in a name that such a test reads
        before it is replaced); `conclude`, `require_ours`, and `return_to_draft` hold the number of gates `GATES`
        pins, and each covered site the number of `require_ours` calls `IDENTITY_CHECKS` pins. Covered: discarding,
        disabling, or removing any identity result or `require_ours` call there. Not covered: what the test computes
        beyond reading the result, and whether a `require_ours` call is reached (a loop over no records)."""
        self.assertEqual(self.code.gate_violations(), [])

    # The judge factories, each of which refuses a fact: a new factory is added here, with its behavior test.
    JUDGES = {"judge_records", "judge_tag", "judge_one_release", "judge_asset_lists", "judge_uploads"}
    # Where an interruption may be caught, by function: main records it, and the revert concludes on it.
    INTERRUPT_HANDLERS = {"main": 2, "return_to_draft": 4}

    def parents(self):
        """{node: its parent} over the publisher's syntax tree."""
        parents = {}
        for node in ast.walk(self.code.tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        return parents

    # The outcomes a recorded effect other than a sent write may carry: readbacks, and writes not sent.
    UNSENT = {"visible", "present-before-write", "already-published", "withheld", "already-promoted"}

    def suppressions(self):
        """Each use of `suppress` in the publisher: `contextlib.suppress` swallows what it names, with no handler."""
        return [getattr(node, "lineno", None) for node in ast.walk(self.code.tree)
                if "suppress" in (getattr(node, "attr", None), getattr(node, "id", None))
                or (isinstance(node, ast.alias) and "suppress" in (node.name, node.asname))]

    def calls(self, name):
        """Every call in the publisher of the function or method `name`, with the definition holding it."""
        owner = enclosing(self.code.tree)
        return [(node, owner[node]) for node in ast.walk(self.code.tree) if isinstance(node, ast.Call) and (
            getattr(node.func, "id", None) == name or getattr(node.func, "attr", None) == name)]

    def test_every_poll_is_one_readback_that_stops_at_its_judge(self):
        """Polls: `readback` is the only code that waits between reads, its `judge` has no default, and every call of
        `readback` or `resolve` (outside `resolve`'s own) passes a call of a `judge_*` factory, never a lambda, a
        constant, or nothing; the factories are the pinned `JUDGES`, and each refuses a fact (it calls `require`,
        `refuse`, `check_release`, or `require_tag_at_candidate`, or raises). `resolve`, the poll after a write whose
        outcome is unknown, judges the read it returns and fails the run on a refusal before it returns that read, so
        no caller can test what the poll waited for first. Covered: a hand-written poll, a poll without a judge, a
        judge that is not a pinned factory, a factory that refuses nothing, and `resolve` returning a read it has not
        judged or judging it after the return. Not covered: which factory a site needs, which facts a factory refuses,
        and the arguments a site gives it (the behavior tests); and the callers of `readback` itself, whose reads
        the pass's own judges decide (`snapshot_problems`, and in publish the endpoint first, by design)."""
        self.assertEqual([owner for _, owner in self.calls("sleep")], ["readback"])
        readback = self.code.functions["readback"]
        self.assertEqual(([arg.arg for arg in readback.args.args], readback.args.defaults),
                         (["read", "settled", "judge"], []))
        polls = [(call, owner) for call, owner in self.calls("readback") + self.calls("resolve")
                 if isinstance(call.func, ast.Name) and owner != "resolve"]
        self.assertGreaterEqual(len(polls), 8)
        for call, owner in polls:
            judge = call.args[2] if len(call.args) > 2 else next(
                (keyword.value for keyword in call.keywords if keyword.arg == "judge"), None)
            with self.subTest(owner=owner, line=call.lineno):
                assert isinstance(judge, ast.Call), ast.dump(call)
                self.assertIn(getattr(judge.func, "id", ""), self.JUDGES)
        self.assertEqual({name for name in self.code.functions if name.startswith("judge_") and "." not in name},
                         self.JUDGES)
        body = [ast.unparse(statement) for statement in self.code.functions["resolve"].body[1:]]
        judged = next(index for index, line in enumerate(body) if "problem_of(lambda: judge(value))" in line)
        failed = next(index for index, line in enumerate(body) if "raise stop('fail'" in line)
        self.assertEqual((judged + 1, failed, body[-1]), (failed, len(body) - 2, "return value"), body)
        for name in sorted(self.JUDGES):
            refusals = [node for node in ast.walk(self.code.functions[name]) if isinstance(node, ast.Raise) or (
                isinstance(node, ast.Call) and getattr(node.func, "id", None) in (
                    "require", "refuse", "check_release", "require_tag_at_candidate"))]
            with self.subTest(judge=name):
                self.assertTrue(refusals)

    # What each poll reads, and the judges a poll of it may take. A release's records are judged one by one, each
    # by the calls `PER_RECORD` pins, so that the record a poll settles on is judged on its facts and not only by
    # how many there are; the tag by `require_tag_at_candidate`. The asset listings take list judges.
    POLL_READS = {"release": {"judge_records"}, "releases_for_tag": {"judge_records", "judge_one_release"},
                  "tag": {"judge_tag"}, "release_assets": {"judge_uploads", "judge_asset_lists"}}
    PER_RECORD = {"judge_records": {"still_ours", "check_release"}, "judge_one_release": {"check_release"}}

    def test_every_poll_judges_the_facts_of_the_record_it_settles_on(self):
        """Polls, by what they read: every `readback` or `resolve` call reads one of the `POLL_READS` and takes one of
        its judges. Each judge of a release's records calls the `PER_RECORD` checks on each record inside a loop
        over the records (so `judge_one_release` judges the release a lost draft creation takes as its draft, not
        only how many the listing shows); `judge_records(..., facts=False)`, which judges identity alone, is taken
        only by `return_to_draft`, whose caller judges identity alone and ends no run `pass`; `judge_tag` calls
        `require_tag_at_candidate` on the read. The asset listings take list judges: `judge_asset_lists` compares
        the whole list, and `judge_uploads` refuses an unapproved name and a name listed twice (the behavior tests).
        The upload poll is the one settle that may pass over an incomplete (`starter`) read: the upload state is
        what that poll waits for, and the asset that ends up under the name is verified by its bytes, by its caller,
        from the read the poll returned and before any further write (a starter-only poll ends `fail`:
        `test_a_failed_upload_that_leaves_a_starter_asset_fails`). Covered: a judge of a release's records that
        counts them only, a poll that takes a judge of another read, and an identity-only judge outside the revert.
        Not covered: which facts `check_release` judges (the behavior tests)."""
        polls = [(call, owner) for call, owner in self.calls("readback") + self.calls("resolve")
                 if isinstance(call.func, ast.Name) and owner != "resolve"]
        uploads = []
        for call, owner in polls:
            judge = call.args[2] if len(call.args) > 2 else next(
                keyword.value for keyword in call.keywords if keyword.arg == "judge")
            assert isinstance(judge, ast.Call) and isinstance(judge.func, ast.Name), ast.dump(call)
            reads = {node.func.attr for node in ast.walk(call.args[0]) if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Attribute) and node.func.attr in self.POLL_READS}
            with self.subTest(owner=owner, line=call.lineno):
                self.assertEqual(len(reads), 1, ast.unparse(call.args[0]))
                self.assertIn(judge.func.id, self.POLL_READS[reads.pop()])
                facts = next((keyword.value for keyword in judge.keywords if keyword.arg == "facts"), None)
                self.assertTrue(facts is None or owner == "return_to_draft", ast.unparse(judge))
            if judge.func.id == "judge_uploads":
                uploads.append((call, owner))
        for name, checks in self.PER_RECORD.items():
            called = set()
            for loop in (node for node in ast.walk(self.code.functions[name]) if isinstance(node, ast.For)):
                target = getattr(loop.target, "id", None)
                called |= {node.func.id for node in ast.walk(loop) if isinstance(node, ast.Call)
                           and isinstance(node.func, ast.Name) and any(getattr(arg, "id", None) == target
                                                                       for arg in node.args)}
            with self.subTest(judge=name):
                self.assertLessEqual(checks, called)
        tag = self.code.functions["judge_tag"]
        self.assertIn(f"require_tag_at_candidate(manifest, {tag.body[-1].value.args.args[0].arg})",
                      ast.unparse(tag))
        (call, owner), = uploads
        handler = next(node for node in ast.walk(self.code.functions[owner]) if isinstance(node, ast.ExceptHandler)
                       and call in list(ast.walk(node)))
        text = [ast.unparse(statement) for statement in handler.body]
        settled = next(index for index, line in enumerate(text) if "judge_uploads(" in line)
        self.assertTrue(text[settled].startswith("assets = resolve("), text[settled])
        self.assertTrue(text[settled + 1].startswith("visible = [asset for asset in assets "), text[settled + 1])
        self.assertTrue(any("verify_asset(gh, visible[0]" in line for line in text[settled + 2:]))
        self.assertFalse([line for line in text if "upload_asset(" in line or "record.write(" in line])

    def test_every_answer_to_a_release_update_is_judged_as_that_releases_record(self):
        """GitHub answers: every answer to an update sent to a release's own ID goes straight into `answer_record`,
        no name bound from `answer_record` is bound again later in its function, every read of the record is the record
        itself (an argument, or the object of an attribute), and in `publish` the record reaches both judges of the
        publication, `contain_publication` and `classify_publication`. Covered: an answer kept outside `answer_record`,
        one replaced (for example by None) after it, and one swapped for another value where a judge is handed it.
        Not covered: the create and upload answers, whose request names no release, so that an answer with no ID
        stays a lost answer that the readback replaces; what a judge does with the record it is handed, and a value
        computed from the record through a call (the behavior tests)."""
        updates, parents = self.calls("update_release"), self.parents()
        self.assertEqual(sorted(owner for _, owner in updates), ["publish", "return_to_draft"])
        records = {owner: call for call, owner in self.calls("answer_record")}
        for call, owner in updates:
            with self.subTest(owner):
                self.assertIn(owner, records)
                self.assertIs(records[owner].args[0], call)
                function, line = self.code.functions[owner], records[owner].lineno
                bound = {node.id for node in ast.walk(function) if isinstance(node, ast.Name) and isinstance(
                    node.ctx, ast.Store) and node.lineno == line}
                later = [node.id for node in ast.walk(function) if isinstance(node, ast.Name) and isinstance(
                    node.ctx, ast.Store) and node.id in bound and node.lineno > line]
                self.assertTrue(bound)
                self.assertEqual(later, [])
                target = parents[records[owner]].targets[0]
                target = target.elts[0] if isinstance(target, ast.Tuple) else target
                assert isinstance(target, ast.Name), ast.dump(target)
                name = target.id
                reads = [node for node in ast.walk(function) if isinstance(node, ast.Name) and node.id == name
                         and isinstance(node.ctx, ast.Load)]
                self.assertTrue(reads)
                self.assertEqual([ast.unparse(parents[node]) for node in reads if not (
                    isinstance(parents[node], ast.Call) and node in parents[node].args
                    or isinstance(parents[node], ast.Attribute))], [])
                if owner == "publish":
                    judges = [call for call in ast.walk(function) if isinstance(call, ast.Call) and getattr(
                        call.func, "id", None) in ("contain_publication", "classify_publication")]
                    self.assertEqual(sorted(call.func.id for call in judges),  # type: ignore[attr-defined]
                                     ["classify_publication", "contain_publication"])
                    for call in judges:
                        self.assertIn(name, [getattr(arg, "id", None) for arg in call.args])

    def test_the_signal_boundary_is_the_one_place_a_signal_raises(self):
        """Signal boundary: every handler is installed in `main`, which installs the run's `Boundary`; only
        `Boundary.__call__` and `Boundary.check` raise `KeyboardInterrupt` or `Interrupted`, built in
        `Boundary.exception`; an interruption is caught only where `INTERRUPT_HANDLERS` pins it, and nothing uses
        `suppress`; `Record.write` checks the boundary before it records any write, and `readback` before each wait; no
        effect outside `Record.write` carries an outcome outside `UNSENT`; and `finish` reads the boundary's sticky
        signal. Covered: another handler, another raise of a signal's exception, another catch of one or a `suppress`
        (which could swallow it), a write sent, recorded around `Record.write`, or a poll's wait made without the check,
        and an outcome decided without the flag. Not covered: where `main` decides (a behavior test delivers a signal
        there), a swallow outside the publisher's own code (a finalizer or a library callback, which the sticky flag
        covers), and a broad handler written as a tuple held in a name."""
        installs = self.calls("signal")
        self.assertEqual({owner for _, owner in installs}, {"main"})
        self.assertIn("boundary", [ast.unparse(call.args[1]) for call, _ in installs if len(call.args) > 1])
        owner = enclosing(self.code.tree)
        built = {owner[node] for node in ast.walk(self.code.tree) if isinstance(node, ast.Call)
                 and getattr(node.func, "id", None) in ("KeyboardInterrupt", "Interrupted")}
        self.assertEqual(built, {"Boundary.exception"})
        raisers = {owner[node] for node in ast.walk(self.code.tree) if isinstance(node, ast.Raise) and node.exc
                   is not None and re.search(r"\b(KeyboardInterrupt|Interrupted)\b|\.exception\(\)",
                                             ast.unparse(node.exc))}
        self.assertEqual(raisers, {"Boundary.__call__", "Boundary.check"})
        catches = {}
        for node in ast.walk(self.code.tree):
            if isinstance(node, ast.ExceptHandler) and (node.type is None or re.search(
                    r"\b(KeyboardInterrupt|Interrupted|BaseException)\b", ast.unparse(node.type))):
                catches[owner[node]] = catches.get(owner[node], 0) + 1
        self.assertEqual(catches, self.INTERRUPT_HANDLERS)
        write = self.code.tree.body[next(index for index, node in enumerate(self.code.tree.body) if isinstance(
            node, ast.ClassDef) and node.name == "Record")]
        method = next(node for node in write.body if isinstance(node, ast.FunctionDef) and node.name == "write")
        first = method.body[1] if isinstance(method.body[0], ast.Expr) and isinstance(
            method.body[0].value, ast.Constant) else method.body[0]
        self.assertEqual(ast.unparse(first), "self.boundary.check()")
        wait = [ast.unparse(statement) for statement in ast.walk(self.code.functions["readback"])
                if isinstance(statement, ast.For)][0]
        self.assertIn("check_boundary()\n    time.sleep(READBACK_DELAY)", wait)
        self.assertIn("status == 'pass' and record.boundary.signum is not None",
                      ast.unparse(self.code.functions["finish"]))
        self.assertEqual(self.suppressions(), [])
        sent = [(owner, ast.unparse(call)) for call, owner in self.calls("effect") if owner != "Record.write" and not (
            any(keyword.arg == "outcome" and isinstance(keyword.value, ast.Constant) and keyword.value.value
                in self.UNSENT for keyword in call.keywords))]
        self.assertEqual(sent, [])

    def test_every_receipt_identity_an_operation_reads_is_validated_at_load(self):
        """`check`: operations read receipt identities only through `receipt_identities`, and every field they read
        there has a corruption in `IDENTITY_CORRUPTIONS` that `check` refuses (a behavior test runs each). A receipted
        asset's fields that `unreceipted` compares with the release are one table, `RECEIPT_ASSET_FIELDS`, which
        `require_identities` validates too, and each has a corruption in `ASSET_CORRUPTIONS`. Covered: a field read
        without validation, a read of a receipt outside `receipt_identities`, and an asset field compared but not
        validated. Not covered: a field read through a non-constant key, which the check rejects as a use it cannot
        follow, and what each entry of the table accepts (the behavior test)."""
        owner, parents = enclosing(self.code.tree), {}
        for node in ast.walk(self.code.tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        direct = [owner[node] for node in ast.walk(self.code.tree) if isinstance(node, ast.Attribute)
                  and node.attr == "receipts" and ast.unparse(node.value) == "ctx"]
        self.assertEqual(direct, ["receipt_identities"])
        fields, uses = set(), []
        for call, where in self.calls("receipt_identities"):
            kind, parent = getattr(call.args[1], "value", None), parents[call]
            if isinstance(parent, ast.Subscript):
                fields.add((kind, getattr(parent.slice, "value", None)))
                continue
            self.assertIsInstance(parent, ast.Assign)
            name = parent.targets[0].id
            for node in ast.walk(self.code.functions[where]):
                if isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load):
                    use = parents[node]
                    if isinstance(use, ast.Subscript) and isinstance(use.slice, ast.Constant):
                        fields.add((kind, use.slice.value))
                    elif isinstance(use, ast.Attribute) and use.attr == "get" and isinstance(
                            parents[use], ast.Call) and isinstance(parents[use].args[0], ast.Constant):
                        fields.add((kind, parents[use].args[0].value))
                    else:
                        uses.append(ast.unparse(use))
        self.assertEqual(uses, [])
        self.assertEqual(fields, set(IDENTITY_CORRUPTIONS))
        # A receipted asset's fields: the ones `unreceipted` compares are the ones `require_identities` validates.
        publisher = load_module(ROOT / ".agents/fork-release/publish.py", "asset_fields_publisher")
        self.assertEqual(set(ASSET_CORRUPTIONS), set(publisher.RECEIPT_ASSET_FIELDS))
        for name in ("unreceipted", "require_identities"):
            with self.subTest(name):
                self.assertIn("RECEIPT_ASSET_FIELDS", ast.unparse(self.code.functions[name]))
        self.assertNotIn("'size'", ast.unparse(self.code.functions["unreceipted"]))

    def test_every_upload_is_gated_on_the_uploads_whose_outcome_is_unknown(self):
        """Uploads: every `upload_asset` call lies in a loop whose body calls `judge_uploads` earlier, on the listing
        read before it, every handler of a `try` around that gate ends by raising, and nothing uses `suppress`, so that
        no upload follows an uncertain upload whose asset is listed twice. Covered: an upload sent without the gate, the
        gate moved after it, and its refusal swallowed by a handler or a `suppress`. Not covered: which names and
        listing the gate is given (the behavior test)."""
        parents = self.parents()
        uploads = [call for call, _ in self.calls("upload_asset") if isinstance(call.func, ast.Attribute)]
        self.assertTrue(uploads)
        for call in uploads:
            loop = parents[call]
            while not isinstance(loop, (ast.For, ast.While, ast.Module)):
                loop = parents[loop]
            gates = [node for node in ast.walk(loop) if isinstance(node, ast.Call) and isinstance(node.func, ast.Call)
                     and getattr(node.func.func, "id", None) == "judge_uploads" and node.lineno < call.lineno]
            with self.subTest(line=call.lineno):
                self.assertIsInstance(loop, ast.For)
                self.assertTrue(gates)
                for gate in gates:
                    node = gate
                    while node is not loop:
                        node, child = parents[node], node
                        if isinstance(node, ast.Try) and child in node.body:
                            self.assertTrue(node.handlers)
                            self.assertEqual([ast.unparse(handler) for handler in node.handlers
                                              if not isinstance(handler.body[-1], ast.Raise)], [])
        self.assertEqual(self.suppressions(), [])


class PublishTest(PublisherCase):
    def setUp(self):
        super().setUp()
        receipt, _ = self.stage()
        self.release_id = receipt["identities"]["release_id"]
        self.draft = self.save(receipt, "draft.json")

    def publish(self, expect=0, receipts=None):
        return self.operation("publish", receipts=receipts or self.publish_receipts(self.draft), expect=expect)

    def promote_accepts(self, publication):
        """The publication receipt is the one promotion takes: `check` validates it."""
        paths = [self.save(publication, "publication.json"), self.receipt("public-download"),
                 self.receipt("route", route="account_zip"), self.receipt("route", route="catalog")]
        status, _, stderr = self.run_cli("check", "--operation", "promote", *self.common()[6:],
                                         *sum((["--receipt", path] for path in paths), []))
        self.assertEqual(status, 0, stderr)

    def answered(self, fields, expect):
        """Publish with GitHub's answer to the publication update showing `fields` over the release it stored."""
        original = self.publisher.GitHub.update_release

        def answer(instance, released, payload):
            stored = original(instance, released, payload)
            return {key: value for key, value in stored.items() if key != "id"} | fields
        with unittest.mock.patch.object(self.publisher.GitHub, "update_release", answer):
            return self.publish(expect=expect)

    def test_plain_http_carries_only_the_placeholder_token_whatever_github_token_holds(self):
        # The stub accepts only the placeholder. With another token exported, a whole stage and publish still pass,
        # and every authorization the stub receives is the placeholder: the exported value is never sent in clear.
        other = "another-token-value"
        self.reset()
        self.stub.authorizations.clear()
        with unittest.mock.patch.dict(os.environ, {"GITHUB_TOKEN": other}):
            staged, _ = self.stage()
            self.draft = self.save(staged, "draft.json")
            self.assertEqual(self.publish()[0]["status"], "pass")
        sent = [header for header in self.stub.authorizations if header is not None]
        self.assertTrue(sent)
        self.assertEqual(set(sent), {f"Bearer {self.publisher.PLACEHOLDER_TOKEN}"})
        self.assertEqual(self.publisher.PLACEHOLDER_TOKEN, TOKEN)
        self.assertNotIn(other, repr(self.stub.authorizations))

    def test_every_escalation_reads_the_release_by_its_recorded_id(self):
        # `observe` lists only the releases that name the manifest's tag, so a retagged or missing record is read by
        # the release ID this run recorded, with a read-only lookup; visibility is left alone.
        names = ["UNREAD_ESCALATION"] + [name for name in dir(self.publisher) if name.endswith("_MOVED")]
        self.assertGreaterEqual(len(names), 8)
        for name in names:
            with self.subTest(name):
                text = getattr(self.publisher, name)
                self.assertIn("Read it back by the release ID this run recorded, with a read-only authenticated "
                              "lookup such as `gh api repos/<owner>/<repo>/releases/<release-id>` (`observe` lists "
                              "only the releases that name the manifest's tag); do not change its visibility, and "
                              "escalate for a recorded maintainer decision.", text)
                self.assertNotIn("Read it back with `observe`", text)

    def test_an_answer_naming_another_release_fails_publication(self):
        receipt, _ = self.answered({"id": self.release_id + 1}, expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(self.effects(receipt)[0], ("publish", "applied"))
        self.assertEqual(receipt["observations"]["result"], "after publication, GitHub's answer to the update: "
                         f"release {self.release_id}'s record names another release ID")
        self.assertEqual(receipt["next_action"], self.publisher.PUBLISH_ANSWER_MOVED)

    def test_an_answer_with_no_release_id_leaves_the_write_unknown(self):
        for label, fields in (("missing", {}), ("null", {"id": None}), ("zero", {"id": 0}), ("text", {"id": "101"})):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.calls.clear()
                receipt, _ = self.answered(fields, expect=0)
                self.assertEqual(self.effects(receipt), [("publish", "unknown")])
                self.assertEqual(self.stub.count("publish"), 1)  # never resent
                self.assertEqual(receipt["status"], "pass")  # the readback verified the publication

    def test_an_answer_with_no_release_id_is_judged_like_a_read(self):
        # An answer to the update sent to this release's ID that names no release ID does not acknowledge the write,
        # but it answers for no other release: its asset list is judged as a read's. One that lists an asset the
        # draft receipt does not record ends the run unknown with no revert, as the same answer with its ID does.
        original = self.publisher.GitHub.update_release
        for label, keep, outcome in (("no ID", False, "unknown"), ("its ID", True, "applied")):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")

                def answer(instance, released, payload, keep=keep):
                    stored = original(instance, released, payload)
                    if payload.get("draft") is not False:
                        return stored
                    return {key: value for key, value in stored.items() if keep or key != "id"} | {
                        "assets": stored["assets"] + [dict(self.EXTRA)]}
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", answer):
                    receipt, stderr = self.publish(expect=4)
                self.assertEqual(self.effects(receipt), [("publish", outcome), ("revert-to-draft", "withheld")])
                self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_BEFORE_REVERT)
                self.assertIn("GitHub's answer to the update shows assets that differ from the draft receipt", stderr)
                self.assertEqual(self.stub.count("unpublish"), 0)

    def test_an_answer_with_no_release_id_that_contradicts_a_fact_ends_unknown(self):
        # Every other fact of an answer that names no release ID is judged as a read's: one with no asset list, one
        # that shows another tag or target, and one that shows a prerelease or a draft each end the run unknown
        # (the write is not acknowledged), where today's readback alone would pass it.
        original = self.publisher.GitHub.update_release
        cases = (("no asset list", lambda stored: {k: v for k, v in stored.items() if k != "assets"},
                  "shows no complete asset list", self.publisher.CONFIRM_BEFORE_REVERT),
                 ("another tag", lambda stored: stored | {"tag_name": "v0.0.0"}, "names another tag",
                  self.publisher.PUBLISH_ANSWER_MOVED),
                 ("another target", lambda stored: stored | {"target_commitish": "0" * 39 + "1"},
                  "targets another commit", self.publisher.PUBLISH_ANSWER_MOVED),
                 ("a prerelease", lambda stored: stored | {"prerelease": True}, "is a prerelease",
                  "Reconcile the published release by hand; promotion is withheld."),
                 ("a draft", lambda stored: stored | {"draft": True}, "is still a draft",
                  "Reconcile the published release by hand; promotion is withheld."))
        for label, edit, message, action in cases:
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")

                def answer(instance, released, payload, edit=edit):
                    stored = original(instance, released, payload)
                    if payload.get("draft") is not False:
                        return stored
                    return edit({key: value for key, value in stored.items() if key != "id"})
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", answer):
                    receipt, stderr = self.publish(expect=4)
                self.assertEqual(self.effects(receipt)[0], ("publish", "unknown"))
                self.assertEqual(receipt["next_action"], action)
                self.assertIn(message, stderr)
                self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_contradiction_in_the_wait_for_the_answers_asset_list_withholds_the_revert(self):
        # GitHub's answer lists an asset the draft receipt does not record, and the run waits for the asset listing
        # to show the answer's list. A read in that wait that shows neither the answer's list nor the receipt's ends
        # the wait, and the reads then disagree three ways: no one read decides, so no revert is sent.
        self.stub.before["publish"] = lambda stub: stub.add_asset(self.release_id, "unapproved.bin", b"x")
        listing, seen = self.publisher.GitHub.release_assets, []

        def third(instance, released):
            assets = listing(instance, released)
            if "publish" in self.stub.calls and not seen:
                seen.append(True)
                return assets + [dict(self.EXTRA, id=999998, name="another.bin")]
            return assets
        with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", third):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
        self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_BEFORE_REVERT)
        self.assertIn("shows neither GitHub's answer's asset list nor the draft receipt's", stderr)
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertIs(self.stub.releases[self.release_id]["draft"], False)

    def test_a_lost_answer_with_no_release_id_still_returns_a_changed_release_to_draft(self):
        # The ID decides only whether the write is acknowledged: an answer that names none is no record of another
        # release, so it withholds no revert, and the same change on two reads returns the release to draft.
        with self.changes_assets_on_publication({"id": None}):
            receipt, _ = self.publish(expect=3)
        self.assertEqual((receipt["status"], self.effects(receipt)),
                         ("fail", [("publish", "unknown"), ("revert-to-draft", "applied")]))
        self.assertIn("GitHub did not acknowledge this run's request to publish the release", receipt["next_action"])

    def omit_from_listing_after_publication(self, every):
        """Serve the releases listing without the release after the publication write: on its first read only, or on
        every read."""
        original, served = self.publisher.GitHub.releases_for_tag, []

        def listing(instance, tag):
            if "publish" in self.stub.calls and (every or not served):
                served.append(True)
                return []
            return original(instance, tag)
        return served, unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", listing)

    def test_a_listing_that_leaves_the_release_out_once_after_publication_is_lag_the_poll_waits_out(self):
        # GitHub acknowledges the publication. The first listing read after it shows no release for the tag, and
        # every later read lists it published: absence neither settles the poll nor stops it, so the poll reads on,
        # and the run passes with only the publication written.
        served, patch = self.omit_from_listing_after_publication(every=False)
        with patch:
            receipt, _ = self.publish()
        self.assertEqual(served, [True])
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_listing_that_leaves_the_release_out_on_every_read_after_publication_fails(self):
        # GitHub acknowledges the publication, and no listing read after it shows the release: the poll runs out on
        # the read that leaves it out, and the final pass refuses that read. Only the publication is written.
        served, patch = self.omit_from_listing_after_publication(every=True)
        with patch:
            receipt, stderr = self.publish(expect=3)
        self.assertGreater(len(served), 1)
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertRegex(stderr, rf"are \[\], not exactly the receipted {self.release_id}")

    def test_the_advice_to_confirm_before_a_revert_follows_the_state_the_release_reads_in(self):
        # The withheld-revert advice promises a rerun without a write only for a release that reads as published at
        # both records. GitHub answers the publication with another asset list while another writer returns the
        # release to draft at once: the run withholds the revert, and the release reads as a draft with the
        # receipted assets. Followed for a draft, the advice is the returned-draft rule: with the tag recorded in the
        # draft receipt, publishing again on the same receipts writes the publication and passes; without it, that
        # rerun refuses with no write, and the next step is to stage again and requalify.
        action = self.publisher.CONFIRM_BEFORE_REVERT
        self.assertIn("If they match and it reads as published at both its own endpoint and the releases listing, "
                      "dispatch publish again: it verifies the publication without a write.", action)
        self.assertIn("If they match and it reads as a draft, it was returned to draft: publish again on the same "
                      "receipts only if the draft receipt recorded the tag, and otherwise stage again and requalify",
                      action)
        self.assertIsNone(self.publisher.unsafe_reason(action))
        for tagged in (True, False):
            with self.subTest(tagged=tagged):
                self.reset()
                if tagged:
                    self.stub.tags[TAG] = {"sha": self.fixture.candidate, "type": "commit"}
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                original, release_id = self.stub.apply, self.release_id

                def apply(operation, effect, original=original, release_id=release_id):
                    result = original(operation, effect)
                    if operation != "publish":
                        return result
                    self.stub.releases[release_id]["draft"] = True  # another writer returns it to draft at once
                    body = copy.deepcopy(result[1])
                    body["assets"] = body["assets"][1:]  # GitHub's answer shows another asset list
                    return (result[0], body, *result[2:])
                with unittest.mock.patch.object(self.stub, "apply", apply):
                    receipt, _ = self.publish(expect=4)
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
                self.assertEqual(receipt["next_action"], action)
                self.assertIs(self.stub.releases[self.release_id]["draft"], True)
                before = self.stub.count("publish")
                receipt, stderr = self.publish(expect=0 if tagged else 2)
                if tagged:
                    self.assertEqual(self.effects(receipt), [("publish", "applied")])
                    self.assertEqual(self.stub.count("publish"), before + 1)
                else:
                    self.assertEqual((receipt["status"], self.effects(receipt)), ("refused", []))
                    self.assertEqual(self.stub.count("publish"), before)
                    self.assertIn("the draft receipt records no tag", stderr)

    def test_a_publication_poll_stops_at_a_prerelease_read(self):
        # Each publication poll waits for the release's state, and stops at the first read that shows any other fact
        # its judge refuses: a read that shows the release as a prerelease, still a draft, is not replaced by a
        # later read that shows it published and not a prerelease.
        # At the endpoint the draft read decides first (unknown); in the listing, the state that disagrees (fail).
        for method, expect in (("release", 4), ("releases_for_tag", 3)):
            with self.subTest(method):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                original, seen = getattr(self.publisher.GitHub, method), []

                def read(instance, key, original=original, seen=seen):
                    value = original(instance, key)
                    if "publish" not in self.stub.calls or seen:
                        return value
                    seen.append(True)
                    marked = {"draft": True, "prerelease": True}
                    if isinstance(value, list):
                        return [record | marked if record.get("id") == self.release_id else record
                                for record in value]
                    return value | marked
                with unittest.mock.patch.object(self.publisher.GitHub, method, read):
                    receipt, _ = self.publish(expect=expect)
                self.assertNotEqual(receipt["status"], "pass")
                self.assertEqual(self.effects(receipt), [("publish", "applied")])
                self.assertEqual(self.stub.count("publish"), 1)

    def test_a_second_signal_while_the_outcome_is_recorded_still_writes_the_receipt(self):
        # A first signal interrupts the handler that records a stop; a second arrives in the handler that records the
        # interruption. The boundary raises once per run, so `finish` runs and the receipt is written.
        source = Path(self.fixture.publisher_path).read_text().splitlines()
        marker = "# An interruption while one of the handlers above recorded the outcome"
        outer = next(number for number, line in enumerate(source, 1) if marker in line) + 1
        self.assertEqual(source[outer - 1].strip(), "interrupted = True")
        publisher, delivered = self.publisher, []

        class Interrupting(publisher.Stop):
            @property
            def status(self):  # reading it in main's `except Stop` handler is interrupted by a first signal
                os.kill(os.getpid(), signal.SIGTERM)
                return "refused"

            @status.setter
            def status(self, value):
                pass

        def prepare(*_args, **_kwargs):
            raise Interrupting("refused", "fixture", None)

        def local(frame, event, arg):
            if event == "line" and frame.f_lineno == outer and not delivered:
                delivered.append(outer)
                os.kill(os.getpid(), signal.SIGINT)
            return local
        code = publisher.main.__code__
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in saved.items()])
        with unittest.mock.patch.object(publisher, "prepare", prepare):
            previous = sys.gettrace()  # a caller's tracer (coverage, a debugger) is restored, not cleared
            sys.settrace(lambda frame, event, arg: local if frame.f_code is code else None)
            try:
                receipt, _ = self.publish(expect=2)
            except (KeyboardInterrupt, publisher.Interrupted) as error:
                self.fail(f"{type(error).__name__} escaped main, and no receipt was written")
            finally:
                sys.settrace(previous)
        self.assertEqual(delivered, [outer])
        self.assertEqual(receipt["status"], "refused")
        self.assertEqual(receipt["observations"]["result"], "the run was interrupted before any write")

    def test_the_signal_boundary_raises_once_and_never_after_the_outcome_is_decided(self):
        # The first signal is sticky: it stays recorded after its one raise, a second signal neither raises nor
        # replaces it, and every check before a write raises it again until the outcome is decided.
        boundary = self.publisher.Boundary()
        with self.assertRaises(KeyboardInterrupt):
            boundary(signal.SIGINT, None)
        self.assertIsNone(boundary(signal.SIGTERM, None))
        self.assertIsNone(boundary(signal.SIGINT, None))
        self.assertEqual(boundary.signum, signal.SIGINT)
        with self.assertRaises(KeyboardInterrupt):
            boundary.check()
        boundary.decide()
        self.assertIsNone(boundary.check())
        decided = self.publisher.Boundary()
        decided.decide()
        self.assertIsNone(decided(signal.SIGTERM, None))
        self.assertIsNone(decided.signum)

    def test_a_swallowed_signal_ends_the_run_interrupted_and_sends_no_further_write(self):
        # A finalizer swallows the exception the first signal raises, and a second signal follows. The first signal
        # stays recorded: no write is sent after it, the run never ends pass, and the second signal changes nothing.
        # One swallowed after the publication write is recorded, before its request is handed to the HTTP client,
        # still stops it: zero requests, the write recorded `sent`. One after the request is handed over is in
        # flight: the write applies.
        class Finalized:
            def __del__(self):
                signal.raise_signal(signal.SIGINT)  # the handler runs here, and the finalizer swallows its exception
                sum(range(10))

        def swallow_then_cancel():
            Finalized()
            signal.raise_signal(signal.SIGTERM)
            sum(range(10))
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in saved.items()])
        tag, update, send = self.publisher.GitHub.tag, self.publisher.GitHub.update_release, self.publisher.GitHub._send
        for label, method, expect, result, sent in (
                ("before the publication write", "tag", 2, "the run was interrupted before any write", None),
                ("after the write is recorded, before its request", "update_release", 4,
                 "the run was interrupted after a write was sent", ("sent", 0)),
                ("with the publication request in flight", "_send", 4, "the run was interrupted after a write was "
                 "sent", ("applied", 1))):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                calls = []

                def reading(instance, name, calls=calls):
                    calls.append(name)
                    if len(calls) == 2:  # the last read before the publication write
                        swallow_then_cancel()
                    return tag(instance, name)

                def publishing(instance, released, payload):
                    if payload.get("draft") is False:
                        swallow_then_cancel()
                    return update(instance, released, payload)

                def in_flight(instance, method, url, *rest):
                    answer = send(instance, method, url, *rest)  # the stub has applied the write
                    if method == "PATCH":
                        swallow_then_cancel()
                    return answer
                patch = {"tag": reading, "update_release": publishing, "_send": in_flight}[method]
                with unittest.mock.patch.object(self.publisher.GitHub, method, patch):
                    receipt, _ = self.publish(expect=expect)
                self.assertEqual(receipt["observations"]["result"], result)
                self.assertEqual(self.stub.count("publish"), 0 if sent is None else sent[1])
                self.assertEqual(self.effects(receipt), [] if sent is None else [("publish", sent[0])])

    def test_only_a_client_error_shows_a_write_rejected(self):
        # GitHub applies the write in full, then answers a 303 or a 2xx other than the expected one (201 for a POST,
        # 200 for a PATCH). Only a 4xx other than 408 or 429 shows a write rejected: each of these answers leaves the
        # write unknown, it is not sent again, and the readback decides, as it does after a lost answer.
        def changed_digest(stub):
            asset_id = stub.releases[self.release_id]["assets"][0]
            stub.assets[asset_id].update(digest="sha256:" + "0" * 64)
        for write, target, codes in (("draft creation", "create", (200, 303)), ("upload", "upload:", (200, 303)),
                                     ("publication", "publish", (202, 303)), ("revert", "unpublish", (202, 303))):
            for code in codes:
                with self.subTest(write=write, status=code):
                    self.reset()
                    apply, answered = self.stub.apply, []

                    def answering(operation, effect, target=target, code=code, apply=apply, answered=answered):
                        result = apply(operation, effect)
                        if operation.startswith(target) and not answered and isinstance(result, tuple):
                            answered.append(operation)
                            return (code, *result[1:])
                        return result
                    with unittest.mock.patch.object(self.stub, "apply", answering):
                        if target in ("create", "upload:"):
                            receipt, _ = self.stage()
                            self.assertIn((write.replace("draft creation", "create-draft"), "unknown"),
                                          self.effects(receipt))
                            self.assertIn(("create-draft-readback" if target == "create" else "upload-readback",
                                           "visible"), self.effects(receipt))
                        else:
                            staged, _ = self.stage()
                            self.release_id = staged["identities"]["release_id"]
                            self.draft = self.save(staged, "draft.json")
                            if target == "unpublish":
                                self.stub.before["publish"] = changed_digest
                            receipt, _ = self.publish(expect=4 if target == "unpublish" else 0)
                            self.assertEqual(self.effects(receipt), [("publish", "unknown")] if target == "publish"
                                             else [("publish", "applied"), ("revert-to-draft", "unknown"),
                                                   ("revert-to-draft-readback", "visible")])
                            self.assertIs(self.stub.releases[self.release_id]["draft"], target == "unpublish")
                    self.assertEqual(answered and self.stub.calls.count(answered[0]), 1)  # sent once, never again
                    self.assertNotIn("rejected", [outcome for _, outcome in self.effects(receipt)])

    def test_a_signal_as_the_outcome_is_decided_changes_nothing(self):
        # A signal delivered at the first line after main's interruption boundary finds the outcome decided, by the
        # boundary's close inside it: the run passes as it would have, with its receipt.
        source = Path(self.fixture.publisher_path).read_text().splitlines()
        marker = "# From here until the receipt is written and reported"
        start = next(index for index, line in enumerate(source) if marker in line)
        after = next(index + 1 for index in range(start, len(source))
                     if source[index].strip() and not source[index].strip().startswith("#"))
        self.assertEqual(source[after - 1].strip(), "boundary.decide()")
        publisher, delivered = self.publisher, []

        def local(frame, event, arg):
            if event == "line" and frame.f_lineno == after and not delivered:
                delivered.append(after)
                os.kill(os.getpid(), signal.SIGINT)
            return local
        code = publisher.main.__code__
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in saved.items()])
        previous = sys.gettrace()  # a caller's tracer (coverage, a debugger) is restored, not cleared
        sys.settrace(lambda frame, event, arg: local if frame.f_code is code else None)
        try:
            receipt, _ = self.publish()
        except (KeyboardInterrupt, publisher.Interrupted) as error:
            self.fail(f"{type(error).__name__} escaped main, and no receipt was written")
        finally:
            sys.settrace(previous)
        self.assertEqual(delivered, [after])
        self.assertEqual(receipt["status"], "pass")

    def test_a_stale_asset_read_after_publication_sends_no_revert(self):
        # The first asset listing after publication omits an asset that the release still holds. A second read before
        # the revert agrees with the draft receipt, so no revert is sent and the run ends unknown.
        update, listing, published = self.publisher.GitHub.update_release, self.publisher.GitHub.release_assets, []

        def publishing(instance, released, payload):
            if payload.get("draft") is False:
                published.append(True)
            return update(instance, released, payload)

        def stale_once(instance, released):
            assets = listing(instance, released)
            if published == [True]:
                published.append("stale")
                return assets[1:]
            return assets
        with unittest.mock.patch.object(self.publisher.GitHub, "update_release", publishing), \
                unittest.mock.patch.object(self.publisher.GitHub, "release_assets", stale_once):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
        self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_BEFORE_REVERT)
        self.assertIn("a second read of its assets matches the draft receipt, so the publisher sent no revert", stderr)
        self.assertIs(self.stub.releases[self.release_id]["draft"], False)

    def test_a_failed_second_asset_read_before_the_revert_withholds_it(self):
        # The assets change after publication, and the second read of the assets before the revert fails: with the
        # change unconfirmed, no revert is sent.
        update, listing, published = self.publisher.GitHub.update_release, self.publisher.GitHub.release_assets, []

        def publishing(instance, released, payload):
            answer = update(instance, released, payload)
            if payload.get("draft") is False:
                published.append("published")
                asset = self.stub.releases[released]["assets"][0]
                self.stub.assets[asset].update({"data": b"changed", "digest": None})
            return answer

        def failing_second(instance, released):
            if published:
                published.append("listed")
                if len(published) == 3:  # the pass's listing, then the second read before the revert
                    raise self.publisher.ApiError("GET", f"releases/{released}/assets", 503)
            return listing(instance, released)
        with unittest.mock.patch.object(self.publisher.GitHub, "update_release", publishing), \
                unittest.mock.patch.object(self.publisher.GitHub, "release_assets", failing_second):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
        self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_BEFORE_REVERT)
        self.assertIn("reading its assets again before the revert failed", stderr)

    def changes_assets_on_publication(self, answer_fields=None):
        """Patch the publication update so that it changes the first asset's bytes, and, given `answer_fields`, so
        that GitHub's answer shows them over the release it stored."""
        update = self.publisher.GitHub.update_release

        def publishing(instance, released, payload):
            stored = update(instance, released, payload)
            if payload.get("draft") is not False:
                return stored
            asset = self.stub.releases[released]["assets"][0]
            self.stub.assets[asset].update({"data": b"changed", "digest": None})
            return stored if answer_fields is None else stored | answer_fields
        return unittest.mock.patch.object(self.publisher.GitHub, "update_release", publishing)

    def test_a_changed_release_whose_publication_answer_names_another_release_gets_no_revert(self):
        # GitHub's answer to the update names another release, and both reads of the assets confirm a change: the
        # read just before the revert still shows this run's release, but the answer may show the record serving
        # another one, so no revert is sent.
        with self.changes_assets_on_publication({"id": self.release_id + 1}):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(receipt["next_action"], self.publisher.PUBLISH_ANSWER_MOVED)
        self.assertIn("a record of it this run read no longer shows this run's publication, so the publisher sent no "
                      f"revert: release {self.release_id}'s record names another release ID", stderr)
        self.assertIs(self.stub.releases[self.release_id]["draft"], False)

    def test_a_publication_answer_naming_another_release_escalates_whatever_assets_it_shows(self):
        # GitHub's answer to the update names another release ID while the run's own reads of the assets agree with
        # the draft receipt. An answer that names another release gets the identity escalation, `fail`, whether its
        # asset list differs from the draft receipt's or not (the control): compare-and-retry is only for an answer
        # that is this release. No revert is sent, and nothing is resent.
        update = self.publisher.GitHub.update_release
        for label, extra in (("other assets", True), ("the receipted assets", False)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, f"d-{extra}.json")

                def answer(instance, released, payload, extra=extra):
                    stored = update(instance, released, payload)
                    if payload.get("draft") is not False:
                        return stored
                    assets = list(stored.get("assets") or []) + ([dict(self.EXTRA)] if extra else [])
                    return dict(stored, id=self.release_id + 1, assets=assets)
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", answer):
                    receipt, stderr = self.publish(expect=3)
                self.assertEqual((receipt["status"], self.effects(receipt)), ("fail", [("publish", "applied")]))
                self.assertEqual(receipt["next_action"], self.publisher.PUBLISH_ANSWER_MOVED)
                self.assertIn(f"release {self.release_id}'s record names another release ID", stderr)
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.stub.count("publish"), 1)

    def test_only_a_field_the_publication_answer_carries_decides_between_escalation_and_compare(self):
        # GitHub's answer to the update shows an asset list that differs from the draft receipt while the run's own
        # reads of the assets agree with it. An answer with no release ID that carries another tag or target gets the
        # identity escalation, `unknown`, as an acknowledged one does; an acknowledged answer that omits its tag, or
        # shows it as null, shows no other release, so it keeps compare-and-retry. No revert is sent, and nothing is
        # resent.
        update, gone = self.publisher.GitHub.update_release, object()
        moved, compare = self.publisher.PUBLISH_ANSWER_MOVED, self.publisher.CONFIRM_BEFORE_REVERT
        cases = (("no release ID, another tag", {"id": None, "tag_name": "v0.0.0-other"}, moved, " names another tag"),
                 ("no release ID, another target", {"id": None, "target_commitish": "e" * 40}, moved,
                  " targets another commit than the candidate"),
                 ("this release ID, no tag", {"tag_name": gone}, compare,
                  "shows assets that differ from the draft receipt"),
                 ("this release ID, a null tag", {"tag_name": None}, compare,
                  "shows assets that differ from the draft receipt"))
        for index, (label, fields, action, message) in enumerate(cases):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, f"d-{index}.json")

                def answer(instance, released, payload, fields=fields):
                    stored = update(instance, released, payload)
                    if payload.get("draft") is not False:
                        return stored
                    edited = dict(stored, assets=list(stored.get("assets") or []) + [dict(self.EXTRA)]) | fields
                    return {key: value for key, value in edited.items() if value is not gone}
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", answer):
                    receipt, stderr = self.publish(expect=4)
                self.assertEqual((receipt["status"], receipt["next_action"]), ("unknown", action))
                self.assertIn(message, stderr)
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.stub.count("publish"), 1)

    def test_a_changed_release_whose_pass_read_shows_another_tag_gets_no_revert(self):
        # The pass's read of the release's own endpoint shows another tag, and both reads of the assets confirm a
        # change; the read just before the revert shows this run's release again (the edit was undone, or that read
        # lags). The pass's read may show the record serving another release, so no revert is sent.
        original, reads = self.publisher.GitHub.release, []

        def retagged_once(instance, key):
            value = original(instance, key)
            if "publish" in self.stub.calls and value is not None:
                reads.append(key)
                if len(reads) == 1:
                    return value | {"tag_name": "v0.0.0"}
            return value
        with self.changes_assets_on_publication(), \
                unittest.mock.patch.object(self.publisher.GitHub, "release", retagged_once):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(receipt["next_action"], self.publisher.PUBLISH_READBACK_MOVED)
        self.assertIn(f"so the publisher sent no revert: release {self.release_id} names another tag", stderr)
        self.assertEqual(len(reads), 1)  # no record is read again for the gate
        self.assertIs(self.stub.releases[self.release_id]["draft"], False)

    MOVES = (("another target", {"target_commitish": "e" * 40}, " targets another commit than the candidate"),
             ("another tag", {"tag_name": "v9.9.9"}, " names another tag"),
             ("another ID", {"id": 99999}, "'s record names another release ID"))

    def shows_once(self, after, fields, method="release"):
        """Patch a read so that the first one after the stub call `after` shows `fields` over the stored record (each
        record of a listing); every later read shows the stub."""
        original, reads = getattr(self.publisher.GitHub, method), []

        def once(instance, key):
            value = original(instance, key)
            if after in self.stub.calls and value is not None and not (after == "publish" and
                                                                       "unpublish" in self.stub.calls):
                reads.append(key)
                if len(reads) == 1:
                    return [record | fields for record in value] if isinstance(value, list) else value | fields
            return value
        return unittest.mock.patch.object(self.publisher.GitHub, method, once)

    def test_a_pass_needs_every_read_of_the_assets_to_agree(self):
        # The asset agreement rule: after the update, a record of the release that shows another asset list than the
        # draft receipt, or none, at its own endpoint or in the releases listing, decides nothing alone, even though
        # the run's asset listing and GitHub's answer agree. No revert is sent, and the run ends unknown.
        extra = self.EXTRA
        for label, methods, edit in (("the endpoint shows another asset", ("release",), lambda a: a + [extra]),
                                     ("the listing shows another asset", ("releases_for_tag",), lambda a: a + [extra]),
                                     ("the endpoint lacks an asset", ("release",), lambda a: a[1:]),
                                     ("the endpoint carries no asset list", ("release",), lambda a: None),
                                     ("the listing carries a malformed list", ("releases_for_tag",),
                                      lambda a: [{"id": "1", "name": "a.zip"}])):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                with self.embeds(edit, methods, when=lambda: "publish" in self.stub.calls):
                    receipt, stderr = self.publish(expect=4)
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
                self.assertEqual((receipt["status"], receipt["next_action"]),
                                 ("unknown", self.publisher.CONFIRM_BEFORE_REVERT))
                self.assertIn("shows another asset list than the run's other reads, or none", stderr)
                self.assertIn("no one read of the assets decides alone, so the publisher sent no revert", stderr)
                self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_poll_keeps_the_first_read_whose_assets_disagree(self):
        # The first read of a publication poll after the update shows the release still a draft (which does not settle
        # the poll) with another asset list; every later read agrees. The poll keeps that read, so the run never
        # passes: a draft kept at the endpoint leaves the publication unknown, and one kept in the listing disagrees
        # with the endpoint on the release's state. No revert is sent.
        for label, method, expect in (("the endpoint", "release", 4), ("the listing", "releases_for_tag", 3)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                with self.shows_once("publish", {"draft": True, "assets": [self.EXTRA]}, method):
                    receipt, _ = self.publish(expect=expect)
                self.assertEqual((self.effects(receipt), self.stub.count("unpublish")), ([("publish", "applied")], 0))

    def test_a_disagreement_before_the_publication_write_refuses_it(self):
        # The release's own endpoint shows another asset list than the draft receipt before the update: the pass just
        # before the write refuses, and nothing is written.
        with self.embeds(lambda a: a + [self.EXTRA], ("release",)):
            receipt, _ = self.publish(expect=2)
        self.assertEqual((receipt["status"], receipt["next_action"]), ("refused", self.publisher.ASSETS_DISAGREE))
        self.assertEqual((self.effects(receipt), self.stub.count("publish")), ([], 0))

    def test_the_same_change_on_two_reads_of_the_asset_listing_returns_the_release_to_draft(self):
        # Containment is not governed by the asset agreement rule: when the run's asset listing shows the same
        # unapproved asset on two reads, the release is returned to draft, even though GitHub's answer and the
        # release's records show the draft receipt's list, or the answer shows no list. The run never ends pass.
        listing, extra = self.publisher.GitHub.release_assets, dict(self.EXTRA)

        def listed(instance, released):
            return listing(instance, released) + ([extra] if "publish" in self.stub.calls else [])
        for label, drop in (("the answer shows the receipt's list", False), ("the answer shows no list", True)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                update = self.publisher.GitHub.update_release

                def answering(instance, released, fields, update=update):
                    answer = update(instance, released, fields)
                    return {k: v for k, v in answer.items() if k != "assets"} if drop else answer
                with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", listed), \
                        unittest.mock.patch.object(self.publisher.GitHub, "update_release", answering):
                    receipt, stderr = self.publish(expect=3)
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
                self.assertIn("the release holds an unapproved asset (ID 999999)", stderr)
                self.assertIs(self.stub.releases[self.release_id]["draft"], True)

    def after_publication(self, edit, failing=()):
        """Patch the asset listing once the publication update is sent: its n-th read from then on returns
        `edit(n, read)`, where `read()` reads the stub's listing, and a byte read of an asset ID in `failing` fails.
        Return the patch and the list of those reads."""
        listing, reading, reads = self.publisher.GitHub.release_assets, self.publisher.GitHub.asset_bytes, []

        def listed(instance, released):
            if "publish" not in self.stub.calls:
                return listing(instance, released)
            reads.append(1)
            return edit(len(reads), lambda: listing(instance, released))

        def read_bytes(instance, asset_id):
            if asset_id in failing:
                raise self.publisher.ApiError("GET", "a release asset", 502)
            return reading(instance, asset_id)
        patches = contextlib.ExitStack()
        patches.enter_context(unittest.mock.patch.object(self.publisher.GitHub, "release_assets", listed))
        patches.enter_context(unittest.mock.patch.object(self.publisher.GitHub, "asset_bytes", read_bytes))
        return patches, reads

    def published_with_two_reads_of_a_change(self, edit, expect, failing=()):
        """Stage a fresh draft, publish it with `after_publication(edit, failing)`, and return the receipt and stderr;
        the listing is read twice after the update, once by the pass and once before a revert."""
        self.reset()
        staged, _ = self.stage()
        self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
        patches, reads = self.after_publication(edit, failing)
        with patches:
            receipt, stderr = self.publish(expect=expect)
        self.assertEqual(len(reads), 2)
        return receipt, stderr

    def test_the_same_change_returns_the_release_to_draft_whatever_else_moves_between_the_reads(self):
        # The change is keyed by the ID, name, and kind of each asset that differs, so what else moves between the two
        # reads leaves it the same change, and the release is returned to draft: an asset's state (a starter upload,
        # unapproved or a re-upload under a new ID, that completes), the listing's order (of unapproved assets, of wrong
        # ones, or of a name's two listings), an approved asset's wrong bytes, even when their size moves off the draft
        # receipt's, or a byte read of another asset that fails on the first read only.
        extras, failing, new = [dict(self.EXTRA), dict(self.EXTRA, id=999998, name="unapproved-2.bin")], [], []

        def swap(data, read, at=(-1,)):  # by default the last asset listed, after the one whose byte read fails
            for index in at:
                self.stub.assets[self.stub.releases[self.release_id]["assets"][index]].update(
                    data=data, size=len(data), digest=None)
            return read()

        def fail_first(n, read):
            failing[:] = self.stub.releases[self.release_id]["assets"][:1] if n == 1 else []
            return swap(b"swapped", read)

        def resized(n, read):  # wrong bytes of the receipt's size on the first read, of another size on the second
            size = self.stub.assets[self.stub.releases[self.release_id]["assets"][-1]]["size"]
            return swap(b"w" * (size + n - 1), read)

        def reuploaded(n, read):  # the first asset listed, re-uploaded under a new ID: a starter until the second read
            assets = self.stub.releases[self.release_id]["assets"]
            if n == 1:
                old = self.stub.assets.pop(assets.pop(0))
                new.append(self.stub.add_asset(self.release_id, old["name"], old["data"], state="starter"))
            self.stub.assets[new[-1]]["state"] = ("starter", "uploaded")[n - 1]
            return read()

        def doubled(n, read, data=None):  # the last asset listed twice, its two listings swapped on the second read
            if n == 1:
                source = self.stub.assets[self.stub.releases[self.release_id]["assets"][-1]]
                self.stub.add_asset(self.release_id, source["name"], data or source["data"], digest=data is None)
            return read()[::(1, -1)[n - 1]]
        for label, edit in (
                ("starter, then uploaded", lambda n, read: read() + [dict(self.EXTRA,
                                                                          state=("starter", "uploaded")[n - 1])]),
                ("two unapproved assets in reversed order", lambda n, read: (read() + extras)[::(1, -1)[n - 1]]),
                ("other wrong bytes of another size", lambda n, read: swap(b"one" * n, read)),
                ("wrong bytes of the receipt's size, then of another", resized),
                ("two wrong assets in reversed order",
                 lambda n, read: swap(b"swapped", read, (0, -1))[::(1, -1)[n - 1]]),
                ("a byte read of another asset fails first", fail_first),
                ("a re-upload, starter, then uploaded", reuploaded),
                ("a re-upload, starter, then uploaded, beside an unapproved asset",
                 lambda n, read: reuploaded(n, read) + [self.EXTRA]),
                ("a name listed twice, its listings swapped", doubled),
                ("a name listed twice, one with wrong bytes, its listings swapped",
                 lambda n, read: doubled(n, read, b"w" * 4096))):
            with self.subTest(label):
                receipt, _ = self.published_with_two_reads_of_a_change(edit, 3, failing)
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
                self.assertIs(self.stub.releases[self.release_id]["draft"], True)

    def test_a_revert_needs_the_same_change_on_both_reads_of_the_asset_listing(self):
        # The second read of the assets before a revert shows another change than the first: another asset, by its ID
        # or its name, re-uploaded again (another ID), missing, or listed twice (under another ID or its own), alone or
        # beside an unapproved, duplicate, or wrong asset that both reads show (a read that refuses still reads the
        # bytes of every listing of an approved name and compares it with the draft receipt). The change is not
        # confirmed, so no revert is sent and the run ends unknown.
        def named(index):  # the stub's ID of the approved asset at `index` in name order
            name, assets = sorted(self.fixture.assets())[index], self.stub.releases[self.release_id]["assets"]
            (asset_id,) = [a for a in assets if self.stub.assets[a]["name"] == name]
            return asset_id

        def reupload(read, data=None):
            asset_id = named(0)
            self.stub.releases[self.release_id]["assets"].remove(asset_id)
            old = self.stub.assets.pop(asset_id)
            self.stub.add_asset(self.release_id, old["name"], old["data"] if data is None else data)
            return read()

        def wrong(read):  # the last asset by name gets other bytes of the same size
            asset = self.stub.assets[named(-1)]
            asset.update(data=b"w" * asset["size"], digest=None)
            return read()

        def without(n, read):
            return [asset for index, asset in enumerate(read()) if index != n - 1]

        def twice(n, read):
            listed = read()
            return listed + [dict(listed[0], id=999990 + n)]

        def twice_beside_a_reupload(n, read):  # the last asset by name listed twice, under one ID on both reads
            listed, last = reupload(read) if n == 2 else read(), self.stub.assets[named(-1)]["name"]
            return listed + [dict(next(asset for asset in listed if asset["name"] == last), id=999990)]
        for label, edit in (
                ("an unapproved asset of the same name", lambda n, read: read() + [dict(self.EXTRA, id=999999 - n)]),
                ("an unapproved asset renamed", lambda n, read: read() + [dict(self.EXTRA, name=f"other{n}")]),
                ("re-uploaded again", lambda n, read: reupload(read)),
                ("re-uploaded again with other bytes", lambda n, read: reupload(read, b"other")),
                ("another asset missing", without),
                ("another asset missing beside an unapproved one", lambda n, read: without(n, read) + [self.EXTRA]),
                ("another asset listed twice", twice),
                ("another asset's own listing doubled",
                 lambda n, read: (lambda listed: listed + [listed[n - 1]])(read())),
                ("re-uploaded beside an unapproved asset",
                 lambda n, read: (reupload(read) if n == 2 else read()) + [self.EXTRA]),
                ("other bytes beside an unapproved asset",
                 lambda n, read: (wrong(read) if n == 2 else read()) + [self.EXTRA]),
                ("re-uploaded beside a wrong asset",
                 lambda n, read: wrong(lambda: reupload(read)) if n == 2 else wrong(read)),
                ("re-uploaded beside a duplicate", twice_beside_a_reupload)):
            with self.subTest(label):
                receipt, stderr = self.published_with_two_reads_of_a_change(edit, 4)
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
                self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_BEFORE_REVERT)
                self.assertIn("a second read of its assets shows another change", stderr)
                self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_refusal_that_carries_no_change_confirms_none(self):
        # Containment compares the change two reads of the assets show; a refusal that carries none (a `Stop` raised
        # where no change is attached) cannot show the same change, so it never confirms a revert, even on both reads.
        original = self.publisher.verify_release_assets

        def refusing(gh, release_id, manifest):
            if "publish" in self.stub.calls:
                self.publisher.refuse("the release's assets cannot be judged")
            return original(gh, release_id, manifest)
        with unittest.mock.patch.object(self.publisher, "verify_release_assets", refusing):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
        self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_BEFORE_REVERT)
        self.assertIn("the first read of its assets keyed no change to confirm", stderr)
        self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_provider_digest_is_judged_against_the_manifest_alone(self):
        # The draft receipt records each asset's digest as staging read it, but a digest is judged against the
        # manifest alone: a digest null at staging and the manifest's later, the manifest's at staging and null later,
        # or null at both is no change, each asset verified by its downloaded bytes, so publication passes with no
        # revert; a non-null digest that differs from the manifest is wrong bytes, so both reads show the change and
        # the release is returned to draft.
        for label, staged_digest, later in (("null at staging, the manifest's after it", False, True),
                                            ("the manifest's at staging, null after it", True, False),
                                            ("null at staging and after it", False, False)):
            with self.subTest(label):
                self.reset()
                add, digest = self.stub.add_asset, {"digest": staged_digest}
                with unittest.mock.patch.object(self.stub, "add_asset", lambda *a, **k: add(*a, **k | digest)):
                    staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.assertEqual({asset["digest"] is None for asset in staged["identities"]["assets"]},
                                 {not staged_digest})
                for asset_id in self.stub.releases[self.release_id]["assets"]:
                    asset = self.stub.assets[asset_id]
                    asset["digest"] = f"sha256:{sha256(asset['data'])}" if later else None
                self.stub.calls.clear()
                receipt, _ = self.publish()
                self.assertEqual((receipt["status"], self.effects(receipt)), ("pass", [("publish", "applied")]))
        with self.subTest("another digest after staging"):
            self.reset()
            staged, _ = self.stage()
            self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
            asset_id = self.stub.releases[self.release_id]["assets"][0]
            self.stub.before["publish"] = lambda stub: stub.assets[asset_id].update(digest="sha256:" + "0" * 64)
            receipt, stderr = self.publish(expect=3)
            self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
            self.assertTrue(receipt["next_action"].startswith("Reconcile the draft's assets with the draft receipt"))
            self.assertIn("its provider digest differs from sha256:", stderr)
            self.assertIs(self.stub.releases[self.release_id]["draft"], True)

    def malformed_draft(self, value, when, listed=False):
        """Patch the release reads so that each record `when` selects shows `draft` as `value` (MISSING: no field)."""
        read, listing = self.publisher.GitHub.release, self.publisher.GitHub.releases_for_tag

        def changed(record):
            if not (isinstance(record, dict) and when(record)):
                return record
            return {key: item for key, item in record.items() if key != "draft"} if value is MISSING else dict(
                record, draft=value)

        def listing_changed(instance, tag):
            return [changed(release) for release in listing(instance, tag)] if listed else listing(instance, tag)
        return (
            unittest.mock.patch.object(self.publisher.GitHub, "release",
                                       lambda instance, released: changed(read(instance, released))),
            unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", listing_changed))

    def change_a_digest(self):
        release_id = self.release_id

        def changed_digest(stub):
            asset_id = stub.releases[release_id]["assets"][0]
            stub.assets[asset_id].update(digest="sha256:" + "0" * 64)
        self.stub.before["publish"] = changed_digest

    def test_a_draft_flag_that_is_not_a_json_boolean_is_in_no_known_state(self):
        # `draft` 1 or 0 compares equal to true or false in Python, but a record that holds it shows no known state,
        # as does a null or missing `draft`: before publication the run refuses with no write, and after a
        # publication GitHub acknowledged the readback fails, naming that state, with the next action to confirm the
        # publication. With the listing showing the same value, the two records agree, and the release check names
        # the state.
        for label, value, published, listed in (
                ("1 before publication", 1, False, False), ("0 before publication", 0, False, False),
                ("1 after publication", 1, True, False), ("0 after publication", 0, True, False),
                ("null after publication", None, True, False), ("missing after publication", MISSING, True, False),
                ("1 in both records before publication", 1, False, True)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                endpoint, listing = self.malformed_draft(
                    value, lambda record, published=published: (record.get("draft") is False) == published, listed)
                with endpoint, listing:
                    receipt, _ = self.publish(expect=3 if published else 2)
                result = receipt["observations"]["result"]
                self.assertEqual(self.effects(receipt), [("publish", "applied")] if published else [])
                self.assertIn(f"release {self.release_id}", result)
                self.assertIn("is in no known state", result)
                self.assertNotIn("already published", result)
                self.assertNotIn("still a draft", result)
                if published:
                    self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_PUBLICATION)

    def test_a_draft_flag_that_is_not_a_json_boolean_after_an_unacknowledged_publication_is_unknown(self):
        # With the publication's answer lost, a readback that shows no known state, like one that shows a draft,
        # does not show the update applied: the run ends `unknown` and sends no revert, also when the assets
        # changed. Its message names the state, never "still reads as a draft".
        for value in (0, 1, None):
            for changed in (False, True):
                with self.subTest(value=value, changed=changed):
                    self.reset()
                    staged, _ = self.stage()
                    self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                    self.stub.faults["publish"] = "drop-after"
                    if changed:
                        self.change_a_digest()
                    endpoint, listing = self.malformed_draft(value, lambda record: record.get("draft") is False)
                    with endpoint, listing:
                        receipt, _ = self.publish(expect=4)
                    result = receipt["observations"]["result"]
                    self.assertEqual(self.effects(receipt), [("publish", "unknown")])
                    self.assertEqual(self.stub.count("unpublish"), 0)
                    self.assertIn(f"publishing release {self.release_id} has an unknown outcome", result)
                    self.assertIn("is in no known state", result)
                    self.assertNotIn("still reads as a draft", result)
                    self.assertEqual(receipt["next_action"], self.publisher.MAY_BE_PUBLIC if changed else
                                     "Read the release back again; publish again only once it is confirmed to be an "
                                     "unchanged draft.")

    def test_a_draft_flag_in_no_known_state_shown_once_after_publication_stops_the_poll(self):
        # One post-publication read shows `draft` 0 or null, and every later read shows the release published. The
        # poll stops at that read, which settles nothing, so no later read replaces it: with the publication
        # acknowledged the run fails and names the state (at the endpoint, with the next action to confirm the
        # publication; in the listing alone, as the disagreement between the two), and with its answer lost the
        # outcome is unknown. Only the publication is written.
        once_read = {"done": False}

        def once(record):
            if record.get("draft") is False and not once_read["done"]:
                once_read["done"] = True
                return True
            return False
        for where, value, lost in (("endpoint", 0, False), ("endpoint", None, False), ("listing", 0, False),
                                   ("listing", None, False), ("endpoint", 0, True), ("endpoint", None, True)):
            with self.subTest(where=where, value=value, lost=lost):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                if lost:
                    self.stub.faults["publish"] = "drop-after"
                once_read["done"] = False
                endpoint, listing = self.malformed_draft(value, once, listed=True)
                with listing if where == "listing" else endpoint:  # the other read is left as GitHub shows it
                    receipt, _ = self.publish(expect=4 if lost else 3)
                self.assertTrue(once_read["done"])
                result = receipt["observations"]["result"]
                self.assertEqual(self.effects(receipt), [("publish", "unknown" if lost else "applied")])
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertIn("no known state", result)
                self.assertEqual(receipt["status"], "unknown" if lost else "fail")
                if lost:
                    self.assertIn(f"publishing release {self.release_id} has an unknown outcome", result)
                    self.assertEqual(receipt["next_action"], "Read the release back again; publish again only once "
                                     "it is confirmed to be an unchanged draft.")
                elif where == "listing":
                    self.assertIn("is published at its own endpoint but in no known state in the releases listing",
                                  result)
                    self.assertEqual(receipt["next_action"], self.publisher.state_disagrees("publish"))
                else:
                    self.assertIn(f"release {self.release_id} for {TAG} is in no known state", result)
                    self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_PUBLICATION)

    def test_a_revert_readback_in_no_known_state_is_named_by_its_state(self):
        # After the revert, a readback whose `draft` is not true or false is not shown to be a draft: the run ends
        # `unknown` with the manual-draft next action, and its message names the state, not "still reads as
        # published".
        for value in (0, 1):
            with self.subTest(value=value):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.before["publish"] = lambda stub: self.swap_asset()
                endpoint, listing = self.malformed_draft(
                    value, lambda record: "unpublish" in self.stub.calls and record.get("draft") is True)
                with endpoint, listing:
                    receipt, _ = self.publish(expect=4)
                result = receipt["observations"]["result"]
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
                self.assertIn("after returning it to draft, the release is in no known state", result)
                self.assertNotIn("still reads as published", result)
                self.assertEqual(receipt["next_action"], self.publisher.MAKE_DRAFT_BY_HAND)

    def test_a_release_record_whose_id_is_another_json_type_is_another_release(self):
        # A JSON ID of another type that Python compares equal (5.0 == 5, true == 1) does not name the release.
        gh = self.publisher.GitHub(OWNER_REPO, TOKEN, self.stub.base, f"{self.stub.base}/uploads", self.stub.base)
        for release_id, shown in ((self.release_id, float(self.release_id)), (1, True)):
            with self.subTest(shown=shown):
                record = self.stub.release_json(self.release_id) | {"id": shown}
                with unittest.mock.patch.object(self.publisher.GitHub, "get_json", lambda *args, **kwargs: record):
                    with self.assertRaises(self.publisher.ApiError) as raised:
                        gh.release(release_id)
                self.assertIn("another release ID", str(raised.exception))

    def test_only_github_api_and_upload_hosts_over_https_get_the_exported_token(self):
        # The value of GITHUB_TOKEN goes only over HTTPS to GitHub's own API and upload hosts, matched by host; every
        # other host, a loopback stub over HTTPS or plain HTTP, another HTTPS host or one that only resembles GitHub's,
        # gets the placeholder. A redirect to another host still carries no authorization.
        placeholder = f"Bearer {self.publisher.PLACEHOLDER_TOKEN}"
        stub = urllib.parse.urlsplit(self.stub.base)
        cases = [("https://api.github.com", "Bearer exported-value"),
                 ("https://uploads.github.com", "Bearer exported-value"),
                 ("https://API.github.com:443", "Bearer exported-value"),
                 ("https://127.0.0.1:8443", placeholder),
                 (f"http://127.0.0.1:{stub.port}", placeholder),
                 ("https://api.example.invalid", placeholder),
                 ("https://api.github.com.example.invalid", placeholder),
                 ("https://xapi.github.com", placeholder),
                 ("https://api.github.com@example.invalid", placeholder),
                 ("https://github.com", placeholder)]
        gh = self.publisher.GitHub(OWNER_REPO, "exported-value")
        for base, expected in cases:
            with self.subTest(base=base):
                sent = []

                def capture(request, timeout=None):
                    sent.append(request.get_header("Authorization"))
                    return self.Answer(b"[]")
                with unittest.mock.patch.object(gh.opener, "open", capture), \
                        unittest.mock.patch.object(gh.direct, "open", capture):
                    gh._send("GET", f"{base}/repos/{OWNER_REPO}/releases")
                self.assertEqual(sent, [expected])
        for base in ("https://api.github.com", "https://127.0.0.1:8443"):
            with self.subTest(redirect_from=base):
                sent = []

                def redirect(request, timeout=None):
                    sent.append(request.get_header("Authorization"))
                    if len(sent) == 1:
                        headers = email.message.Message()
                        headers["Location"] = "https://objects.example.invalid/asset"
                        raise urllib.error.HTTPError(request.full_url, 302, "Found", headers, io.BytesIO(b""))
                    return self.Answer(b"x")
                with unittest.mock.patch.object(gh.opener, "open", redirect):
                    gh._send("GET", f"{base}/repos/{OWNER_REPO}/releases/assets/1")
                self.assertEqual(len(sent), 2)
                self.assertIsNotNone(sent[0])
                self.assertIsNone(sent[1])

    class Answer(io.BytesIO):
        status, headers = 200, {}

        def __enter__(self):
            return self

    def test_a_listing_whose_page_repeats_the_previous_one_or_runs_past_the_page_limit_fails_the_read(self):
        # A listing is read 100 items a page. A page whose IDs are the previous page's, or a listing past the page
        # limit, fails the read. One ID shown on two pages (an item added between the reads) does not, and nor does a
        # listing whose last page, the hundredth, is short.
        gh = self.publisher.GitHub(OWNER_REPO, TOKEN, self.stub.base, f"{self.stub.base}/uploads", self.stub.base)
        limit = self.publisher.PAGE_LIMIT
        self.assertEqual(limit, 100)

        def full(first):
            return [{"id": first + n} for n in range(100)]

        def listing(make):
            reads = []

            def get_json(instance, path, **kwargs):
                reads.append(int(urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["page"][0]))
                return make(reads[-1])
            return unittest.mock.patch.object(self.publisher.GitHub, "get_json", get_json), reads
        for label, make, reason, count in (
                ("a repeated page", lambda page: full(1), "a page that repeats the previous page", 2),
                ("a repeated later page", lambda page: full(min(page, 3) * 100), "a page that repeats the previous "
                 "page", 4),
                ("past the limit", lambda page: full(page * 100), f"more than {limit} pages", limit)):
            patch, reads = listing(make)
            with self.subTest(label), patch, self.assertRaises(self.publisher.ApiError) as raised:
                gh.paged("/releases")
            self.assertIn(reason, str(raised.exception))
            self.assertEqual(reads, list(range(1, count + 1)))
        for label, make, size in (
                ("one shared ID", lambda page: full(1 + (page - 1) * 99) if page < 3 else [{"id": 1000}], 201),
                ("a short last page at the limit", lambda page: full(page * 100) if page < limit else [{"id": 0}],
                 (limit - 1) * 100 + 1)):
            patch, reads = listing(make)
            with self.subTest(label), patch:
                self.assertEqual(len(gh.paged("/releases")), size)

    def test_a_refused_asset_read_judges_every_asset_and_names_the_first_by_kind(self):
        # A read of the assets judges every listed asset before it refuses, whatever it finds first, reading the bytes
        # of every listing of an approved name. Its refusal names the first unapproved asset, else the first listed
        # twice, else the first that differs, and its change carries every one of them.
        gh = self.publisher.GitHub(OWNER_REPO, TOKEN, self.stub.base, f"{self.stub.base}/uploads", self.stub.base)
        listing = self.stub.releases[self.release_id]["assets"]
        wrong, doubled = self.stub.assets[listing[0]], self.stub.assets[listing[-1]]
        wrong.update(data=b"w" * wrong["size"], digest=None)
        twin = self.stub.add_asset(self.release_id, doubled["name"], doubled["data"])
        stray = self.stub.add_asset(self.release_id, "unapproved.bin", b"x")
        found = {(wrong["id"], wrong["name"], "differs"), (doubled["id"], doubled["name"], "duplicate"),
                 (twin, doubled["name"], "duplicate")}
        unapproved = f"the release holds an unapproved asset (ID {stray})"
        for label, move, message, change in (
                ("an unapproved asset listed last", lambda: None, unapproved, found | {(stray, "unapproved.bin",
                                                                                         "unapproved")}),
                ("an unapproved asset listed first", lambda: listing.insert(0, listing.pop()), unapproved,
                 found | {(stray, "unapproved.bin", "unapproved")}),
                ("no unapproved asset", lambda: listing.remove(stray),
                 f"the release holds asset {doubled['name']!r} twice", found)):
            with self.subTest(label):
                move()
                with self.assertRaises(self.publisher.Stop) as raised:
                    self.publisher.verify_release_assets(gh, self.release_id, self.fixture.manifest)
                self.assertEqual(str(raised.exception), message)
                self.assertEqual(raised.exception.change[0], change)
                self.assertEqual(sorted(asset["id"] for asset in raised.exception.change[1]),
                                 sorted(set(listing) - {stray}))

    def test_a_refused_asset_read_names_every_read_that_failed_whichever_asset_it_names(self):
        # The refusal of a read of the assets names every read of bytes that failed, also one that failed after the
        # asset it names, whatever kind of refusal it is.
        gh = self.publisher.GitHub(OWNER_REPO, TOKEN, self.stub.base, f"{self.stub.base}/uploads", self.stub.base)
        listing = self.stub.releases[self.release_id]["assets"]
        first, middle, last = listing[0], listing[1], listing[-1]
        error, read = self.publisher.ApiError("GET", "releases/assets", 503), self.publisher.GitHub.asset_bytes

        def failing(instance, asset_id):
            if asset_id == last:
                raise error
            return read(instance, asset_id)
        wrong, doubled = self.stub.assets[first], self.stub.assets[middle]
        wrong.update(data=b"w" * wrong["size"], digest=None)
        for label, move, message in (
                ("an asset that differs", lambda: None, f"asset {wrong['name']!r} (ID {first}) differs from the"),
                ("an asset listed twice",
                 lambda: self.stub.add_asset(self.release_id, doubled["name"], doubled["data"]),
                 f"the release holds asset {doubled['name']!r} twice"),
                ("an unapproved asset", lambda: listing.insert(0, self.stub.add_asset(self.release_id, "x.bin", b"x")),
                 "the release holds an unapproved asset (ID ")):
            with self.subTest(label), unittest.mock.patch.object(self.publisher.GitHub, "asset_bytes", failing):
                move()
                with self.assertRaises(self.publisher.Stop) as raised:
                    self.publisher.verify_release_assets(gh, self.release_id, self.fixture.manifest)
                self.assertTrue(str(raised.exception).startswith(message), raised.exception)
                self.assertTrue(str(raised.exception).endswith(f" (a read also failed: {error})"), raised.exception)

    def test_a_draft_receipt_must_bind_each_approved_asset_once_as_an_object(self):
        # Each read of the assets is compared with the draft receipt field by field, and a change keys only the assets a
        # read lists, so publish refuses, writing nothing, a receipt whose asset list is empty or holds anything but
        # objects, and one that does not bind each approved asset once: one missing, one twice, or one unapproved.
        # `check --operation publish` refuses it too, and each refusal sends the operator back to stage.
        none, unbound = "the draft receipt binds no assets", "the draft receipt does not bind each approved asset once"
        for index, (edit, message) in enumerate((
                (lambda assets: [], none), (lambda assets: ["x"], none), (lambda assets: assets[:1] + [1], none),
                (lambda assets: assets[1:], unbound), (lambda assets: assets + assets[:1], unbound),
                (lambda assets: assets + [dict(assets[0], id=999999, name="unapproved.bin")], unbound),
                (None, "the draft receipt binds no release_id"))):
            with self.subTest(index):
                staged = json.loads(Path(self.draft).read_text())
                if edit is None:
                    del staged["identities"]["release_id"]
                else:
                    staged["identities"]["assets"] = edit(staged["identities"]["assets"])
                receipts = self.publish_receipts(self.save(staged, f"draft-{index}.json"))
                receipt, stderr = self.publish(expect=2, receipts=receipts)
                self.assertIn(message, stderr)
                self.assertEqual(receipt["next_action"],
                                 "Run stage again and publish with the draft receipt it writes.")
                self.assertEqual((self.effects(receipt), self.stub.count("publish")), ([], 0))
                status, _, stderr = self.run_cli("check", "--operation", "publish", *self.common()[6:],
                                                 *sum((["--receipt", path] for path in receipts), []))
                self.assertEqual(status, 2)
                self.assertIn(message, stderr)

    def test_check_refuses_a_publication_receipt_that_binds_no_release_id(self):
        # Promotion takes the release from the publication receipt, so `check --operation promote` refuses one that
        # names none, as promote does, before any request.
        publication, _ = self.publish()
        del publication["identities"]["release_id"]
        paths = [self.save(publication, "publication.json"), self.receipt("public-download"),
                 self.receipt("route", route="account_zip"), self.receipt("route", route="catalog")]
        status, _, stderr = self.run_cli("check", "--operation", "promote", *self.common()[6:],
                                         *sum((["--receipt", path] for path in paths), []))
        self.assertEqual(status, 2)
        self.assertIn("the publication receipt binds no release_id", stderr)

    def test_check_refuses_every_receipt_identity_that_a_write_path_refuses(self):
        # Each identity field an operation reads from a receipt (`IDENTITY_CORRUPTIONS`, which the class check holds
        # to the fields the code reads) is validated as the receipt loads: `check` refuses each corruption, before any
        # request, and the operation refuses it with no write.
        publication, _ = self.publish()
        draft = json.loads(Path(self.draft).read_text())
        for (kind, field), corruptions in IDENTITY_CORRUPTIONS.items():
            for index, corrupt in enumerate(corruptions):
                with self.subTest(kind=kind, field=field, index=index):
                    receipt = json.loads(json.dumps(draft if kind == "draft" else publication))
                    receipt["identities"][field] = corrupt(receipt["identities"].get(field))
                    path = self.save(receipt, f"{kind}-{field}-{index}.json")
                    if kind == "draft":
                        operation, paths = "publish", self.publish_receipts(path)
                    else:
                        operation, paths = "promote", [path, self.receipt("public-download"),
                                                       self.receipt("route", route="account_zip"),
                                                       self.receipt("route", route="catalog")]
                    status, _, stderr = self.run_cli("check", "--operation", operation, *self.common()[6:],
                                                     *sum((["--receipt", path] for path in paths), []))
                    self.assertEqual(status, 2, stderr)
                    self.assertIn(f"the {kind} receipt", stderr)
                    if kind == "draft":  # promote's side runs in `PromoteTest`, which can promote
                        self.stub.requests.clear()
                        receipt, _ = self.publish(expect=2, receipts=paths)
                        self.assertEqual((self.effects(receipt), self.stub.requests), ([], []))

    def test_check_refuses_a_receipted_asset_field_that_staging_did_not_verify(self):
        # Each field of a receipted asset that publish compares with the release must hold what staging verified, or
        # no release matches the receipt: `check` refuses it, and publish refuses it with no request.
        draft = json.loads(Path(self.draft).read_text())
        for field, corruptions in ASSET_CORRUPTIONS.items():
            for index, corrupt in enumerate(corruptions):
                with self.subTest(field=field, index=index):
                    receipt = json.loads(json.dumps(draft))
                    receipt["identities"]["assets"][0] = corrupt(receipt["identities"]["assets"][0])
                    paths = self.publish_receipts(self.save(receipt, f"draft-asset-{field}-{index}.json"))
                    status, _, stderr = self.run_cli("check", "--operation", "publish", *self.common()[6:],
                                                     *sum((["--receipt", path] for path in paths), []))
                    self.assertEqual(status, 2, stderr)
                    self.assertIn("the draft receipt", stderr)
                    self.stub.requests.clear()
                    receipt, _ = self.publish(expect=2, receipts=paths)
                    self.assertEqual(self.effects(receipt), [])
                    self.assertEqual(self.stub.requests, [])

    def test_an_asset_change_is_empty_only_for_a_read_that_shows_no_difference(self):
        # Containment reverts only when a read's assets fact stops the pass, and keys the revert by `asset_change`.
        # Every listed asset the comparison with the draft receipt flags is in the change as differing, so no empty
        # change stands for a difference: the change is empty exactly when the read shows none.
        gh = self.publisher.GitHub(OWNER_REPO, TOKEN, self.stub.base, f"{self.stub.base}/uploads", self.stub.base)
        manifest, unread = self.fixture.manifest, self.publisher.UNREAD
        receipted = json.loads(Path(self.draft).read_text())["identities"]["assets"]
        first = receipted[0]

        def judged(receipt):
            read = self.publisher.attempt(lambda: self.publisher.verify_release_assets(gh, self.release_id, manifest))
            snapshot = self.publisher.Snapshot(read, unread, unread, unread, unread)
            problem = self.publisher.snapshot_problems(snapshot, manifest, self.release_id, "publish", draft=False,
                                                       receipted=receipt).get("assets")
            return problem, self.publisher.asset_change(snapshot, receipt)

        flagged = {(first["id"], first["name"], "differs")}
        problem, change = judged(receipted)
        self.assertEqual((problem, change), (None, frozenset()))
        for label, receipt, expected in (
                ("the receipt names a null digest", [dict(record, digest=None) for record in receipted], set()),
                ("the receipt names another size", [dict(first, size=first["size"] + 1)] + receipted[1:], flagged),
                ("the receipt names another state", [dict(first, state="starter")] + receipted[1:], flagged),
                ("the receipt names another ID", [dict(first, id=first["id"] + 1000)] + receipted[1:], flagged)):
            with self.subTest(label):
                problem, change = judged(receipt)
                self.assertEqual(change, expected)
                self.assertEqual(problem is not None, bool(change))
                self.assertTrue(problem is None or isinstance(problem, self.publisher.Stop))

    def test_a_lost_answer_does_not_let_the_asset_listing_decide_alone(self):
        # GitHub's answer to the update is lost, an asset is added just before the update applies, and every asset
        # listing hides it; the release's own records show it. The listing alone does not decide: no revert, unknown.
        added = []
        self.stub.faults["publish"] = "drop-after"
        self.stub.before["publish"] = lambda stub: added.append(stub.add_asset(self.release_id, "unapproved.bin", b"x"))
        listing = self.publisher.GitHub.release_assets

        def stale(instance, released):
            return [asset for asset in listing(instance, released) if asset.get("id") not in added]
        with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", stale):
            receipt, _ = self.publish(expect=4)
        self.assertEqual(self.effects(receipt), [("publish", "unknown"), ("revert-to-draft", "withheld")])
        self.assertEqual((receipt["status"], receipt["next_action"]),
                         ("unknown", self.publisher.CONFIRM_BEFORE_REVERT))
        self.assertIs(self.stub.releases[self.release_id]["draft"], False)

    def another_writer_publishes(self, extra):
        """This run's update never applies and its answer is lost, while another writer publishes the release (same
        ID, tag, and target) just before it, with an unapproved asset when `extra`."""
        def publish(stub):
            if extra:
                stub.add_asset(self.release_id, "unapproved.bin", b"x")
            release = stub.releases[self.release_id]
            release["draft"] = False
            stub.tags.setdefault(release["tag_name"], {"sha": release["target_commitish"], "type": "commit"})
        self.stub.before["publish"], self.stub.faults["publish"] = publish, "drop-before"

    def test_a_lost_answer_returns_another_writers_publication_of_this_release_to_draft(self):
        # Containment goes by the release's identity, not by who published it: with the answer lost, the run cannot
        # tell, so it returns this run's release to draft on the same change on two reads, ends `fail`, never `pass`,
        # and says that another writer may have published it.
        self.another_writer_publishes(extra=True)
        receipt, stderr = self.publish(expect=3)
        self.assertEqual((receipt["status"], self.effects(receipt)),
                         ("fail", [("publish", "unknown"), ("revert-to-draft", "applied")]))
        self.assertIn("another writer may have published it. It is now a draft, and it is published again only once "
                      "its assets are reconciled with the manifest", receipt["next_action"])
        self.assertIn("the release holds an unapproved asset", stderr)
        self.assertEqual(self.stub.last_update, {"draft": True})  # the only update the stub applied was the revert
        self.assertIs(self.stub.releases[self.release_id]["draft"], True)

    def test_another_writers_unchanged_publication_passes_and_a_verify_only_rerun_never_reverts(self):
        # The controls: another writer's publication with the receipted assets is the state this run would have
        # written, so it passes with no revert, and a verify-only rerun that finds the assets changed afterwards
        # writes nothing.
        self.another_writer_publishes(extra=False)
        receipt, _ = self.publish()
        self.assertEqual((receipt["status"], self.effects(receipt)), ("pass", [("publish", "unknown")]))
        self.stub.before.clear()
        self.stub.faults.clear()
        self.stub.add_asset(self.release_id, "unapproved.bin", b"x")
        receipt, _ = self.publish(expect=2)
        self.assertEqual((receipt["status"], self.effects(receipt), receipt["next_action"]),
                         ("refused", [("publish", "already-published")], self.publisher.MAKE_DRAFT_BY_HAND))
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertIs(self.stub.releases[self.release_id]["draft"], False)

    def test_a_verify_only_rerun_needs_every_read_of_the_assets_to_agree(self):
        # A verify-only rerun has no answer: a record of the release whose asset list differs from the draft receipt
        # refuses it, with no write, whichever record shows it.
        self.publish()
        seen = []
        for label, methods, when in (("the endpoint", ("release",), lambda: True),
                                     ("the listing", ("releases_for_tag",), lambda: True),
                                     ("the first pass's endpoint read only", ("release",),
                                      lambda: not seen and not seen.append(1))):
            with self.subTest(label), self.embeds(lambda a: a + [self.EXTRA], methods, when):
                receipt, stderr = self.publish(expect=2)
                self.assertEqual((receipt["status"], receipt["next_action"]),
                                 ("refused", self.publisher.CONFIRM_BEFORE_REVERT))
                self.assertIn("shows another asset list than the run's other reads, or none", stderr)
        self.assertEqual((self.stub.count("publish"), self.stub.count("unpublish")), (1, 0))

    def test_a_poll_keeps_the_first_endpoint_read_that_no_longer_shows_this_publication(self):
        # The readback rule: the first read of the release's own endpoint after the update shows the record moved
        # (and still a draft, which does not settle the poll); every later read shows this run's publication. The
        # moved read is kept and judged, so no revert is sent and the run escalates, whether or not the assets changed.
        for (label, fields, reason), changed in itertools.product(self.MOVES, (True, False)):
            with self.subTest(label, assets_changed=changed):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                with contextlib.ExitStack() as stack:
                    if changed:
                        stack.enter_context(self.changes_assets_on_publication())
                    stack.enter_context(self.shows_once("publish", fields | {"draft": True}))
                    receipt, stderr = self.publish(expect=4 if changed else 3)
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.effects(receipt), [("publish", "applied")] +
                                 ([("revert-to-draft", "withheld")] if changed else []))
                self.assertEqual(receipt["status"], "unknown" if changed else "fail")
                self.assertEqual(receipt["next_action"], self.publisher.PUBLISH_READBACK_MOVED)
                self.assertIn(f"release {self.release_id}{reason}", stderr)
                self.assertIs(self.stub.releases[self.release_id]["draft"], False)

    def test_a_poll_keeps_the_first_listing_that_shows_a_record_other_than_this_publication(self):
        # The readback rule for the listing: its first read after the update shows this release still a draft (which
        # does not settle the poll) and retargeted, or a second release naming the tag; later listings show this run's
        # publication alone. That listing is kept and judged, so the run does not pass.
        def second(stub):
            stub.add_release(target=self.fixture.candidate)
        for label, fields, action in (("this release retargeted", {"target_commitish": "e" * 40},
                                       "PUBLISH_READBACK_MOVED"),
                                      ("a second release", None, "RECONCILE_RELEASES")):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                original, reads = self.publisher.GitHub.releases_for_tag, []

                def listing(instance, tag, fields=fields):
                    value = original(instance, tag)
                    if "publish" in self.stub.calls:
                        reads.append(tag)
                        if len(reads) == 1:
                            value = [record | {"draft": True} for record in value]
                            return [record | fields for record in value] if fields else value + [
                                value[0] | {"id": self.release_id + 1}]
                    return value
                with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", listing):
                    receipt, _ = self.publish(expect=3)
                self.assertEqual((receipt["status"], len(reads)), ("fail", 1))
                self.assertEqual(receipt["next_action"], getattr(self.publisher, action))

    def test_an_absent_read_neither_settles_nor_stops_a_poll(self):
        # The readback rule leaves a read that shows no record alone: the first read of the release's endpoint after
        # the update (or after the revert) answers that the release is absent, and later reads show this run's record.
        # The poll reads on, so the run passes, or contains the change and says the release is a draft again.
        for label, after, changed, expect in (("after publication", "publish", False, 0),
                                              ("after the revert", "unpublish", True, 3)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                original, reads = self.publisher.GitHub.release, []

                def absent_once(instance, key, after=after):
                    value = original(instance, key)
                    if after in self.stub.calls and (after == "unpublish" or "unpublish" not in self.stub.calls):
                        reads.append(key)
                        if len(reads) == 1:
                            return None
                    return value
                with contextlib.ExitStack() as stack:
                    if changed:
                        stack.enter_context(self.changes_assets_on_publication())
                    stack.enter_context(unittest.mock.patch.object(self.publisher.GitHub, "release", absent_once))
                    receipt, _ = self.publish(expect=expect)
                self.assertGreater(len(reads), 1)
                if changed:
                    self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
                    self.assertIn("it is a draft again", receipt["observations"]["result"])
                    self.assertIs(self.stub.releases[self.release_id]["draft"], True)
                else:
                    self.assertEqual(receipt["status"], "pass")

    def test_a_revert_readback_keeps_the_first_read_that_no_longer_shows_this_publication(self):
        # The readback rule after the revert: its first read shows the record moved and published again (which does
        # not settle the poll); later reads show this run's draft. The moved read is kept, so the run claims no draft,
        # escalates, and resends nothing.
        for label, fields, reason in self.MOVES:
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                with self.changes_assets_on_publication(), self.shows_once("unpublish", fields | {"draft": False}):
                    receipt, _ = self.publish(expect=4)
                self.assertEqual(self.stub.count("unpublish"), 1)
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(receipt["next_action"], self.publisher.REVERT_READBACK_MOVED)
                self.assertIn(f"after returning it to draft: release {self.release_id}{reason}",
                              receipt["observations"]["result"])
                self.assertNotIn("it is a draft again", receipt["observations"]["result"])

    def test_the_revert_readback_judges_identity_alone(self):
        # The first read after the revert shows this run's release still published and marked prerelease: a fact the
        # publication polls stop at, but the revert's poll waits on, since only identity can make the revert reach
        # another release. A later read shows the draft, so the run fails with the release a draft again.
        with self.changes_assets_on_publication(), self.shows_once("unpublish", {"draft": False, "prerelease": True}):
            receipt, stderr = self.publish(expect=3)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
        self.assertEqual(receipt["status"], "fail")
        self.assertIn("it is a draft again", stderr)

    def test_assets_in_the_publication_answer_are_judged_against_the_draft_receipt(self):
        # An asset is added just before the update applies. GitHub's answer lists it; the asset listing lags. The run
        # reads the listing back until it shows the answer's assets: when it never does, two reads disagree, so no
        # revert is sent and the run ends unknown; when it catches up, the change is contained. An answer that carries
        # no asset list fails closed (test_an_answer_without_a_complete_asset_list_fails_closed).
        for label, lag, keep_list, expect in (("the listing never catches up", 99, True, 4),
                                              ("the listing catches up", 1, True, 3),
                                              ("an answer without assets", 99, False, 4)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                added, reads = [], []
                self.stub.before["publish"] = lambda stub: added.append(
                    stub.add_asset(self.release_id, "unapproved.bin", b"extra"))
                listing, update = self.publisher.GitHub.release_assets, self.publisher.GitHub.update_release

                def stale(instance, released, lag=lag):
                    assets = listing(instance, released)
                    if added and "unpublish" not in self.stub.calls:
                        reads.append(released)
                        if len(reads) <= lag:
                            return [asset for asset in assets if asset.get("id") not in added]
                    return assets

                def answering(instance, released, payload, keep_list=keep_list):
                    answer = update(instance, released, payload)
                    return answer if keep_list else {key: value for key, value in answer.items() if key != "assets"}
                with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", stale), \
                        unittest.mock.patch.object(self.publisher.GitHub, "update_release", answering):
                    receipt, stderr = self.publish(expect=expect)
                if expect == 4:
                    self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
                    self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_BEFORE_REVERT)
                    self.assertIn("GitHub's answer to the update shows " + (
                        "assets that differ from the draft receipt; the asset listing does not show them" if keep_list
                        else "no complete asset list; the asset listing alone does not show that no asset changed") +
                        ", so the publisher sent no revert", stderr)
                else:
                    self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
                    self.assertIs(self.stub.releases[self.release_id]["draft"], True)
                self.assertEqual(self.stub.count("unpublish"), 1 if expect == 3 else 0)

    def test_an_answer_without_a_complete_asset_list_fails_closed(self):
        # GitHub documents the asset list as required in its answer to the update. An answer without one, or with a
        # malformed one, cannot show that no asset changed, and the listing alone is not trusted to: the run sends no
        # revert and ends unknown, naming a confirmation before any revert. A change that both of the run's own asset
        # reads confirm is still contained.
        for label, assets, changed, expect in (("no asset list", "drop", False, 4),
                                               ("not a list", {"id": 1}, False, 4),
                                               ("an item that is not an object", ["asset"], False, 4),
                                               ("an item without a name", [{"id": 1}], False, 4),
                                               ("an item without a valid ID", [{"id": "1", "name": "a.zip"}], False, 4),
                                               ("no asset list, and a confirmed change", "drop", True, 3)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                with contextlib.ExitStack() as stack:
                    if changed:
                        stack.enter_context(self.changes_assets_on_publication())
                    update = self.publisher.GitHub.update_release  # the changing update, when there is one

                    def answering(instance, released, payload, assets=assets, update=update):
                        answer = update(instance, released, payload)
                        if payload.get("draft") is not False:
                            return answer
                        answer = {key: value for key, value in answer.items() if key != "assets"}
                        return answer if assets == "drop" else answer | {"assets": assets}
                    stack.enter_context(unittest.mock.patch.object(self.publisher.GitHub, "update_release", answering))
                    receipt, stderr = self.publish(expect=expect)
                if expect == 4:
                    self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
                    self.assertEqual((receipt["status"], receipt["next_action"]),
                                     ("unknown", self.publisher.CONFIRM_BEFORE_REVERT))
                    self.assertIn("GitHub's answer to the update shows no complete asset list; the asset listing alone "
                                  "does not show that no asset changed, so the publisher sent no revert", stderr)
                    self.assertIs(self.stub.releases[self.release_id]["draft"], False)
                else:
                    self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
                    self.assertIs(self.stub.releases[self.release_id]["draft"], True)
                self.assertEqual(self.stub.count("unpublish"), 0 if expect == 4 else 1)

    def test_an_asset_redirect_to_a_disallowed_location_is_a_failed_read(self):
        # After publication every asset download redirects to a location the client refuses (plain HTTP off the
        # loopback host), or to one urllib cannot parse. That is a failed read, not changed bytes: no revert is sent,
        # the run ends unknown, and no asset is said to differ. The diagnostic names the request this client made,
        # not the location.
        for location, reason in (("http://example.invalid/blob/1", "a redirect to a disallowed location"),
                                 ("http://[::1/blob", "a malformed redirect location")):
            with self.subTest(location):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.before["publish"] = lambda stub, location=location: setattr(stub, "asset_redirect", location)
                receipt, stderr = self.publish(expect=4)
                self.stub.asset_redirect = None
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.effects(receipt), [("publish", "applied")])
                self.assertNotIn("differ", receipt["observations"]["result"])
                self.assertIn(reason, receipt["observations"]["result"])
                self.assertRegex(receipt["observations"]["result"], r"GET releases/assets/[0-9]+")
                self.assertNotIn("unexpected", receipt["observations"]["result"])
                self.assertNotIn(location.split("//")[1], json.dumps(receipt) + stderr)
                self.assertIs(self.stub.releases[self.release_id]["draft"], False)

    def test_a_malformed_redirect_location_is_a_failed_read_or_an_unknown_write(self):
        # urllib parses a redirect's location before the client's own redirect handling: a malformed one is a failed
        # read for a read and an unknown outcome for a write, never another exception, and it names no URL text.
        location = "http://[::1/blob"

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_GET = do_POST = do_PATCH = answer

            def log_message(self, format, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        gh = self.publisher.GitHub(OWNER_REPO, TOKEN, base, base, base)
        url = f"{base}/repos/{OWNER_REPO}/releases/1"
        for method, write, expected in (("GET", False, self.publisher.ApiError),
                                        ("PATCH", True, self.publisher.UnknownOutcome),
                                        ("POST", True, self.publisher.UnknownOutcome)):
            with self.subTest(method):
                with self.assertRaises(expected) as caught:
                    gh._call(method, url, body=None if method == "GET" else b"{}", write=write)
                self.assertNotIn("::1", str(caught.exception))
        # A location that urllib parses but cannot join to the request's URL takes the client's own redirect path.
        with self.subTest("joined"), unittest.mock.patch.object(urllib.parse, "urljoin", side_effect=ValueError):
            with self.assertRaises(self.publisher.ApiError):
                self.publisher.GitHub(OWNER_REPO, TOKEN, self.stub.base, self.stub.base, self.stub.base).asset_bytes(
                    self.stub.releases[self.release_id]["assets"][0])

    def test_a_listing_that_names_the_release_twice_stops_its_poll(self):
        # The listing poll after publication stops at a listing that names this release more than once, which the
        # pass refuses, rather than reading on until a later listing names it once.
        original, served = self.publisher.GitHub.releases_for_tag, []

        def listing(instance, tag):
            listed = original(instance, tag)
            ours = [record for record in listed if record.get("id") == self.release_id and record.get("draft") is False]
            if ours and not served:
                served.append(True)
                record = dict(ours[0], draft=True)  # a lagging read, which the poll would read past
                return [record, dict(record)]
            return listed
        with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", listing):
            receipt, stderr = self.publish(expect=3)
        self.assertTrue(served)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, rf"are \[{self.release_id}, {self.release_id}\], not exactly the receipted")

    def test_a_revert_answer_that_does_not_show_the_draft_leaves_containment_unknown(self):
        # Assets change before publication. GitHub answers the revert, but the answer does not show this release as a
        # draft and the revert did not apply; a stale read then shows the draft from before publication. The run does
        # not report the release as a draft again, and the revert is not resent.
        def swap(stub):
            asset = stub.releases[self.release_id]["assets"][0]
            stub.assets[asset].update({"data": b"swapped", "digest": None})
        update, read = self.publisher.GitHub.update_release, self.publisher.GitHub.release
        for label, fields in (("a published answer", {"draft": False}), ("no ID", {"id": None})):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.before["publish"] = swap
                reverted = []

                def reverting(instance, released, payload, fields=fields):
                    answer = update(instance, released, payload)
                    if payload.get("draft") is True:
                        reverted.append(True)
                        self.stub.releases[released]["draft"] = False  # not applied after all
                        return answer | fields
                    return answer

                def stale(instance, released):
                    record = read(instance, released)
                    return record | {"draft": True} if reverted and record else record
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", reverting), \
                        unittest.mock.patch.object(self.publisher.GitHub, "release", stale):
                    receipt, _ = self.publish(expect=4)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.effects(receipt)[:2], [("publish", "applied"), ("revert-to-draft", "unknown")])
                self.assertEqual(self.stub.count("unpublish"), 1)
                self.assertEqual(receipt["next_action"], self.publisher.MAKE_DRAFT_BY_HAND)
                self.assertNotIn("it is a draft again", receipt["observations"]["result"])

    def test_a_tag_contradiction_after_publication_is_reported_before_a_failed_listing_read(self):
        # After publication the tag moves off the candidate and the releases listing stops answering. The confirmed
        # tag contradiction decides the run, and the failed read is named beside it.
        update = self.publisher.GitHub.update_release

        def publishing(instance, released, payload):
            answer = update(instance, released, payload)
            if payload.get("draft") is False:
                self.stub.tags[TAG] = {"sha": "e" * 40, "type": "commit"}
                self.stub.faults["list-releases"] = (503, {"message": "injected"})
            return answer
        with unittest.mock.patch.object(self.publisher.GitHub, "update_release", publishing):
            receipt, stderr = self.publish(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(receipt["next_action"], "Reconcile the tag; promotion is withheld.")
        self.assertIn("(a read also failed: ", stderr)
        self.assertEqual(self.effects(receipt), [("publish", "applied")])

    def test_a_revert_answer_that_no_longer_shows_this_publication_escalates(self):
        # Assets change before publication, and GitHub's answer to the revert shows another release, or this one with
        # another tag or target: the record may now serve another release, so the run ends unknown and escalates, and
        # the revert is not resent.
        def swap(stub):
            asset = stub.releases[self.release_id]["assets"][0]
            stub.assets[asset].update({"data": b"swapped", "digest": None})
        update = self.publisher.GitHub.update_release
        for label, fields in (("another release", {"id": 999}), ("another tag", {"tag_name": "v9.9.9"}),
                              ("another target", {"target_commitish": "e" * 40})):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.before["publish"] = swap

                def reverting(instance, released, payload, fields=fields):
                    answer = update(instance, released, payload)
                    return answer | fields if payload.get("draft") is True else answer
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", reverting):
                    receipt, _ = self.publish(expect=4)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "unknown")])
                self.assertEqual(self.stub.count("unpublish"), 1)
                self.assertEqual(receipt["next_action"], self.publisher.REVERT_ANSWER_MOVED)
                self.assertNotIn("it is a draft again", receipt["observations"]["result"])

    def test_a_revert_readback_that_no_longer_shows_this_publication_escalates(self):
        # Assets change before publication; GitHub acknowledges the revert with an answer that is still this
        # publication, and then, before the readback, the record (now a draft) is retargeted to another tag or commit.
        # The readback shows a draft, but not this run's: the run ends unknown and escalates, and nothing is resent.
        def swap(stub):
            asset = stub.releases[self.release_id]["assets"][0]
            stub.assets[asset].update({"data": b"swapped", "digest": None})
        update = self.publisher.GitHub.update_release
        for field, value, reason in (("tag_name", "v9.9.9", "names another tag"),
                                     ("target_commitish", "e" * 40, "targets another commit than the candidate")):
            with self.subTest(field):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.before["publish"] = swap

                def reverting(instance, released, payload, field=field, value=value):
                    answer = update(instance, released, payload)
                    if payload.get("draft") is True:
                        self.stub.releases[released][field] = value  # after the answer, before the readback
                    return answer
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", reverting):
                    receipt, stderr = self.publish(expect=4)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
                self.assertEqual(self.stub.count("unpublish"), 1)
                # The changed asset stays in the local detail beside the escalation, for the terminal only.
                self.assertRegex(stderr, r"\n\{'id': [0-9]+, 'name': 'computer-use-linux-[^']+', .*'digest': None\}\n")
                self.assertNotIn("it is a draft again", receipt["observations"]["result"])
                self.assertIn(f"after returning it to draft: release {self.release_id} {reason}",
                              receipt["observations"]["result"])
                self.assertEqual(receipt["next_action"], self.publisher.REVERT_READBACK_MOVED)

    def test_a_draft_retagged_while_its_publication_has_an_unknown_outcome_escalates(self):
        # Just before the publication update, an ordinary edit retags the draft (with its assets swapped, or not), and
        # the update's outcome is unknown. The readback shows a draft that is no longer this run's: the run ends
        # unknown and escalates, with no claim that the release still reads as a draft and nothing to do by hand.
        def retag(stub, swap):
            stub.releases[self.release_id]["tag_name"] = "v9.9.9"
            if swap:
                asset = stub.releases[self.release_id]["assets"][0]
                stub.assets[asset].update({"data": b"another release's asset", "digest": None})
        for label, swap in (("assets swapped", True), ("assets unchanged", False)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.before["publish"] = lambda stub, swap=swap: retag(stub, swap)
                self.stub.faults["publish"] = "drop-before"
                receipt, _ = self.publish(expect=4)
                result = receipt["observations"]["result"]
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.effects(receipt), [("publish", "unknown")])
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertIn(f"release {self.release_id} names another tag", result)
                self.assertNotIn("still reads as a draft", result)
                self.assertEqual(receipt["next_action"], self.publisher.PUBLISH_READBACK_MOVED)
                self.assertNotIn("by hand", receipt["next_action"])

    def test_a_release_retargeted_before_the_first_pass_is_refused_before_any_write(self):
        # The release moves to another commit or another tag before the run. The first pass judges each record's ID,
        # tag, and target before any other check (a retagged release is missing from the listing of its tag too), so
        # the run escalates before deciding whether an earlier run published it, records no effect, and writes
        # nothing, whether the release is still a draft or a verify-only rerun meets it published.
        for (label, published), (field, value) in itertools.product(
                (("a draft", False), ("a published release on a verify-only rerun", True)),
                (("target_commitish", "e" * 40), ("tag_name", "v9.9.9"))):
            with self.subTest(label, field=field):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                if published:
                    self.publish()
                self.stub.releases[self.release_id][field] = value
                self.stub.calls.clear()
                receipt, _ = self.publish(expect=2)
                self.assertEqual(receipt["status"], "refused")
                self.assertEqual(self.effects(receipt), [])
                self.assertEqual(self.stub.calls, [])
                reason = (f"targets another commit than the candidate {self.fixture.candidate}"
                          if field == "target_commitish" else "names another tag")
                self.assertEqual(receipt["observations"]["result"],
                                 f"on the run's first read: release {self.release_id} {reason}")
                self.assertEqual(receipt["next_action"], self.publisher.PUBLISH_FIRST_PASS_MOVED)

    def test_a_publication_that_no_longer_shows_this_release_escalates(self):
        # GitHub's answer to the publication, or the readback after it, shows the record retargeted to another tag or
        # commit: it may now serve another release, so the run escalates instead of reconciling it by hand, and sends
        # no revert. A verify-only rerun that meets such a record refuses the same way.
        update = self.publisher.GitHub.update_release
        cases = (("an answer with another tag", "answer", {"tag_name": "v9.9.9"}, "PUBLISH_ANSWER_MOVED"),
                 ("an answer with another target", "answer", {"target_commitish": "e" * 40}, "PUBLISH_ANSWER_MOVED"),
                 ("a readback with another tag", "readback", {"tag_name": "v9.9.9"}, "PUBLISH_READBACK_MOVED"),
                 ("a readback with another target", "readback", {"target_commitish": "e" * 40},
                  "PUBLISH_READBACK_MOVED"),
                 ("a verify-only rerun", "already", {"target_commitish": "e" * 40}, "PUBLISH_FIRST_PASS_MOVED"))
        for label, when, fields, action in cases:
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                if when == "already":
                    self.publish()
                    self.stub.releases[self.release_id].update(fields)
                elif when == "answer":
                    # An ordinary edit between the last pass's reads and the publication update.
                    self.stub.before["publish"] = lambda stub, fields=fields: stub.releases[self.release_id].update(
                        fields)

                def publishing(instance, released, payload, when=when, fields=fields):
                    answer = update(instance, released, payload)
                    if when == "readback" and payload.get("draft") is False:
                        self.stub.releases[released].update(fields)  # after the answer, before the readback
                    return answer
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", publishing):
                    receipt, _ = self.publish(expect=2 if when == "already" else 3)
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.stub.count("publish"), 1)
                reason = "names another tag" if "tag_name" in fields else "targets another commit than the candidate"
                self.assertIn(f"release {self.release_id} {reason}", receipt["observations"]["result"])
                self.assertNotIn("Reconcile the published release by hand", receipt["next_action"])
                self.assertEqual(receipt["next_action"], getattr(self.publisher, action))

    def test_an_unacknowledged_answer_that_shows_another_release_escalates(self):
        # GitHub's answer to the publication names no valid release ID, so the write is unacknowledged, and the
        # release's endpoint still reads as a draft. An answer that shows another tag or target gets the identity
        # escalation, never the advice to publish again once the draft is confirmed unchanged; one that shows this
        # run's release keeps it. When the assets also differ, the containment step gives the escalation and records
        # the revert as withheld.
        def swap(stub):
            asset = stub.releases[self.release_id]["assets"][0]
            stub.assets[asset].update({"data": b"swapped", "digest": None})
        cases = (("another target", {"target_commitish": "e" * 40}, False, "PUBLISH_ANSWER_MOVED"),
                 ("another tag", {"tag_name": "v9.9.9"}, False, "PUBLISH_ANSWER_MOVED"),
                 ("another tag, with changed assets", {"tag_name": "v9.9.9"}, True, "PUBLISH_ANSWER_MOVED"),
                 ("this run's release", {}, False, None))
        for label, fields, swapped, action in cases:
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")

                def answering(instance, released, payload, fields=fields, swapped=swapped):  # the update is not applied
                    if swapped:
                        swap(self.stub)
                    answer = {key: value for key, value in self.stub.releases[released].items() if key != "id"}
                    return answer | fields | {"draft": False}
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", answering):
                    receipt, _ = self.publish(expect=4)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.effects(receipt), [("publish", "unknown")] + (
                    [("revert-to-draft", "withheld")] if swapped else []))
                if action:
                    self.assertEqual(receipt["next_action"], getattr(self.publisher, action))
                else:
                    self.assertRegex(receipt["next_action"], "publish again only once it is confirmed to be an "
                                                             "unchanged draft")

    def test_a_failed_record_read_before_publication_does_not_hide_what_the_other_record_shows(self):
        # The first pass reads the release's own endpoint and the releases listing. When one read fails, a
        # contradiction that the other confirms (a second release naming the tag, or a record of another tag) decides
        # the refusal, with the failed read beside it; nothing is written.
        read, listing = self.publisher.GitHub.release, self.publisher.GitHub.releases_for_tag

        def endpoint_fails(instance, released):
            raise self.publisher.ApiError("GET", f"releases/{released}", 503)

        def listing_fails(instance, tag):
            raise self.publisher.ApiError("GET", "releases", 503)

        def endpoint_names_another_tag(instance, released):
            value = read(instance, released)
            return value | {"tag_name": "v9.9.9"} if value is not None else value
        cases = (("a second release in the listing", "release", endpoint_fails, None,
                  "not exactly the receipted", "GET releases/", "RECONCILE_RELEASES"),
                 ("another tag at the endpoint", "releases_for_tag", listing_fails, endpoint_names_another_tag,
                  "names another tag", "GET releases returned", "PUBLISH_FIRST_PASS_MOVED"))
        for label, failing, fails, shows, pattern, failed, action in cases:
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                if shows is None:
                    self.stub.add_release(target=self.fixture.candidate)
                self.stub.calls.clear()
                with contextlib.ExitStack() as stack:
                    stack.enter_context(unittest.mock.patch.object(self.publisher.GitHub, failing, fails))
                    if shows is not None:
                        stack.enter_context(unittest.mock.patch.object(self.publisher.GitHub, "release", shows))
                    receipt, stderr = self.publish(expect=2)
                self.assertRegex(stderr, pattern)
                self.assertIn(f"(a read also failed: {failed}", receipt["observations"]["result"])
                self.assertEqual(receipt["next_action"], getattr(self.publisher, action))
                self.assertEqual(self.effects(receipt), [])
                self.assertNotIn("publish", self.stub.calls)

        # A failed or absent endpoint read settles nothing. When one read fails and no record of the release was read
        # (the endpoint failing beside a listing that does not name the release, or reading as absent beside a failed
        # listing), the run escalates as for a release that was not read and claims nothing about it. An absent
        # endpoint beside a listing that was read and omits the release keeps the way out for the releases naming the
        # tag; when both reads fail, the run refuses on the first failed read, with no claim (an accepted limit).
        def listing_omits(instance, tag):
            return [release for release in listing(instance, tag) if release.get("id") != self.release_id]

        def endpoint_absent(instance, released):
            return None
        cases = (("the endpoint failing, a listing that omits the release", endpoint_fails, listing_omits, False,
                  "unread", "GET releases/"),
                 ("the endpoint failing, a listing that names only another release", endpoint_fails, listing_omits,
                  True, "unread", "GET releases/"),
                 ("the endpoint absent, the listing failing", endpoint_absent, listing_fails, False,
                  "unread", "GET releases returned"),
                 ("the endpoint absent, a listing that omits the release", endpoint_absent, listing_omits, False,
                  "reconcile", None),
                 ("both reads failing", endpoint_fails, listing_fails, False, "failed", None))
        for label, at_endpoint, in_listing, second, expected, failed in cases:
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                if second:
                    self.stub.add_release(target=self.fixture.candidate)
                self.stub.calls.clear()
                with unittest.mock.patch.object(self.publisher.GitHub, "release", at_endpoint), \
                        unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", in_listing):
                    receipt, stderr = self.publish(expect=2)
                result = receipt["observations"]["result"]
                self.assertEqual(receipt["status"], "refused")
                self.assertEqual(self.effects(receipt), [])
                self.assertNotIn("publish", self.stub.calls)
                if expected == "unread":
                    self.assertTrue(result.startswith(
                        f"on the run's first read: release {self.release_id} is not shown to be this run's "
                        f"publication, since the run's first read of it failed: {failed}"), result)
                    for claim in ("not exactly the receipted", "absent", "reading it back"):
                        self.assertNotIn(claim, result + stderr)
                    self.assertEqual(receipt["next_action"], self.publisher.UNREAD_ESCALATION)
                elif expected == "reconcile":
                    self.assertIn("not exactly the receipted", result)
                    self.assertEqual(receipt["next_action"], self.publisher.RECONCILE_RELEASES)
                else:  # the first failed read in the pass's order (the listing), with its readback next action
                    self.assertEqual(result, "GET releases returned HTTP 503")
                    self.assertEqual(receipt["next_action"],
                                     self.publisher.readback_action("publish", "then reconcile"))

    def test_a_failed_release_read_after_publication_does_not_hide_a_moved_tag(self):
        # After publication the tag moves off the candidate and every later read of the release's own endpoint fails.
        # The moved tag is reported first, with the failed read beside it, and no revert is sent; a failed endpoint
        # read alone leaves the run unknown, and it is never taken for a draft, not even when the listing, which may
        # lag the write, still shows one.
        read = self.publisher.GitHub.release
        cases = (("an acknowledged publication", None, True, 3, False),
                 ("an unknown publication", "drop-after", True, 4, False),
                 ("a verify-only rerun", "already", True, 2, False),
                 ("an acknowledged publication, the endpoint read failing alone", None, False, 4, False),
                 ("an unknown publication, the endpoint read failing alone", "drop-after", False, 4, False),
                 ("an acknowledged publication, the endpoint read failing beside a lagging listing", None, False, 4,
                  True))
        for label, publication, moves, expect, lags in cases:
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                state = {"armed": False, "skip": 0}

                def armed(stub, state=state, moves=moves):
                    if moves:
                        stub.tags[TAG] = {"sha": "e" * 40, "type": "commit"}
                    state["armed"] = True
                if publication == "already":
                    self.publish()
                    state["skip"] = 1  # the rerun's first read of the release decides its path

                    def failing(instance, released, state=state):
                        if state["skip"]:
                            state["skip"] -= 1
                            return read(instance, released)
                        armed(self.stub)  # the tag moves after the rerun's first pass
                        raise self.publisher.ApiError("GET", f"releases/{released}", 503)
                else:
                    if publication:
                        self.stub.faults["publish"] = publication
                    self.stub.before["publish"] = armed

                    def failing(instance, released, state=state):
                        if state["armed"]:
                            raise self.publisher.ApiError("GET", f"releases/{released}", 503)
                        return read(instance, released)
                with unittest.mock.patch.object(self.publisher.GitHub, "release", failing), \
                        self.listing_shows(draft=True) if lags else contextlib.nullcontext():
                    receipt, _ = self.publish(expect=expect)
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.stub.count("publish"), 1)
                result = receipt["observations"]["result"]
                self.assertNotIn("still reads as a draft", result)
                self.assertNotIn("still a draft", result)
                if moves:
                    self.assertIn(f"tag {TAG} peels to {'e' * 40}", result)
                    self.assertIn(f"(a read also failed: GET releases/{self.release_id} returned HTTP 503", result)
                    self.assertEqual(receipt["next_action"], "Reconcile the tag; promotion is withheld.")
                else:
                    lead = (f"publishing release {self.release_id} has an unknown outcome" if publication
                            else "after publication")
                    self.assertEqual(result, f"{lead}: release {self.release_id} is not shown to be this run's "
                                     f"publication, since reading it back failed: GET releases/{self.release_id} "
                                     "returned HTTP 503")
                    self.assertEqual(receipt["next_action"], self.publisher.UNREAD_ESCALATION)

    def test_a_failed_release_read_after_publication_does_not_hide_a_confirmed_asset_change(self):
        # The assets change before publication, and the read of the release after it fails. The confirmed change is
        # reported first, with the failed read beside it, and no revert is sent: the release's state is unread.
        def swap(stub):
            asset = stub.releases[self.release_id]["assets"][0]
            stub.assets[asset].update({"data": b"swapped", "digest": None})
        read = self.publisher.GitHub.release
        for label, publication, expect in (("an applied publication", None, 4), ("an unknown publication",
                                           "drop-after", 4), ("a verify-only rerun", "already", 2)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                state = {"armed": False, "skip": 0}
                if publication == "already":
                    self.publish()
                    swap(self.stub)
                    state.update(armed=True, skip=1)  # the rerun's first read of the release decides its path
                else:
                    if publication:
                        self.stub.faults["publish"] = publication
                    self.stub.before["publish"] = lambda stub, state=state: (swap(stub), state.update(armed=True))

                def failing(instance, released, state=state):
                    if state["armed"]:
                        if not state["skip"]:
                            raise self.publisher.ApiError("GET", f"releases/{released}", 503)
                        state["skip"] -= 1
                    return read(instance, released)
                with unittest.mock.patch.object(self.publisher.GitHub, "release", failing):
                    receipt, _ = self.publish(expect=expect)
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(receipt["next_action"], self.publisher.UNREAD_ESCALATION)
                result = receipt["observations"]["result"]
                self.assertIn("assets differ from the draft receipt", result)
                self.assertIn(f"release {self.release_id} is not shown to be this run's publication, since reading it "
                              "back failed: GET releases/", result)

    def test_an_answer_that_shows_another_release_is_judged_first_beside_changed_assets_and_an_unread_release(self):
        # The assets change before publication, and every read of the release after it fails. An answer that shows
        # another tag or target, by a field it carries, gets the escalation for an answer at once, `fail` once
        # acknowledged and `unknown` without a release ID, and the message names the answer, the change, and the
        # failed read. An answer that omits its tag, and a lost answer, show no other release: the escalation for a
        # release that was not read. No revert is sent in any case.
        def swap(stub):
            asset = stub.releases[self.release_id]["assets"][0]
            stub.assets[asset].update({"data": b"swapped", "digest": None})
        update, read = self.publisher.GitHub.update_release, self.publisher.GitHub.release
        reasons = {"tag_name": "names another tag", "target_commitish": "targets another commit than the candidate"}
        cases = (("acknowledged, another tag", {"tag_name": "v9.9.9"}, True, "fail", "PUBLISH_ANSWER_MOVED"),
                 ("acknowledged, another target", {"target_commitish": "e" * 40}, True, "fail", "PUBLISH_ANSWER_MOVED"),
                 ("no release ID, another tag", {"tag_name": "v9.9.9"}, False, "unknown", "PUBLISH_ANSWER_MOVED"),
                 ("no release ID, another target", {"target_commitish": "e" * 40}, False, "unknown",
                  "PUBLISH_ANSWER_MOVED"),
                 ("an answer that omits its tag", {"tag_name": None}, True, "unknown", "UNREAD_ESCALATION"),
                 ("a lost answer", None, None, "unknown", "UNREAD_ESCALATION"))
        for label, fields, acknowledged, status, action in cases:
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                state = {"armed": False}
                if fields is None:
                    self.stub.faults["publish"] = "drop-after"
                self.stub.before["publish"] = lambda stub, state=state: (swap(stub), state.update(armed=True))

                def answering(instance, released, payload, fields=fields, acknowledged=acknowledged):
                    answer = update(instance, released, payload)
                    if fields is None:
                        return answer
                    answer = {key: value for key, value in answer.items() if acknowledged or key != "id"}
                    return {key: value for key, value in (answer | fields).items() if value is not None}

                def failing(instance, released, state=state):
                    if state["armed"]:
                        raise self.publisher.ApiError("GET", f"releases/{released}", 503)
                    return read(instance, released)
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", answering), \
                        unittest.mock.patch.object(self.publisher.GitHub, "release", failing):
                    receipt, _ = self.publish(expect=self.publisher.EXIT[status])
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.effects(receipt), [("publish", "applied" if acknowledged else "unknown")])
                self.assertEqual((receipt["status"], receipt["next_action"]), (status, getattr(self.publisher, action)))
                result = receipt["observations"]["result"]
                self.assertIn("assets differ from the draft receipt", result)
                if action == "PUBLISH_ANSWER_MOVED":
                    assert fields is not None  # every moved case carries the field that moves it
                    (field, _), = fields.items()
                    self.assertIn(f"GitHub's answer to the update: release {self.release_id} {reasons[field]}", result)
                    self.assertIn(f"its own endpoint was not read (a read also failed: GET releases/{self.release_id} "
                                  "returned HTTP 503", result)
                else:
                    self.assertIn(f"release {self.release_id} is not shown to be this run's publication, since "
                                  "reading it back failed: GET releases/", result)

    def test_a_failed_asset_read_after_publication_does_not_hide_a_confirmed_release_contradiction(self):
        # After publication the release is marked a prerelease and the read of its assets fails: the confirmed
        # contradiction decides the run, with the failed read beside it. With no contradiction, the failed read leaves
        # the run unknown.
        update, listing = self.publisher.GitHub.update_release, self.publisher.GitHub.release_assets
        for label, prerelease, expect in (("a prerelease", True, 3), ("no contradiction", False, 4)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                published = []

                def publishing(instance, released, payload, prerelease=prerelease):
                    answer = update(instance, released, payload)
                    if payload.get("draft") is False:
                        published.append(True)
                        self.stub.releases[released]["prerelease"] = prerelease
                    return answer

                def failing(instance, released, published=published):
                    if published:
                        raise self.publisher.ApiError("GET", f"releases/{released}/assets", 503)
                    return listing(instance, released)
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", publishing), \
                        unittest.mock.patch.object(self.publisher.GitHub, "release_assets", failing):
                    receipt, _ = self.publish(expect=expect)
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.effects(receipt), [("publish", "applied")])
                result = receipt["observations"]["result"]
                if prerelease:
                    self.assertIn(f"release {self.release_id} is a prerelease (a read also failed: GET releases/",
                                  result)
                else:
                    self.assertEqual(result, f"GET releases/{self.release_id}/assets returned HTTP 503")

    def test_an_answer_contradiction_names_a_failed_read_beside_it(self):
        # GitHub's answer to the publication update shows a prerelease, and the releases listing, the release's own
        # endpoint, or both stop answering. The answer is GitHub's own record of this write and still reads as this
        # run's release, so it decides the run even with no later record read: the run fails with no revert, names
        # the failed reads beside it, and says to reconcile the published release by hand.
        update, read = self.publisher.GitHub.update_release, self.publisher.GitHub.release
        for label, listing, endpoint in (("the listing", True, False), ("every endpoint read", False, True),
                                         ("both", True, True)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                published = []

                def answering(instance, released, payload, listing=listing):
                    answer = update(instance, released, payload)
                    if payload.get("draft") is False:
                        published.append(released)
                        if listing:
                            self.stub.faults["list-releases"] = (503, {"message": "injected"})
                        return answer | {"prerelease": True}
                    return answer

                def reading(instance, released, endpoint=endpoint):
                    if published and endpoint:
                        raise self.publisher.ApiError("GET", f"releases/{released}", 503)
                    return read(instance, released)
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", answering), \
                        unittest.mock.patch.object(self.publisher.GitHub, "release", reading):
                    receipt, _ = self.publish(expect=3)
                result = receipt["observations"]["result"]
                self.assertEqual(receipt["status"], "fail")
                self.assertTrue(result.startswith("after publication: GitHub's answer to the update shows that "
                                                  f"release {self.release_id} is a prerelease (a read also failed: "),
                                result)
                if endpoint:
                    self.assertIn(f"GET releases/{self.release_id} returned HTTP 503", result)
                self.assertEqual(receipt["next_action"], "Reconcile the published release by hand; promotion is "
                                 "withheld.")
                self.assertEqual(self.effects(receipt), [("publish", "applied")])
                self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_failed_listing_read_before_publication_does_not_hide_a_changed_asset(self):
        # Before publication an asset changes and the last pass's listing read fails: the confirmed change decides the
        # refusal, with the failed read beside it, and nothing is written.
        asset = self.stub.releases[self.release_id]["assets"][0]
        self.stub.assets[asset].update({"data": b"swapped", "digest": None})
        listing, calls = self.publisher.GitHub.releases_for_tag, []

        def failing(instance, tag):
            calls.append(tag)
            if len(calls) == 2:  # the last pass before the write; the first read decided the path
                raise self.publisher.ApiError("GET", "releases", 503)
            return listing(instance, tag)
        with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", failing):
            receipt, _ = self.publish(expect=2)
        self.assertEqual(self.stub.count("publish"), 0)
        result = receipt["observations"]["result"]
        self.assertIn("differs from the manifest", result)
        self.assertIn("(a read also failed: GET releases returned HTTP 503)", result)

    def test_containment_does_not_wait_for_a_lagging_listing_or_tag(self):
        # Assets change in the window before publication. The revert follows the asset and endpoint reads at once: the
        # listing and tag reads, which poll until they show the write, come after it.
        def swap(stub):
            asset = stub.releases[self.release_id]["assets"][0]
            stub.assets[asset].update({"data": b"swapped", "digest": None})
        listing, update = self.publisher.GitHub.releases_for_tag, self.publisher.GitHub.update_release
        for label, tag_lags in (("the listing lags", False), ("the listing and the tag lag", True)):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.before["publish"] = swap
                events = []

                def reverting(instance, released, payload):
                    if payload.get("draft") is True:
                        events.append("revert")
                    return update(instance, released, payload)
                patches = [
                    unittest.mock.patch.object(self.publisher.GitHub, "update_release", reverting),
                    unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", lambda instance, tag: [
                        release | {"draft": True} for release in listing(instance, tag)]),
                    unittest.mock.patch.object(self.publisher.time, "sleep", events.append)]
                if tag_lags:
                    patches.append(unittest.mock.patch.object(self.publisher.GitHub, "tag", lambda instance, tag: None))
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    receipt, _ = self.publish(expect=3)
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
                self.assertEqual(events[:events.index("revert")], [])  # no poll before the revert

    def test_no_revert_reaches_a_record_that_no_longer_reads_as_this_publication(self):
        # An ordinary edit retargets the published record to another tag or commit and changes one of its assets. The
        # publisher sends no revert to it, whether the readback pass also sees the retarget (the pass's own read
        # withholds it, and no record is read again) or only the read just before the revert does.
        update, read = self.publisher.GitHub.update_release, self.publisher.GitHub.release
        for (label, pass_sees_it), (field, value) in itertools.product(
                (("the pass sees it", True), ("only the read before the revert sees it", False)),
                (("tag_name", "v9.9.9"), ("target_commitish", "0" * 40))):
            def retarget(release, field=field, value=value):
                release[field] = value
                self.stub.assets[release["assets"][0]].update({"data": b"another release's asset", "digest": None})
            with self.subTest(label, field=field):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                reads = []

                def publishing(instance, released, payload):
                    answer = update(instance, released, payload)
                    if payload.get("draft") is False:
                        reads.append("published")
                        release = self.stub.releases[released]
                        if pass_sees_it:
                            retarget(release)
                        else:  # the pass sees only the changed asset
                            self.stub.assets[release["assets"][0]].update({"data": b"changed", "digest": None})
                    return answer

                def reading(instance, released):
                    if reads:
                        reads.append("read")
                        if len(reads) == 3 and not pass_sees_it:  # the pass's endpoint read, then the one before
                            retarget(self.stub.releases[released])  # the revert
                    return read(instance, released)
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", publishing), \
                        unittest.mock.patch.object(self.publisher.GitHub, "release", reading):
                    receipt, stderr = self.publish(expect=4)
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
                reason = "names another tag" if field == "tag_name" else "targets another commit than the candidate"
                if pass_sees_it:
                    self.assertEqual(receipt["next_action"], self.publisher.PUBLISH_READBACK_MOVED)
                    self.assertIn("a record of it this run read no longer shows this run's publication, so the "
                                  f"publisher sent no revert: release {self.release_id} {reason}", stderr)
                    self.assertEqual(reads, ["published", "read"])  # the pass's read alone: none before a revert
                else:
                    self.assertEqual(receipt["next_action"], self.publisher.REVERT_CHECK_MOVED)
                    self.assertIn(f"the release is read again just before any revert, so the publisher sent no "
                                  f"revert: release {self.release_id} {reason}", stderr)
                release = self.stub.releases[self.release_id]
                self.assertEqual((release[field], release["draft"]), (value, False))

    def test_a_failed_read_before_the_revert_withholds_it(self):
        # The assets change after publication, and the read just before the revert fails: with the record's identity
        # unknown, no revert is sent.
        update, read, reads = self.publisher.GitHub.update_release, self.publisher.GitHub.release, []

        def publishing(instance, released, payload):
            answer = update(instance, released, payload)
            if payload.get("draft") is False:
                reads.append("published")
                release = self.stub.releases[released]
                self.stub.assets[release["assets"][0]].update({"data": b"changed", "digest": None})
            return answer

        def reading(instance, released):
            if reads:
                reads.append("read")
                if len(reads) == 3:  # the endpoint read of the pass, then the read before the revert
                    raise self.publisher.ApiError("GET", f"releases/{released}", reason="no response")
            return read(instance, released)
        with unittest.mock.patch.object(self.publisher.GitHub, "update_release", publishing), \
                unittest.mock.patch.object(self.publisher.GitHub, "release", reading):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "withheld")])
        self.assertEqual(receipt["next_action"], self.publisher.UNREAD_ESCALATION)
        self.assertIn(f"so the publisher sent no revert: release {self.release_id} is not shown to be this run's "
                      "publication, since reading it back failed", stderr)

    def test_publish_keeps_the_assets_and_leaves_latest_selection_off(self):
        before = list(self.stub.releases[self.release_id]["assets"])
        receipt, _ = self.publish()
        release = self.stub.releases[self.release_id]
        self.assertFalse(release["draft"])
        self.assertEqual(release["assets"], before)
        self.assertEqual(self.stub.last_update, {"draft": False, "make_latest": "false"})
        self.assertIsNone(self.stub.latest_id)
        self.assertEqual(receipt["kind"], "publication")
        self.assertEqual(receipt["identities"]["tag_object"], self.fixture.candidate)
        self.assertEqual(receipt["identities"]["tag_object_type"], "commit")
        self.assertIsNone(receipt["observations"]["latest_release_id"])
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.promote_accepts(receipt)

    def check_publish(self, receipts):
        """`check` for publish: the shared offline prologue alone, no token and no request."""
        before = list(self.stub.requests)
        status, _, stderr = self.run_cli("check", "--operation", "publish", *self.common()[6:],
                                         *sum((["--receipt", path] for path in receipts), []))
        self.assertEqual(self.stub.requests, before)
        return status, stderr

    def test_a_qualification_receipt_with_no_observations_refuses_offline(self):
        native, account, catalog = (dict(kind="native"), dict(kind="route", route="account_zip"),
                                    dict(kind="route", route="catalog"))
        for label, empty in (("native receipt", native), ("route receipt for route account_zip", account),
                             ("route receipt for route catalog", catalog)):
            with self.subTest(label):
                receipts = [self.draft] + [self.receipt(**spec, observations={} if spec is empty else None)
                                           for spec in (native, account, catalog)]
                status, stderr = self.check_publish(receipts)
                self.assertEqual(status, 2, stderr)
                self.assertRegex(stderr, f"the {label} has no observations")
        _, stderr = self.publish(expect=2, receipts=[self.draft, self.receipt("native", observations={}),
                                                     self.receipt("route", route="account_zip"),
                                                     self.receipt("route", route="catalog")])
        self.assertRegex(stderr, "the native receipt has no observations")
        self.assertNotIn("publish", self.stub.calls)

    def test_a_native_receipt_must_name_the_manifest_runtime_digest(self):
        runtime = self.fixture.manifest["runtime"]["sha256"]
        planted = "e" * 64 if runtime != "e" * 64 else "d" * 64
        cases = [
            ("missing", {"fixture": True}, "lacks a well-formed observations.runtime_sha256"),
            ("not a string", {"runtime_sha256": 7}, "lacks a well-formed observations.runtime_sha256"),
            ("uppercase", {"runtime_sha256": runtime.upper()}, "lacks a well-formed observations.runtime_sha256"),
            ("short", {"runtime_sha256": runtime[:63]}, "lacks a well-formed observations.runtime_sha256"),
            ("another runtime", {"runtime_sha256": planted}, "qualified another runtime than the manifest's"),
        ]
        for label, observations, pattern in cases:
            with self.subTest(label):
                receipts = [self.draft, self.receipt("native", observations=observations),
                            self.receipt("route", route="account_zip"), self.receipt("route", route="catalog")]
                status, stderr = self.check_publish(receipts)
                self.assertEqual(status, 2, stderr)
                self.assertRegex(stderr, f"the native receipt {pattern}")
                self.assertNotIn(planted, stderr)  # the receipt's own value is never repeated
        status, stderr = self.check_publish(self.publish_receipts(self.draft))
        self.assertEqual(status, 0, stderr)

    def test_publish_requires_every_passing_receipt(self):
        cases = [
            ("no native receipt", [self.draft, self.receipt("route", route="account_zip"),
                                   self.receipt("route", route="catalog")], "requires a passing native receipt"),
            ("account partial write", [self.draft, self.receipt("native"),
                                       self.receipt("route", status="unknown", route="account_zip"),
                                       self.receipt("route", route="catalog")],
             "route account_zip status is 'unknown'"),
            ("failed catalog route", [self.draft, self.receipt("native"), self.receipt("route", route="account_zip"),
                                      self.receipt("route", status="fail", route="catalog")],
             "route catalog status is 'fail'"),
            ("two native receipts", self.publish_receipts(self.draft) + [self.receipt("native")],
             "more than one native receipt"),
        ]
        for label, receipts, pattern in cases:
            with self.subTest(label):
                _, stderr = self.publish(expect=2, receipts=receipts)
                self.assertRegex(stderr, pattern)
        self.assertNotIn("publish", self.stub.calls)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_a_draft_receipt_for_another_release_refuses(self):
        record = json.loads(self.draft.read_text())
        record["identities"]["release_id"] = self.release_id + 50
        self.draft.write_text(json.dumps(record))
        _, stderr = self.publish(expect=2)
        self.assertRegex(stderr, "not exactly the receipted")
        self.assertNotIn("publish", self.stub.calls)

    def test_a_draft_changed_after_staging_refuses(self):
        name = sorted(self.fixture.assets())[0]
        (asset_id,) = [a for a in self.stub.releases[self.release_id]["assets"] if self.stub.assets[a]["name"] == name]
        self.stub.assets[asset_id]["data"] = b"swapped"
        self.stub.assets[asset_id]["digest"] = None
        receipt, stderr = self.publish(expect=2)
        self.assertRegex(stderr, "differs from the manifest")
        self.assertEqual(receipt["next_action"], self.publisher.RECONCILE_ASSET)
        self.assertNotIn("publish", self.stub.calls)

    def test_a_draft_missing_an_asset_names_staging(self):
        asset = self.stub.releases[self.release_id]["assets"].pop()
        del self.stub.assets[asset]
        receipt, stderr = self.publish(expect=2)
        self.assertRegex(stderr, f"release {self.release_id} lacks")
        self.assertEqual(receipt["next_action"], "Stage the missing assets first.")
        self.assertNotIn("publish", self.stub.calls)

    def test_latest_selection_fails_and_a_rerun_resumes_without_writing(self):
        self.stub.latest_override = self.release_id
        receipt, stderr = self.publish(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "selects release .* as latest")
        self.assertRegex(receipt["next_action"], "dispatch publish again")
        self.assertRegex(receipt["next_action"], "If no other release exists, escalate for a recorded")
        _, stderr = self.publish(expect=2)  # still selected: the verify-only rerun refuses, writing nothing
        self.assertRegex(stderr, "selects release")
        self.stub.latest_override = None
        receipt, _ = self.publish()
        self.assertEqual(self.stub.count("publish"), 1)
        self.assertEqual(self.effects(receipt), [("publish", "already-published")])
        self.promote_accepts(receipt)

    def test_a_verify_only_rerun_after_a_workflow_change_on_main_passes_on_readback(self):
        self.stub.latest_override = self.release_id
        receipt, _ = self.publish(expect=3)
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertRegex(receipt["next_action"], "whatever workflow changes main has taken meanwhile")
        change_workflows(self, self.fixture.repo)
        self.stub.latest_override = None
        receipt, _ = self.publish()
        self.assertEqual(self.stub.count("publish"), 1)
        self.assertEqual(self.effects(receipt), [("publish", "already-published")])
        self.assertIs(receipt["observations"]["workflows"]["workflows_match"], False)

    def test_a_pending_publish_write_refuses_while_main_has_other_workflow_files(self):
        change_workflows(self, self.fixture.repo)
        status, stdout, stderr = self.run_cli("check", "--operation", "publish", *self.common()[6:],
                                              *sum((["--receipt", p] for p in self.publish_receipts(self.draft)), []))
        self.assertEqual(status, 0, stderr)  # offline, check cannot tell a pending write from a readback
        self.assertIs(json.loads(stdout)["workflows_match"], False)
        receipt, stderr = self.publish(expect=2)
        self.assertRegex(stderr, "carries other .github/workflows files than the dispatched revision")
        assert_new_candidate(self, receipt["next_action"])
        self.assertEqual(receipt["status"], "refused")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_a_tag_replaced_after_staging_refuses_publication(self):
        self.annotate("a" * 40)
        staged, _ = self.stage()  # a rerun of the complete stage records the existing tag, writing nothing
        self.assertEqual(staged["identities"]["tag"]["tag_object"], "a" * 40)
        draft = self.save(staged, "draft-tagged.json")
        self.annotate("b" * 40)  # another tag object at the same candidate
        receipt, stderr = self.publish(expect=2, receipts=self.publish_receipts(draft))
        self.assertRegex(stderr, "not the tag object a{40} \\(tag\\) that the draft receipt records")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_a_tag_replaced_during_publication_fails_the_publication(self):
        self.annotate("a" * 40)
        staged, _ = self.stage()
        draft = self.save(staged, "draft-tagged.json")
        self.stub.before["publish"] = lambda stub: self.annotate("b" * 40)  # same candidate, another tag object
        receipt, stderr = self.publish(expect=3, receipts=self.publish_receipts(draft))
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "after publication, tag .* reads as b{40} \\(tag\\), not the tag object a{40} "
                                 "\\(tag\\) that the draft receipt records")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertNotIn("tag_object", receipt["identities"])
        # A verify-only rerun refuses the replaced tag before reading the release.
        receipt, stderr = self.publish(expect=2, receipts=self.publish_receipts(draft))
        self.assertRegex(stderr, "not the tag object a{40} \\(tag\\) that the draft receipt records")
        self.assertEqual(self.effects(receipt), [])

    def test_an_annotated_tag_created_during_a_tagless_publication_is_not_adopted(self):
        # With no tag in the draft receipt, the update creates a lightweight tag at the candidate, or takes the tag
        # that exists. A tag created in the window before the update at the candidate is recorded when it is
        # lightweight, as the update would create it; an annotated one is another writer's and fails the run.
        self.assertIsNone(json.loads(self.draft.read_text())["identities"]["tag"])
        with self.subTest("a lightweight tag at the candidate"):
            self.stub.before["publish"] = lambda stub: stub.tags.__setitem__(
                TAG, {"sha": self.fixture.candidate, "type": "commit"})
            receipt, _ = self.publish()
            self.assertEqual(self.effects(receipt), [("publish", "applied")])
            self.assertEqual((receipt["identities"]["tag_object"], receipt["identities"]["tag_object_type"]),
                             (self.fixture.candidate, "commit"))
        self.reset()
        staged, _ = self.stage()
        self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft-again.json")
        self.assertIsNone(staged["identities"]["tag"])
        with self.subTest("an annotated tag at the candidate"):
            self.stub.before["publish"] = lambda stub: self.annotate("d" * 40)
            receipt, stderr = self.publish(expect=3)
            self.assertEqual(receipt["status"], "fail")
            self.assertRegex(stderr, f"after publication, tag {re.escape(TAG)} reads as d{{40}} \\(tag\\), an "
                                     "annotated tag that the draft receipt does not record")
            self.assertEqual(receipt["next_action"], "Reconcile the tag; promotion is withheld.")
            self.assertEqual(self.effects(receipt), [("publish", "applied")])
            self.assertNotIn("tag_object", receipt["identities"])
            self.assertEqual(self.stub.count("unpublish"), 0)  # returning to draft contains no tag
            # A verify-only rerun refuses it the same way, and records it no more than the first run did.
            receipt, stderr = self.publish(expect=2)
            self.assertRegex(stderr, "an annotated tag that the draft receipt does not record")
            self.assertEqual(receipt["next_action"], "Reconcile the tag; promotion is withheld.")
            self.assertEqual(self.effects(receipt), [("publish", "already-published")])
            self.assertNotIn("tag_object", receipt["identities"])

    def test_a_tag_created_at_another_commit_during_a_tagless_publication_fails_it(self):
        self.stub.commits.add("c" * 40)
        self.stub.before["publish"] = lambda stub: stub.tags.__setitem__(TAG, {"sha": "c" * 40, "type": "commit"})
        receipt, stderr = self.publish(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, f"after publication, tag {re.escape(TAG)} peels to c{{40}}, not the candidate")
        self.assertEqual(receipt["next_action"], "Reconcile the tag; promotion is withheld.")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertNotIn("tag_object", receipt["identities"])

    # Lost races in the window from publish's last pass to its update: each is caught and never ends `pass`.
    def test_a_draft_retargeted_while_its_publication_answer_is_lost_escalates(self):
        self.stub.before["publish"] = lambda stub: stub.releases[self.release_id].update({"target_commitish": "e" * 40})
        original = self.publisher.GitHub.update_release

        def lost(instance, released, payload):
            answer = original(instance, released, payload)
            return {} if payload.get("draft") is False else answer  # an answer that names no release
        with unittest.mock.patch.object(self.publisher.GitHub, "update_release", lost):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, f"release {self.release_id} targets another commit than the candidate")
        self.assertEqual(receipt["next_action"], self.publisher.PUBLISH_READBACK_MOVED)
        # The answer names no release and shows no asset list; judged as a read of this release, it withholds the
        # revert.
        self.assertEqual(self.effects(receipt), [("publish", "unknown"), ("revert-to-draft", "withheld")])
        self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_draft_marked_prerelease_during_its_publication_fails_it(self):
        self.stub.before["publish"] = lambda stub: stub.releases[self.release_id].update({"prerelease": True})
        receipt, stderr = self.publish(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, f"GitHub's answer to the update shows that release {self.release_id} is a prerelease")
        self.assertEqual(receipt["next_action"], "Reconcile the published release by hand; promotion is withheld.")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_second_release_created_during_publication_fails_it(self):
        # A second release naming the tag, with this run's assets unchanged: no revert, and never `pass`.
        self.stub.before["publish"] = lambda stub: stub.add_release(target=self.fixture.candidate)
        receipt, stderr = self.publish(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, f"after publication: the releases naming {re.escape(TAG)} are \\[\\d+, "
                                 f"{self.release_id}\\], not exactly the receipted {self.release_id}")
        self.assertEqual(receipt["next_action"], self.publisher.RECONCILE_RELEASES)
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_draft_deleted_during_its_publication_never_passes(self):
        # Just before the update applies, the draft is deleted: GitHub answers the update 404, and the run refuses
        # with nothing written. Deleted while the update is in flight, after it applied and with its answer lost, the
        # release reads as absent, so the run ends `unknown` and escalates.
        with self.subTest("before the update applies"):
            self.stub.before["publish"] = lambda stub: stub.releases.pop(self.release_id)
            receipt, stderr = self.publish(expect=2)
            self.assertEqual(receipt["status"], "refused")
            self.assertRegex(stderr, f"the provider rejected publication: PATCH releases/{self.release_id} returned "
                                     "HTTP 404")
            self.assertEqual(receipt["next_action"], "Read the release back and reconcile before publishing again.")
            self.assertEqual(self.effects(receipt), [("publish", "rejected")])
        self.reset()
        staged, _ = self.stage()
        self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft-again.json")
        with self.subTest("while the update is in flight"):
            original = self.publisher.GitHub.update_release

            def applied_then_deleted(instance, released, payload):
                try:
                    return original(instance, released, payload)
                finally:
                    self.stub.releases.pop(released, None)
            self.stub.faults["publish"] = "drop-after"
            with unittest.mock.patch.object(self.publisher.GitHub, "update_release", applied_then_deleted):
                receipt, stderr = self.publish(expect=4)
            self.assertEqual(receipt["status"], "unknown")
            self.assertRegex(stderr, f"release {self.release_id} is not shown to be this run's publication, since "
                                     "it reads as absent")
            self.assertEqual(receipt["next_action"], self.publisher.UNREAD_ESCALATION)
            self.assertEqual(self.effects(receipt), [("publish", "unknown")])
            self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_lagging_second_draft_refuses_publication_and_names_the_recovery(self):
        self.stub.add_release(target=self.fixture.candidate)  # an earlier create that the listing showed only now
        receipt, stderr = self.publish(expect=2)
        self.assertRegex(stderr, f"not exactly the receipted {self.release_id}")
        self.assertIn("(Publisher, Recover, in docs/agents/release-unit.md)", receipt["next_action"])
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)

    def test_a_tag_that_appeared_after_a_tagless_draft_receipt_refuses_the_write(self):
        self.assertIsNone(json.loads(self.draft.read_text())["identities"]["tag"])
        self.annotate("d" * 40)  # a tag the publisher did not create, at the candidate
        receipt, stderr = self.publish(expect=2)
        self.assertRegex(stderr, "the draft receipt records no tag")
        self.assertRegex(receipt["next_action"], "run stage again")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def tag_changing_before_publish_rereads(self, change):
        """Run `change` during publish's checks, after its first read of the tag and before it reads the tag again."""
        original = self.publisher.require_workflows_match

        def checked_then_changed(workflows, candidate):
            original(workflows, candidate)
            change()
        return unittest.mock.patch.object(self.publisher, "require_workflows_match", checked_then_changed)

    def test_a_tag_that_appears_before_publish_rereads_it_refuses_a_tagless_draft_write(self):
        with self.tag_changing_before_publish_rereads(lambda: self.annotate("d" * 40)):
            receipt, stderr = self.publish(expect=2)
        self.assertRegex(stderr, f"tag {re.escape(TAG)} changed during publish's checks: "
                                 "it reads as d{40} \\(tag\\), not None")
        self.assertIn("keeping the new tag means running stage again", receipt["next_action"])
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_a_recorded_tag_that_moves_before_publish_rereads_it_refuses_the_write(self):
        self.annotate("a" * 40)
        staged, _ = self.stage()
        draft = self.save(staged, "draft-tagged.json")
        with self.tag_changing_before_publish_rereads(lambda: self.annotate("b" * 40)):
            receipt, stderr = self.publish(expect=2, receipts=self.publish_receipts(draft))
        self.assertRegex(stderr, f"tag {re.escape(TAG)} changed during publish's checks: "
                                 "it reads as b{40} \\(tag\\), not a{40} \\(tag\\)")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def swap_asset(self):
        """Replace the bytes of one of the draft's assets, as a writer with access could."""
        name = sorted(self.fixture.assets())[0]
        (asset_id,) = [a for a in self.stub.releases[self.release_id]["assets"] if self.stub.assets[a]["name"] == name]
        self.stub.assets[asset_id]["data"] = b"swapped"
        self.stub.assets[asset_id]["digest"] = None

    def reupload_asset(self):
        """Replace one of the draft's assets with the same bytes: it matches the manifest, but not the receipt."""
        name = sorted(self.fixture.assets())[0]
        assets = self.stub.releases[self.release_id]["assets"]
        (asset_id,) = [a for a in assets if self.stub.assets[a]["name"] == name]
        assets.remove(asset_id)
        data = self.stub.assets.pop(asset_id)["data"]
        self.stub.add_asset(self.release_id, name, data)

    def test_an_asset_reuploaded_with_the_same_bytes_is_not_the_receipted_asset(self):
        with self.subTest("before the write"):
            self.reupload_asset()
            receipt, stderr = self.publish(expect=2)
            self.assertRegex(stderr, f"release {self.release_id} no longer holds the receipted assets")
            self.assertEqual(receipt["next_action"], "Stage again and requalify the draft.")
            self.assertEqual(self.stub.count("publish"), 0)
        with self.subTest("during the write"):
            staged, _ = self.stage()  # a new draft receipt records the asset as it now is
            receipts = self.publish_receipts(self.save(staged, "draft-restaged.json"))
            self.stub.before["publish"] = lambda stub: self.reupload_asset()
            receipt, stderr = self.publish(expect=3, receipts=receipts)
            self.assertRegex(stderr, "no longer holds the receipted assets; it is a draft again")
            self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
            # Returned to draft, the re-uploaded asset keeps its new ID, so the same receipts cannot publish it.
            self.assertIn(self.publisher.REVERTED, receipt["next_action"])
            self.assertIn("An approved asset deleted and uploaded again has a new ID, so it is not the receipted one "
                          "even with the same bytes: that draft also needs stage again and requalification.",
                          self.publisher.REVERTED)

    def test_an_asset_changed_during_publish_s_checks_refuses_the_write(self):
        # The assets are read again just before the write: a change after the decision read is refused.
        original, reads = self.publisher.GitHub.release, []

        def release_then_swap(instance, release_id):
            result = original(instance, release_id)
            reads.append(release_id)
            if len(reads) == 1:  # the read that decides whether an earlier run published
                self.swap_asset()
            return result
        with unittest.mock.patch.object(self.publisher.GitHub, "release", release_then_swap):
            receipt, stderr = self.publish(expect=2)
        self.assertRegex(stderr, "differs from the manifest")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_the_tag_is_the_last_read_before_the_publication_write(self):
        # A tag that appears or changes while the draft's assets are read is refused before the write: an asset
        # changed after its read is contained by the revert after publication, but nothing contains a tag.
        self.stub.commits.add("c" * 40)
        cases = [("a tag appears at the candidate", None, lambda: self.annotate("d" * 40)),
                 ("a tag appears at another commit", None,
                  lambda: self.stub.tags.__setitem__(TAG, {"sha": "c" * 40, "type": "commit"})),
                 ("the recorded tag is replaced at the candidate", "tagged", lambda: self.annotate("b" * 40))]
        for label, draft, change in cases:
            with self.subTest(label):
                receipts = self.publish_receipts(self.tagged_draft() if draft else self.draft)
                original, done = self.publisher.GitHub.release_assets, []

                def assets_then_change(instance, release_id):
                    result = original(instance, release_id)
                    if not done:  # the write path's asset read: the tag read follows it
                        done.append(change())
                    return result
                with unittest.mock.patch.object(self.publisher.GitHub, "release_assets", assets_then_change):
                    receipt, stderr = self.publish(expect=2, receipts=receipts)
                self.assertRegex(stderr, f"tag {re.escape(TAG)} changed during publish's checks")
                self.assertEqual(self.effects(receipt), [])
                self.assertEqual(self.stub.count("publish"), 0)
                self.assertTrue(self.stub.releases[self.release_id]["draft"])
                self.stub.tags.pop(TAG, None)

    def test_assets_changed_during_publication_return_the_release_to_draft(self):
        self.stub.before["publish"] = lambda stub: self.swap_asset()
        receipt, stderr = self.publish(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "after publication, the release's assets differ from the draft receipt")
        self.assertRegex(stderr, "it is a draft again")
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
        self.assertEqual(self.stub.count("unpublish"), 1)
        self.assertIs(self.stub.last_update.get("draft"), True)
        self.assertEqual(set(self.stub.last_update), {"draft"})
        self.assertTrue(self.stub.releases[self.release_id]["draft"])
        self.assertIn("promotion is withheld", receipt["next_action"])
        self.assertNotIn("tag_object", receipt["identities"])

    def test_a_rejected_revert_ends_unknown_and_names_the_manual_draft(self):
        self.stub.before["publish"] = lambda stub: self.swap_asset()
        self.stub.faults["unpublish"] = (422, {"message": "rejected"})
        receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, "returning it to draft was rejected")
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "rejected")])
        self.assertFalse(self.stub.releases[self.release_id]["draft"])
        self.assertEqual(receipt["next_action"], self.publisher.MAKE_DRAFT_BY_HAND)
        self.assertIn("Promotion is withheld", receipt["next_action"])

    def test_a_revert_with_an_unknown_outcome_is_read_back(self):
        self.stub.before["publish"] = lambda stub: self.swap_asset()
        self.stub.faults["unpublish"] = "drop-before"  # not applied, and no answer
        receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, "still reads as published")
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "unknown")])
        self.assertEqual(self.stub.count("unpublish"), 1)
        self.assertEqual(receipt["next_action"], self.publisher.MAKE_DRAFT_BY_HAND)
        self.assertFalse(self.stub.releases[self.release_id]["draft"])

    def test_an_applied_revert_whose_answer_is_lost_still_ends_unknown(self):
        self.stub.before["publish"] = lambda stub: self.swap_asset()
        self.stub.faults["unpublish"] = "drop-after"  # applied, but no answer
        receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, "returning it to draft has an unknown outcome")
        self.assertNotRegex(stderr, "it is a draft again")
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "unknown"),
                                                 ("revert-to-draft-readback", "visible")])
        self.assertEqual(receipt["next_action"], self.publisher.MAKE_DRAFT_BY_HAND)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])
        self.assertEqual(self.stub.count("unpublish"), 1)

    def test_a_stale_draft_read_does_not_settle_an_unknown_revert(self):
        original = self.publisher.GitHub.release
        stale = []

        def first_read_stale(instance, release_id):
            release = original(instance, release_id)
            if "unpublish" in self.stub.calls and not stale:
                stale.append(True)
                return release | {"draft": True}  # the state before publication, served late
            return release

        self.stub.before["publish"] = lambda stub: self.swap_asset()
        self.stub.faults["unpublish"] = "drop-before"  # not applied, and no answer
        with unittest.mock.patch.object(self.publisher.GitHub, "release", first_read_stale):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertNotRegex(stderr, "it is a draft again")
        self.assertEqual(receipt["next_action"], self.publisher.MAKE_DRAFT_BY_HAND)
        self.assertFalse(self.stub.releases[self.release_id]["draft"])

    def test_an_interrupted_revert_ends_unknown_and_names_the_manual_draft(self):
        # Raised directly, and delivered as a signal: a signal that the revert's handler records keeps that handler's
        # outcome, since only a run that would pass is overridden by the signal the boundary recorded.
        original = self.publisher.GitHub.update_release
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in saved.items()])
        for label, interrupt in (("a raise", lambda: (_ for _ in ()).throw(KeyboardInterrupt())),
                                 ("a signal", lambda: signal.raise_signal(signal.SIGINT))):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.before["publish"] = lambda stub: self.swap_asset()

                def interrupted_revert(instance, release_id, payload, interrupt=interrupt):
                    if payload.get("draft") is True:
                        interrupt()
                    return original(instance, release_id, payload)
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", interrupted_revert):
                    receipt, stderr = self.publish(expect=4)
                self.assertEqual(receipt["status"], "unknown")
                self.assertRegex(stderr, "interrupted while returning it to draft")
                self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "sent")])
                self.assertEqual(receipt["next_action"], self.publisher.MAKE_DRAFT_BY_HAND)

    def test_a_swallowed_signal_stops_a_poll_before_its_next_wait(self):
        # The release's own endpoint still shows a draft after the publication update, so the poll would read it
        # READBACK_ATTEMPTS times. A finalizer swallows a signal during its first read: the poll stops before its
        # next wait, and the run ends interrupted, not with the still-draft conclusion the full poll would reach.
        publisher, original, reads = self.publisher, self.publisher.GitHub.release, []
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in saved.items()])

        class Finalized:
            def __del__(self):
                signal.raise_signal(signal.SIGINT)  # the handler runs here, and the finalizer swallows its exception
                sum(range(10))

        def stale(instance, release_id):
            value = original(instance, release_id)
            if "publish" in self.stub.calls and isinstance(value, dict):
                reads.append(release_id)
                if len(reads) == 1:
                    Finalized()
                    sum(range(10))
                return value | {"draft": True}
            return value
        with unittest.mock.patch.object(publisher.GitHub, "release", stale):
            receipt, _ = self.publish(expect=4)
        self.assertEqual(len(reads), 1)
        self.assertEqual(receipt["observations"]["result"], "the run was interrupted after a write was sent")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])

    def test_a_due_revert_stopped_by_a_signal_is_withheld(self):
        # The revert is due once a second read confirmed the change and the read just before it shows this run's
        # release. A signal swallowed earlier (then a second signal) stops it at its write, and a signal delivered at
        # that line stops it too: the run records the revert withheld, ends unknown, and names the manual draft.
        # Before it is due, a signal delivered during the second read of the assets or during that last read keeps
        # those reads' own outcomes: the change unconfirmed, or the identity unread. After the write, no revert is
        # recorded withheld.
        publisher, original = self.publisher, self.publisher.GitHub.release
        source, code = Path(self.fixture.publisher_path).read_text().splitlines(), publisher.return_to_draft.__code__

        def line(start):  # the line in `return_to_draft` that starts with `start`
            first = code.co_firstlineno
            return next(number for number, text in enumerate(source, 1) if number > first
                        and text.strip().startswith(start))
        write = line('entry, moved, answer = record.write("revert-to-draft"')
        lines = {"a delivered signal": write, "during the second read of the assets": line("confirm = Snapshot("),
                 "during the read just before the revert": line("current = gh.release(release_id)"),
                 "after the revert's write": line('lead = f"{why}; after returning it to draft"')}
        actions = {"during the second read of the assets": publisher.CONFIRM_BEFORE_REVERT,
                   "during the read just before the revert": publisher.UNREAD_ESCALATION}
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in saved.items()])

        class Finalized:
            def __del__(self):
                signal.raise_signal(signal.SIGINT)  # the handler runs here, and the finalizer swallows its exception
                sum(range(10))

        for label in ("a swallowed signal", *lines):
            with self.subTest(label):
                self.reset()
                staged, _ = self.stage()
                self.release_id, self.draft = staged["identities"]["release_id"], self.save(staged, "draft.json")
                self.stub.before["publish"] = lambda stub: self.swap_asset()
                swallowed, delivered = [], []

                def reading(instance, release_id):
                    if label == "a swallowed signal" and "publish" in self.stub.calls and not swallowed:
                        swallowed.append(True)
                        Finalized()
                        signal.raise_signal(signal.SIGTERM)  # the boundary is spent: this changes nothing
                        sum(range(10))
                    return original(instance, release_id)

                def local(frame, event, arg, target=lines.get(label)):
                    if event == "line" and frame.f_lineno == target and not delivered:
                        delivered.append(target)
                        os.kill(os.getpid(), signal.SIGINT)
                    return local
                with unittest.mock.patch.object(publisher.GitHub, "release", reading):
                    previous = sys.gettrace()  # a caller's tracer (coverage, a debugger) is restored, not cleared
                    installed = label in lines  # the swallowed signal needs no tracer, so none is installed or restored
                    if installed:
                        sys.settrace(lambda frame, event, arg: local if frame.f_code is code else None)
                    try:
                        receipt, stderr = self.publish(expect=4)
                    finally:
                        if installed:
                            sys.settrace(previous)
                self.assertEqual((swallowed, delivered), ([True], []) if label == "a swallowed signal"
                                 else ([], [lines[label]]))
                sent = label == "after the revert's write"
                self.assertEqual(self.stub.count("unpublish"), int(sent))
                self.assertEqual(self.effects(receipt), [("publish", "applied"),
                                                         ("revert-to-draft", "applied" if sent else "withheld")])
                self.assertEqual(receipt["status"], "unknown")
                if sent:
                    self.assertEqual(receipt["observations"]["result"],
                                     "the run was interrupted after a write was sent")
                    continue
                self.assertEqual(receipt["next_action"], actions.get(label, publisher.INTERRUPTED_BEFORE_REVERT))
                if label not in actions:
                    self.assertIn("the run was interrupted before the revert was sent, so the publisher sent no "
                                  "revert", receipt["observations"]["result"])

    def test_an_interrupted_revert_readback_ends_unknown_and_escalates(self):
        original = self.publisher.GitHub.release

        def interrupted_read(instance, release_id):
            if "unpublish" in self.stub.calls:
                raise KeyboardInterrupt()
            return original(instance, release_id)

        staged = {asset_id: dict(asset) for asset_id, asset in self.stub.assets.items()}
        for label, fault in (("applied", None), ("drop-before", "drop-before")):
            with self.subTest(label):
                self.stub.releases[self.release_id]["draft"] = True  # each case starts from the staged draft
                self.stub.tags.pop(TAG, None)
                self.stub.assets.update({asset_id: dict(asset) for asset_id, asset in staged.items()})
                self.stub.calls.clear()
                self.stub.before["publish"] = lambda stub: self.swap_asset()
                if fault:
                    self.stub.faults["unpublish"] = fault
                with unittest.mock.patch.object(self.publisher.GitHub, "release", interrupted_read):
                    receipt, stderr = self.publish(expect=4)
                self.assertEqual(receipt["status"], "unknown")
                self.assertIn(f"after returning it to draft: release {self.release_id} is not shown to be this run's "
                              "publication, since the run was interrupted while reading it", stderr)
                self.assertEqual(receipt["next_action"], self.publisher.UNREAD_ESCALATION)
                self.assertEqual(self.stub.count("unpublish"), 1)
                self.assertEqual(self.stub.releases[self.release_id]["draft"], fault is None)

    def test_a_release_absent_after_the_revert_is_not_reported_as_published(self):
        original = self.publisher.GitHub.release

        def absent(instance, release_id):
            return None if "unpublish" in self.stub.calls else original(instance, release_id)

        self.stub.before["publish"] = lambda stub: self.swap_asset()
        with unittest.mock.patch.object(self.publisher.GitHub, "release", absent):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertIn(f"after returning it to draft: release {self.release_id} is not shown to be this run's "
                      "publication, since it reads as absent", stderr)
        self.assertNotRegex(stderr, "still reads as published")
        self.assertEqual(receipt["next_action"], self.publisher.UNREAD_ESCALATION)

    def test_a_lagging_listing_after_publication_does_not_skip_the_revert(self):
        original = self.publisher.GitHub.releases_for_tag

        def lagging(instance, tag):
            releases = original(instance, tag)
            if "publish" in self.stub.calls:  # the listing still shows the release as a draft
                releases = [release | {"draft": True} for release in releases]
            return releases

        self.stub.before["publish"] = lambda stub: self.swap_asset()
        with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", lagging):
            receipt, stderr = self.publish(expect=3)
        self.assertRegex(stderr, "it is a draft again")
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def direct_read_shows_a_draft(self, always=False):
        """Make the release's own endpoint report a draft: after publication, or (`always`) on every read."""
        original = self.publisher.GitHub.release

        def direct_draft(instance, release_id):
            value = original(instance, release_id)
            if value is not None and (always or "publish" in self.stub.calls):
                value = value | {"draft": True}
            return value
        return unittest.mock.patch.object(self.publisher.GitHub, "release", direct_draft)

    DIRECT_DRAFT = "after publication, release [0-9]+ still reads as a draft at its own endpoint"

    def assert_unresolved_publication(self, receipt, stderr):
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, self.DIRECT_DRAFT)
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertNotEqual(receipt["observations"].get("release_state"), "published")
        self.assertEqual(receipt["next_action"], self.publisher.CONFIRM_PUBLICATION)

    def test_a_direct_read_that_still_shows_a_draft_leaves_publication_unknown(self):
        with self.direct_read_shows_a_draft():
            receipt, stderr = self.publish(expect=4)
        self.assert_unresolved_publication(receipt, stderr)

    def test_a_release_absent_at_its_own_endpoint_after_publication_is_named_absent(self):
        original = self.publisher.GitHub.release

        def absent(instance, release_id):
            return None if "publish" in self.stub.calls else original(instance, release_id)

        with unittest.mock.patch.object(self.publisher.GitHub, "release", absent):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, "after publication: release [0-9]+ is not shown to be this run's publication, since "
                         "it reads as absent")
        self.assertNotRegex(stderr, "still reads as a draft")
        self.assertEqual(receipt["next_action"], self.publisher.UNREAD_ESCALATION)

    def test_a_competing_return_to_draft_hidden_by_a_lagging_listing_is_not_a_pass(self):
        original_list, original_update, reverted = (self.publisher.GitHub.releases_for_tag,
                                                    self.publisher.GitHub.update_release, [])

        def lagging(instance, tag):  # the listing still shows the release as published
            releases = original_list(instance, tag)
            return [release | {"draft": False} for release in releases] if reverted else releases

        def update_then_competing_revert(instance, release_id, body):
            result = original_update(instance, release_id, body)
            if body.get("draft") is False:
                self.stub.releases[release_id]["draft"] = True
                reverted.append(True)
            return result

        with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", lagging), \
                unittest.mock.patch.object(self.publisher.GitHub, "update_release", update_then_competing_revert):
            receipt, stderr = self.publish(expect=4)
        self.assert_unresolved_publication(receipt, stderr)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_a_verify_only_rerun_whose_direct_read_shows_a_draft_refuses(self):
        self.publish()
        with self.direct_read_shows_a_draft(always=True):
            receipt, stderr = self.publish(expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertRegex(stderr, "release [0-9]+ is a draft at its own endpoint but published in the releases listing")
        self.assertEqual(receipt["next_action"], self.publisher.state_disagrees("publish"))
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 1)
        # Both reads agree that it is published when the rerun decides; its own endpoint then shows a draft (a
        # competing return to draft that the listing has not caught up with) through every readback.
        original, reads = self.publisher.GitHub.release, []

        def published_then_draft(instance, release_id):
            reads.append(release_id)
            value = original(instance, release_id)
            return value | {"draft": True} if len(reads) > 1 and value is not None else value
        with unittest.mock.patch.object(self.publisher.GitHub, "release", published_then_draft):
            receipt, stderr = self.publish(expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertRegex(stderr, self.DIRECT_DRAFT)
        self.assertEqual(self.effects(receipt), [("publish", "already-published")])
        self.assertEqual(self.stub.count("publish"), 1)

    def test_a_tag_that_no_longer_peels_after_publication_keeps_the_tag_next_action(self):
        self.stub.before["publish"] = lambda stub: self.annotate("b" * 40, "f" * 40, kind="tree")
        receipt, stderr = self.publish(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, f"after publication, tag {re.escape(TAG)} does not peel to a commit")
        self.assertEqual(receipt["next_action"], "Reconcile the tag; promotion is withheld.")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])

    def test_a_listing_that_lags_once_after_publication_is_read_again(self):
        # As every readback is: a listing that still shows the draft right after the write is read until it agrees.
        original, lagged = self.publisher.GitHub.releases_for_tag, []

        def lags_once(instance, tag):
            releases = original(instance, tag)
            if "publish" in self.stub.calls and not lagged:
                lagged.append(tag)
                return [release | {"draft": True} for release in releases]
            return releases
        with unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", lags_once):
            receipt, _ = self.publish()
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(lagged, [TAG])
        self.assertEqual(self.effects(receipt), [("publish", "applied")])

    def test_a_listing_that_lags_after_publication_is_named_as_disagreeing(self):
        with self.listing_shows(draft=True):
            receipt, stderr = self.publish(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "after publication: release [0-9]+ is published at its own endpoint but a draft in "
                                 "the releases listing")
        self.assertEqual(receipt["next_action"], self.publisher.state_disagrees("publish"))
        self.assertEqual(self.effects(receipt), [("publish", "applied")])

    def listing_shows(self, draft):
        """Make the releases listing show the receipted release with `draft`, whatever its own endpoint shows."""
        original = self.publisher.GitHub.releases_for_tag

        def lagging(instance, tag):
            return [release | {"draft": draft} for release in original(instance, tag)]
        return unittest.mock.patch.object(self.publisher.GitHub, "releases_for_tag", lagging)

    def tagged_draft(self):
        """Stage again once the tag exists, so that the draft receipt records it."""
        self.annotate("a" * 40)
        staged, _ = self.stage()
        return self.save(staged, "draft-tagged.json")

    def test_a_rerun_whose_listing_still_shows_a_draft_refuses_on_the_release_state(self):
        # The release's own endpoint and the listing decide together: a listing that lags behind an earlier
        # publication neither sends the publication write again nor refuses for a pending write's reasons.
        tagged = self.tagged_draft()
        self.publish(receipts=self.publish_receipts(tagged))
        writes = self.stub.count("publish")
        for label, draft, workflows in (("a tagged draft receipt", tagged, False),
                                        ("a tagless draft receipt", self.draft, False),
                                        ("a workflow change on main", tagged, True)):
            with self.subTest(label):
                if workflows:
                    change_workflows(self, self.fixture.repo)
                with self.listing_shows(draft=True):
                    receipt, stderr = self.publish(expect=2, receipts=self.publish_receipts(draft))
                self.assertEqual(receipt["status"], "refused")
                self.assertRegex(stderr, "release [0-9]+ is published at its own endpoint but a draft in the releases "
                                         "listing")
                self.assertNotRegex(stderr, "records no tag|carries other")
                self.assertEqual(receipt["next_action"], self.publisher.state_disagrees("publish"))
                self.assertEqual(self.effects(receipt), [])
                self.assertEqual(self.stub.count("publish"), writes)

    def test_a_draft_that_the_listing_shows_as_published_refuses_before_the_write(self):
        with self.listing_shows(draft=False):
            receipt, stderr = self.publish(expect=2)
        self.assertRegex(stderr, "release [0-9]+ is a draft at its own endpoint but published in the releases listing")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_the_release_s_own_endpoint_is_part_of_the_last_read_before_the_write(self):
        # Both reads show the draft when the run decides to write; an earlier run publishes it before the last read,
        # and the listing keeps lagging. The endpoint, read again, withholds a second publication write.
        tagged = self.tagged_draft()
        self.publish(receipts=self.publish_receipts(tagged))
        original, reads = self.publisher.GitHub.release, []

        def first_read_lags(instance, release_id):
            reads.append(release_id)
            value = original(instance, release_id)
            return value | {"draft": True} if len(reads) == 1 and value is not None else value
        with self.listing_shows(draft=True), \
                unittest.mock.patch.object(self.publisher.GitHub, "release", first_read_lags):
            receipt, stderr = self.publish(expect=2, receipts=self.publish_receipts(tagged))
        self.assertRegex(stderr, "release [0-9]+ is published at its own endpoint but a draft in the releases listing")
        self.assertEqual(receipt["next_action"], self.publisher.state_disagrees("publish"))
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 1)

    def test_each_release_record_is_checked_in_full_before_the_publication_write(self):
        # An edit that only one of the two records shows yet (the other lags) withholds the write, whichever it is.
        for record in ("endpoint", "listing"):
            for label, fields, pattern in self.RECORD_EDITS:
                with self.subTest(record=record, edit=label):
                    self.stub.releases[self.release_id]["draft"] = True  # each case starts from the staged draft
                    self.stub.tags.pop(TAG, None)
                    self.stub.calls.clear()
                    with self.record_shows(record, **fields):
                        receipt, stderr = self.publish(expect=2)
                    self.assertRegex(stderr, f"(release|draft) {self.release_id} {pattern}")
                    self.assertEqual(self.effects(receipt), [])
                    self.assertEqual(self.stub.count("publish"), 0)
                    self.assertTrue(self.stub.releases[self.release_id]["draft"])
                    self.assertNotIn(TAG, self.stub.tags)

    def test_a_listing_edit_between_the_first_and_last_pass_withholds_the_write(self):
        # The first pass reads matching records; every later read of the listing shows a prerelease that the release's
        # own endpoint does not show yet. The last pass before the write still judges the listing's record in full, so
        # the write is never sent.
        with self.record_shows("listing", skip=1, prerelease=True):
            receipt, stderr = self.publish(expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertRegex(stderr, f"release {self.release_id} is a prerelease")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_a_release_record_that_differs_after_the_publication_write_fails_it(self):
        original = self.publisher.GitHub.update_release

        def answer_shows_a_prerelease(instance, release_id, payload):
            return original(instance, release_id, payload) | {"prerelease": True}
        cases = (("its own endpoint", "after publication: ", lambda: self.record_shows(
                      "endpoint", after="publish", prerelease=True)),
                 ("the releases listing", "after publication: ", lambda: self.record_shows(
                      "listing", after="publish", prerelease=True)),
                 ("the update's answer", "after publication: GitHub's answer to the update shows that ",
                  lambda: unittest.mock.patch.object(self.publisher.GitHub, "update_release",
                                                     answer_shows_a_prerelease)))
        for label, prefix, shows in cases:
            with self.subTest(label):
                self.stub.releases[self.release_id]["draft"] = True  # each case starts from the staged draft
                self.stub.tags.pop(TAG, None)
                self.stub.calls.clear()
                with shows():
                    receipt, stderr = self.publish(expect=3)
                self.assertEqual(receipt["status"], "fail")
                self.assertRegex(stderr, f"{prefix}release {self.release_id} is a prerelease")
                self.assertEqual(self.effects(receipt), [("publish", "applied")])
                self.assertEqual(self.stub.count("publish"), 1)
                self.assertEqual(self.stub.count("unpublish"), 0)
                self.assertNotIn("release_state", receipt["observations"])

    def test_the_publication_receipt_records_the_tag_its_final_pass_read(self):
        # The draft receipt records no tag, so the write creates it: the receipt's tag observation is the final
        # pass's read, the tag it binds, not the absent tag read at entry.
        self.assertIsNone(json.loads(Path(self.draft).read_text())["identities"].get("tag"))
        receipt, _ = self.publish()
        observed = receipt["observations"]["tag"]
        self.assertIsNotNone(observed)
        self.assertEqual((observed["tag_object"], observed["tag_object_type"]),
                         (receipt["identities"]["tag_object"], receipt["identities"]["tag_object_type"]))

    def test_an_update_answer_that_shows_a_draft_leaves_the_decision_to_the_endpoint(self):
        original = self.publisher.GitHub.update_release

        def nothing_stored(instance, release_id, payload):
            return dict(self.stub.release_json(release_id))  # GitHub answers with the draft, unchanged

        def answer_shows_a_draft(instance, release_id, payload):
            return original(instance, release_id, payload) | {"draft": True}
        # While the endpoint still shows a draft, a stale read and a real draft look the same: unknown, no revert.
        # Once it shows the release published, the answer contradicts the write: fail.
        for label, answer, status, pattern in (
                ("the endpoint still shows a draft", nothing_stored, "unknown",
                 f"release {self.release_id} still reads as a draft at its own endpoint"),
                ("the endpoint shows it published", answer_shows_a_draft, "fail",
                 f"after publication: GitHub's answer to the update shows that release {self.release_id} ")):
            with self.subTest(label):
                self.stub.releases[self.release_id]["draft"] = True
                self.stub.tags.pop(TAG, None)
                self.stub.calls.clear()
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", answer):
                    receipt, stderr = self.publish(expect=self.publisher.EXIT[status])
                self.assertEqual(receipt["status"], status)
                self.assertRegex(stderr, pattern)
                self.assertEqual(self.effects(receipt), [("publish", "applied")])
                self.assertEqual(self.stub.count("unpublish"), 0)

    def unresolved_publication(self, swap=True):
        """The publication update applies and its answer is lost; the release's own endpoint keeps showing a draft."""
        if swap:  # a writer in the owner-accepted window, between the last read and the update
            self.stub.before["publish"] = lambda stub: self.swap_asset()
        self.stub.faults["publish"] = "drop-after"
        return self.direct_read_shows_a_draft()

    def test_an_unresolved_publication_with_changed_assets_says_it_may_be_public(self):
        with self.unresolved_publication():
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, "has an unknown outcome, it still reads as a draft, and its assets differ from the "
                                 "draft receipt")
        self.assertEqual(receipt["next_action"], self.publisher.MAY_BE_PUBLIC)
        self.assertEqual(self.effects(receipt), [("publish", "unknown")])
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertFalse(self.stub.releases[self.release_id]["draft"])  # published, with the changed asset

    def test_an_unresolved_publication_with_its_receipted_assets_keeps_its_next_action(self):
        with self.unresolved_publication(swap=False):
            receipt, stderr = self.publish(expect=4)
        self.assertRegex(stderr, "has an unknown outcome and it still reads as a draft")
        self.assertEqual(receipt["next_action"], "Read the release back again; publish again only once it is "
                                                 "confirmed to be an unchanged draft.")
        self.assertEqual(self.effects(receipt), [("publish", "unknown")])
        self.assertEqual(self.stub.count("unpublish"), 0)

    def test_an_unresolved_publication_whose_asset_read_fails_stays_unknown(self):
        original = self.publisher.GitHub.release_assets

        def failing(instance, release_id):
            if "publish" in self.stub.calls:
                raise self.publisher.ApiError("GET", f"releases/{release_id}/assets", 502)
            return original(instance, release_id)
        with self.unresolved_publication(), \
                unittest.mock.patch.object(self.publisher.GitHub, "release_assets", failing):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, "returned HTTP 502")
        self.assertEqual(self.effects(receipt), [("publish", "unknown")])
        self.assertEqual(self.stub.count("unpublish"), 0)

    def test_a_signal_while_the_receipt_is_written_still_leaves_it(self):
        # Once the run has its outcome, SIGTERM and SIGINT are ignored until the receipt is written: the run exits by
        # its status, never by the signal, and the receipt records that status. Each case runs in a child process,
        # since a signal that is not ignored would end this one.
        for signum in (signal.SIGTERM, signal.SIGINT):
            for where in ("serializing", "writing"):
                with self.subTest(signal=signum.name, where=where):
                    self.stub.releases[self.release_id]["draft"] = True  # each case publishes the staged draft
                    self.stub.tags.pop(TAG, None)
                    out = self.tmp / f"publish-receipt-{signum.name}-{where}.json"
                    args = ["publish", *self.common(), "--receipt-out", out]
                    for path in self.publish_receipts(self.draft):
                        args += ["--receipt", path]
                    self.assertEqual(self.run_in_child(args, lambda: self.signal_at_receipt(signum, where)), 0)
                    self.assertEqual(json.loads(out.read_text())["status"], "pass")

    def run_in_child(self, args, inject):
        """Run main in a forked child after `inject()`; return its exit status, failing if a signal ended it."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # the stub serves from a thread
            pid = os.fork()
        if pid == 0:
            code = 99
            try:
                null = os.open(os.devnull, os.O_WRONLY)
                os.dup2(null, 1)
                os.dup2(null, 2)
                # Python's own dispositions, unblocked, whatever this process inherited (a background job ignores
                # SIGINT; a caller may block both), so that a signal the publisher leaves unhandled interrupts the
                # child rather than being ignored or held.
                signal.signal(signal.SIGINT, signal.default_int_handler)
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT, signal.SIGTERM})
                inject()
                code = self.publisher.main([str(arg) for arg in args])
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        self.assertFalse(os.WIFSIGNALED(status), "the signal ended the run before its receipt")
        return os.WEXITSTATUS(status)

    def test_signals_due_as_finalization_begins_are_absorbed(self):
        # The signals' handlers become due together just after the outcome is decided, so they run at the first check
        # point of finalization, one after the other: the run keeps its outcome. Two different signals due at once
        # are the case where absorbing the first must not leave the second free to end the run.
        for signums in ((signal.SIGTERM,), (signal.SIGINT,), (signal.SIGINT, signal.SIGTERM)):
            name = "-".join(signum.name for signum in signums)
            with self.subTest(signals=name):
                self.stub.releases[self.release_id]["draft"] = True
                self.stub.tags.pop(TAG, None)
                out = self.tmp / f"publish-receipt-due-{name}.json"
                args = ["publish", *self.common(), "--receipt-out", out]
                for path in self.publish_receipts(self.draft):
                    args += ["--receipt", path]

                def inject(signums=signums):
                    original = self.publisher.finish

                    def signals_due(*arguments):
                        # Held back while they arrive, then released at once: every handler is due together.
                        signal.pthread_sigmask(signal.SIG_BLOCK, signums)
                        for signum in signums:
                            os.kill(os.getpid(), signum)
                        signal.pthread_sigmask(signal.SIG_UNBLOCK, signums)
                        return original(*arguments)
                    self.publisher.finish = signals_due
                self.assertEqual(self.run_in_child(args, inject), 0)
                self.assertEqual(json.loads(out.read_text())["status"], "pass")

    def test_a_signal_while_main_records_the_outcome_still_leaves_a_receipt(self):
        # The signal arrives inside main's handling of a failed read, before the outcome is complete: the run ends
        # interrupted, with a receipt.
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum.name):
                self.stub.faults["get-release"] = True  # the stub serves from this process: each child spends it
                out = self.tmp / f"publish-receipt-recording-{signum.name}.json"
                args = ["publish", *self.common(), "--receipt-out", out]
                for path in self.publish_receipts(self.draft):
                    args += ["--receipt", path]

                def inject(signum=signum):
                    original = self.publisher.readback_action

                    def signalling(*arguments):
                        os.kill(os.getpid(), signum)
                        return original(*arguments)
                    self.publisher.readback_action = signalling
                self.assertEqual(self.run_in_child(args, inject), 2)
                receipt = json.loads(out.read_text())
                self.assertEqual(receipt["status"], "refused")
                self.assertRegex(receipt["observations"]["result"], "interrupted before any write")

    def signal_at_receipt(self, signum, where):
        """In a forked child: send `signum` to this process while main serializes or writes the receipt."""
        if where == "serializing":
            original = self.publisher.Record.receipt

            def receipt(record, *args, **kwargs):
                os.kill(os.getpid(), signum)
                return original(record, *args, **kwargs)
            self.publisher.Record.receipt = receipt
        else:
            original_write = Path.write_text

            def write_text(path, *args, **kwargs):
                if path.name.startswith("publish-receipt-"):
                    os.kill(os.getpid(), signum)
                return original_write(path, *args, **kwargs)
            Path.write_text = write_text

    def test_a_receipt_that_cannot_be_written_ends_without_a_traceback(self):
        original, before = Path.write_text, dispositions()

        def full(path, *args, **kwargs):
            if path.name == "publish-receipt-full.json":
                raise OSError(28, "No space left on device")
            return original(path, *args, **kwargs)
        args = ["publish", *self.common(), "--receipt-out", self.tmp / "publish-receipt-full.json"]
        for path in self.publish_receipts(self.draft):
            args += ["--receipt", path]
        with unittest.mock.patch.object(Path, "write_text", full), self.actions():
            status, stdout, stderr = self.run_cli(*args)
        self.assertEqual(status, self.publisher.EXIT["fail"], "a pass without its receipt is not a success")
        self.assertIn("fork-release publish: the receipt could not be written: OSError", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("No space left", stderr + stdout)
        self.assertEqual(json.loads(stdout)["status"], "pass")
        self.assertEqual(self.stub.count("publish"), 1)
        self.assertEqual(dispositions(), before)

    def test_changed_assets_are_contained_first_whatever_the_direct_read_shows(self):
        self.stub.before["publish"] = lambda stub: self.swap_asset()
        with self.direct_read_shows_a_draft():
            receipt, stderr = self.publish(expect=3)
        self.assertRegex(stderr, "it is a draft again")
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])

    def test_a_second_release_after_publication_does_not_skip_the_revert(self):
        def swap_and_compete(stub):
            self.swap_asset()
            stub.add_release(target=self.fixture.candidate)

        self.stub.before["publish"] = swap_and_compete
        receipt, stderr = self.publish(expect=3)
        self.assertRegex(stderr, "it is a draft again")
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_a_returned_draft_with_its_receipted_assets_again_publishes_on_the_same_receipts(self):
        self.annotate("a" * 40)
        staged, _ = self.stage()
        receipts = self.publish_receipts(self.save(staged, "draft-tagged.json"))
        extra = []
        self.stub.before["publish"] = lambda stub: extra.append(stub.add_asset(self.release_id, "extra.bin", b"x"))
        receipt, _ = self.publish(expect=3, receipts=receipts)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
        self.assertIn("Then, if the draft receipt recorded the tag, publish again on the same receipts; otherwise",
                      receipt["next_action"])
        receipt, stderr = self.publish(expect=2, receipts=receipts)  # refused while the assets differ
        self.assertRegex(stderr, "unapproved asset")
        self.stub.releases[self.release_id]["assets"].remove(extra[0])  # reconciled by hand
        del self.stub.assets[extra[0]]
        receipt, _ = self.publish(receipts=receipts)
        self.assertEqual(self.effects(receipt), [("publish", "applied")])

    def test_a_returned_tagless_draft_refuses_the_same_receipts(self):
        # With no tag in the draft receipt, the publication created it, and the revert leaves it: once the assets are
        # reconciled, the same receipts refuse the tag they do not record, and the next action is to stage again.
        self.assertIsNone(json.loads(self.draft.read_text())["identities"]["tag"])
        extra = []
        self.stub.before["publish"] = lambda stub: extra.append(stub.add_asset(self.release_id, "extra.bin", b"x"))
        receipt, _ = self.publish(expect=3)
        self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
        self.assertIn("otherwise, since the publication created the tag, stage again and requalify",
                      receipt["next_action"])
        self.stub.releases[self.release_id]["assets"].remove(extra[0])  # reconciled by hand
        del self.stub.assets[extra[0]]
        self.stub.calls.clear()
        receipt, stderr = self.publish(expect=2)
        self.assertRegex(stderr, "the draft receipt records no tag")
        self.assertRegex(receipt["next_action"], "run stage again")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.stub.count("publish"), 0)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])

    def test_a_verify_only_rerun_that_finds_other_assets_writes_nothing_and_names_the_manual_draft(self):
        receipt, _ = self.publish()
        self.swap_asset()
        receipt, stderr = self.publish(expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertRegex(stderr, "the release's assets differ from the draft receipt")
        self.assertEqual(self.effects(receipt), [("publish", "already-published")])
        self.assertEqual(self.stub.count("unpublish"), 0)
        self.assertFalse(self.stub.releases[self.release_id]["draft"])
        self.assertEqual(receipt["next_action"], self.publisher.MAKE_DRAFT_BY_HAND)

    def test_the_tag_staging_recorded_is_the_tag_publication_records(self):
        self.annotate("a" * 40)
        staged, _ = self.stage()
        receipt, _ = self.publish(receipts=self.publish_receipts(self.save(staged, "draft-tagged.json")))
        self.assertEqual((receipt["identities"]["tag_object"], receipt["identities"]["tag_object_type"]),
                         ("a" * 40, "tag"))

    def test_an_unknown_publication_is_read_back_and_a_rerun_resumes(self):
        self.stub.faults["publish"] = "drop-after"
        receipt, _ = self.publish()
        self.assertEqual(self.stub.count("publish"), 1)
        self.assertEqual(self.effects(receipt), [("publish", "unknown")])
        receipt, _ = self.publish()
        self.assertEqual(self.stub.count("publish"), 1)
        self.assertEqual(self.effects(receipt), [("publish", "already-published")])

    def test_an_unknown_publication_that_still_reads_as_a_draft_stops_unknown(self):
        self.stub.faults["publish"] = "drop-before"
        receipt, _ = self.publish(expect=4)
        self.assertEqual(self.stub.count("publish"), 1)
        self.assertTrue(self.stub.releases[self.release_id]["draft"])
        self.assertEqual(receipt["status"], "unknown")

    def test_an_unknown_publication_whose_readback_fails_stays_unknown(self):
        self.stub.faults["publish"] = "drop-after"
        # Reads of the release fail from the write on; the run read it before the write to decide its path.
        self.stub.before["publish"] = lambda stub: stub.faults.__setitem__("get-release", True)
        receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, "reading it back failed")

    def test_an_unreadable_listing_after_publication_is_unknown(self):
        self.stub.before["publish"] = lambda stub: stub.faults.__setitem__("list-releases", "garbage")
        receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertRegex(stderr, "unreadable response body")

    def test_an_unexpected_error_after_a_write_still_leaves_an_unknown_receipt(self):
        def broken(instance):
            raise KeyError("object")
        with unittest.mock.patch.object(self.publisher.GitHub, "latest_release_id", broken):
            receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        self.assertRegex(receipt["observations"]["result"], "unexpected KeyError")
        self.assertNotIn("Traceback", stderr)

    def test_an_unreadable_publication_response_is_read_back(self):
        self.stub.faults["publish"] = "garbage"
        receipt, _ = self.publish()
        self.assertEqual(self.stub.count("publish"), 1)
        self.assertEqual(self.effects(receipt), [("publish", "unknown")])

    def test_a_published_release_that_differs_from_the_draft_receipt_refuses(self):
        self.publish()
        name = sorted(self.fixture.assets())[0]
        (asset_id,) = [a for a in self.stub.releases[self.release_id]["assets"] if self.stub.assets[a]["name"] == name]
        self.stub.assets[asset_id]["data"] = b"swapped"
        self.stub.assets[asset_id]["digest"] = None
        _, stderr = self.publish(expect=2)
        self.assertRegex(stderr, "differs from the manifest")
        self.assertEqual(self.stub.count("publish"), 1)

    def test_a_null_latest_release_answer_is_a_failed_read_not_an_absent_release(self):
        self.stub.faults["latest"] = (200, None)
        receipt, stderr = self.publish(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertRegex(stderr, "releases/latest returned a null body")
        self.assertEqual(self.effects(receipt), [("publish", "applied")])
        # A verify-only rerun that reads the same answer writes nothing and refuses.
        receipt, _ = self.publish(expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertEqual(self.stub.count("publish"), 1)
        del self.stub.faults["latest"]
        receipt, _ = self.publish()
        self.assertIsNone(receipt["observations"]["latest_release_id"])

    def interrupting_cleanup(self, interrupt):
        """Interrupt the run once, just after the publisher's scratch directory is removed."""
        original = tempfile.TemporaryDirectory.__exit__
        fired = []

        def exit_(instance, *exc):
            result = original(instance, *exc)
            if not fired and os.path.basename(instance.name).startswith("cul-publish-"):
                fired.append(True)
                interrupt()
            return result
        return unittest.mock.patch.object(tempfile.TemporaryDirectory, "__exit__", exit_)

    def test_an_interruption_during_scratch_cleanup_still_leaves_a_receipt(self):
        def terminate():
            os.kill(os.getpid(), signal.SIGTERM)

        def interrupt():
            raise KeyboardInterrupt()

        before = dispositions()
        for label, fire in (("SIGTERM", terminate), ("interrupt", interrupt)):
            with self.subTest(label, write="sent"):
                self.stub.releases[self.release_id]["draft"] = True  # each case starts from the staged draft
                self.stub.tags.pop(TAG, None)
                writes = self.stub.count("publish")
                with self.interrupting_cleanup(fire):
                    receipt, _ = self.publish(expect=4)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.stub.count("publish"), writes + 1)
                self.assertRegex(receipt["observations"]["result"], "interrupted after a write was sent")
            with self.subTest(label, write="none"):
                # The release is published now: this run only reads it back.
                with self.interrupting_cleanup(fire):
                    receipt, _ = self.publish(expect=2)
                self.assertEqual(receipt["status"], "refused")
                self.assertEqual(self.stub.count("publish"), writes + 1)
                self.assertRegex(receipt["observations"]["result"], "interrupted before any write")
        self.assertEqual(dispositions(), before)

    def test_an_interrupted_publication_leaves_an_unknown_receipt(self):
        original = self.publisher.GitHub.update_release

        def interrupt(instance, *args, **kwargs):
            result = original(instance, *args, **kwargs)
            raise KeyboardInterrupt()

        def terminate(instance, *args, **kwargs):
            result = original(instance, *args, **kwargs)
            os.kill(os.getpid(), signal.SIGTERM)
            return result

        before = dispositions()
        for label, patched in (("interrupt", interrupt), ("SIGTERM", terminate)):
            with self.subTest(label):
                self.stub.releases[self.release_id]["draft"] = True  # each case starts from the staged draft:
                self.stub.tags.pop(TAG, None)  # a draft has no tag; publication creates it
                with unittest.mock.patch.object(self.publisher.GitHub, "update_release", patched):
                    receipt, _ = self.publish(expect=4)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.effects(receipt), [("publish", "sent")])
                self.assertRegex(receipt["observations"]["result"], "interrupted after a write was sent")
        self.assertEqual(dispositions(), before)


class CaseEnvironmentTest(unittest.TestCase):
    def test_inherited_proxies_and_github_variables_are_dropped(self):
        inherited = {"HTTP_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "ALL_PROXY": "x",
                     "no_proxy": "example.invalid", "GITHUB_ACTIONS": "true", "PATH": "/usr/bin"}
        self.assertEqual(case_environment(inherited), {"PATH": "/usr/bin", "GITHUB_TOKEN": TOKEN})


# --------------------------------------------------------------------------
# promote


class PromoteTest(PublisherCase):
    def setUp(self):
        super().setUp()
        self.prepare()

    def prepare(self):
        receipt, _ = self.stage()
        self.release_id = receipt["identities"]["release_id"]
        draft = self.save(receipt, "draft.json")
        publication, _ = self.operation("publish", receipts=self.publish_receipts(draft))
        self.publication = self.save(publication, "publication.json")
        self.remote = self.tmp / "remote.git"
        # The fixture's Git commands ignore the caller's Git configuration, whose default object format, for one, would
        # make the remote refuse the catalog's SHA-1 objects.
        self.git_env = builder_tests.git_env()
        subprocess.run(["git", "init", "--quiet", "--bare", "--template=", "--object-format=sha1", str(self.remote)],
                       check=True, env=self.git_env)
        # As a branch rule would: the remote refuses any update that is not a fast-forward.
        subprocess.run(["git", "-C", str(self.remote), "config", "receive.denyNonFastForwards", "true"], check=True,
                       env=self.git_env)
        self.pushes = []
        original = self.publisher.GIT

        def counting(command, env):
            if "push" in command:
                self.pushes.append(command)
            return original(command, env)
        self.publisher.GIT = counting

    def test_an_older_release_for_another_tag_is_left_alone(self):
        # Every listing consumer filters the releases by tag: an older published release for another tag, with an
        # asset of its own, is neither judged nor written by stage, publish, or promote.
        self.reset()
        older = self.stub.add_release(tag="v0.0.1", draft=False, target="0" * 40)
        self.stub.add_asset(older, "computer-use-linux-0.0.1-catalog.zip", b"an older release's asset")
        before = (dict(self.stub.releases[older]), {a: dict(self.stub.assets[a]) for a in self.stub.releases[older]
                                                    ["assets"]})
        original, written = self.publisher.GitHub._write, []

        def writing(instance, method, url, *rest):
            written.append(url)
            return original(instance, method, url, *rest)
        with unittest.mock.patch.object(self.publisher.GitHub, "_write", writing):
            self.prepare()  # stage, then publish: each must pass
            receipt, _ = self.promote()
        self.assertEqual(receipt["status"], "pass")
        self.assertNotEqual(self.release_id, older)
        self.assertEqual((self.stub.releases[older], {a: self.stub.assets[a] for a in self.stub.releases[older]
                                                      ["assets"]}), before)
        self.assertTrue(written)
        self.assertFalse([url for url in written if re.search(f"/releases/{older}(/|\\?|$)", url)])

    def test_a_latest_mark_after_publication_does_not_stop_promotion(self):
        # The accepted latest-mark case: someone marks this release latest after publish's check. Promote records the
        # mark without judging it, verifies the assets and their anonymous downloads, and pushes.
        self.stub.latest_override = self.release_id
        receipt, _ = self.promote()
        self.assertEqual((receipt["status"], self.effects(receipt)), ("pass", [("push", "applied")]))
        self.assertEqual(receipt["observations"]["latest_release_id"], self.release_id)
        self.assertEqual(len(self.pushes), 1)

    def test_a_published_release_missing_an_asset_names_reconciliation_not_staging(self):
        asset = self.stub.releases[self.release_id]["assets"].pop()
        del self.stub.assets[asset]
        receipt, stderr = self.promote(expect=2)
        self.assertRegex(stderr, f"release {self.release_id} lacks")
        self.assertNotIn("Stage the missing assets", receipt["next_action"])
        self.assertEqual(receipt["next_action"], self.publisher.RECONCILE_PUBLISHED)
        self.assertEqual(self.pushes, [])

    def test_a_published_release_with_a_changed_or_incomplete_asset_names_reconciliation_not_staging(self):
        name = sorted(self.fixture.assets())[0]
        (asset_id,) = [a for a in self.stub.releases[self.release_id]["assets"] if self.stub.assets[a]["name"] == name]
        for label, change in (("bytes", {"data": b"swapped", "digest": None}), ("starter", {"state": "starter"})):
            with self.subTest(label):
                saved = dict(self.stub.assets[asset_id])
                self.stub.assets[asset_id].update(change)
                receipt, stderr = self.promote(expect=2)
                self.stub.assets[asset_id] = saved
                self.assertRegex(stderr, "differs from the manifest")
                self.assertEqual(receipt["next_action"], self.publisher.RECONCILE_PUBLISHED)
                self.assertNotIn("stag", receipt["next_action"].replace("stage changes only a draft", ""))
                self.assertEqual(self.pushes, [])

    def test_a_lagging_draft_after_publication_refuses_promotion_until_removed(self):
        extra = self.stub.add_release(target=self.fixture.candidate)  # a create the listing showed only now
        receipt, stderr = self.promote(expect=2)
        self.assertRegex(stderr, f"not exactly the receipted {self.release_id}")
        self.assertIn("(Publisher, Recover, in docs/agents/release-unit.md)", receipt["next_action"])
        self.assertEqual(self.pushes, [])
        self.assertIsNone(self.stable())
        # The receipted release is published, so stage cannot be the way out; deleting the extra draft by hand
        # (outside the publisher) and dispatching the refused step again is.
        del self.stub.releases[extra]
        _, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "is already published")
        receipt, _ = self.promote()
        self.assertEqual(receipt["status"], "pass")
        self.assertIsNotNone(self.stable())

    def promote_receipts(self, public_status="pass"):
        return [self.publication, self.receipt("public-download", status=public_status),
                self.receipt("route", route="account_zip"), self.receipt("route", route="catalog")]

    def test_promotion_needs_every_read_of_the_assets_to_agree(self):
        # The asset agreement rule before the push: a record of the release whose asset list differs from the run's
        # asset listing refuses the promotion, with no push.
        for label, methods in (("the endpoint", ("release",)), ("the listing", ("releases_for_tag",))):
            with self.subTest(label), self.embeds(lambda a: a + [self.EXTRA], methods):
                receipt, _ = self.promote(expect=2)
                self.assertEqual((receipt["status"], receipt["next_action"]),
                                 ("refused", self.publisher.ASSETS_DISAGREE))
        self.assertEqual((self.pushes, self.stable()), ([], None))

    def test_an_asset_disagreement_after_the_push_leaves_the_promotion_unknown(self):
        # After the push, a record of the release shows another asset list than promote's own asset listing: the reads
        # decide nothing, so the run ends unknown, not fail, with the ref already naming the release.
        pushed = []
        with self.lose_asset_during_the_push(lambda: pushed.append(1)), \
                self.embeds(lambda a: a + [self.EXTRA], ("release",), when=lambda: bool(pushed)):
            receipt, stderr = self.promote(expect=4)
        self.assertEqual(self.effects(receipt), [("push", "applied")])
        self.assertEqual(receipt["next_action"], f"{self.publisher.STABLE_REF} already names this release. "
                                                 f"{self.publisher.ASSETS_DISAGREE_READ}")
        self.assertIn("shows another asset list than the run's other reads, or none", stderr)
        self.assertEqual(self.stable(), self.fixture.manifest["catalog"]["commit"])

    def test_an_asset_disagreement_after_a_push_that_wrote_nothing_refuses(self):
        # The remote refuses promote's push while the ref already reads the promotion commit, so the run wrote nothing;
        # a record of the release that then shows another asset list refuses the promotion, as before the push.
        previous = self.seed_stable()
        competing, attempts = self.competitor_delivers_and_the_push_is_refused()
        with competing, self.embeds(lambda a: a + [self.EXTRA], ("release",), when=lambda: bool(attempts)):
            receipt, _ = self.promote(preimage=previous, expect=2)
        self.assertEqual((receipt["status"], self.effects(receipt)), ("refused", [("push", "rejected")]))
        self.assertEqual(receipt["next_action"], f"{self.publisher.STABLE_REF} already names this release. "
                                                 f"{self.publisher.ASSETS_DISAGREE_READ}")
        self.assertEqual((self.pushes, self.stable()), ([], receipt["identities"]["promotion_commit"]))

    def test_a_same_bytes_upload_passes_promotion(self):
        # Promote judges each asset by its bytes and its anonymous download, never by a receipted ID: an asset
        # re-uploaded with the manifest's exact bytes, before promote or between its last pass before the push and the
        # push, passes.
        def reupload():
            name, data = self.delete_published_asset()
            self.stub.add_asset(self.release_id, name, data)
        with self.subTest("before promote"):
            reupload()
            receipt, _ = self.promote()
            self.assertEqual(self.effects(receipt), [("push", "applied")])
        with self.subTest("before the push"):
            self.reset()
            shutil.rmtree(self.remote)  # a fresh stable ref, as the first subtest promoted it
            self.prepare()
            pushing = self.publisher.GIT

            def reupload_then_push(command, env):
                if "push" in command:
                    reupload()
                return pushing(command, env)
            with unittest.mock.patch.object(self.publisher, "GIT", reupload_then_push):
                receipt, _ = self.promote()
            self.assertEqual(self.effects(receipt), [("push", "applied")])

    def promote(self, preimage="absent", expect=0, receipts=None, output=None):
        return self.operation("promote", "--stable-preimage", preimage, "--git-remote", self.remote,
                              receipts=receipts or self.promote_receipts(), expect=expect, output=output)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.remote), *args], stdout=subprocess.PIPE, check=True,
                              env=self.git_env).stdout.decode().strip()

    def stable(self):
        result = subprocess.run(["git", "-C", str(self.remote), "rev-parse", "--verify", "--quiet",
                                 "refs/heads/latest-stable"], stdout=subprocess.PIPE, env=self.git_env)
        return result.stdout.decode().strip() or None

    def make_commit(self, message, parent=None):
        """Create an empty-tree commit inside the remote and return it."""
        tree = subprocess.run(["git", "-C", str(self.remote), "mktree"], input=b"", stdout=subprocess.PIPE,
                              check=True, env=self.git_env).stdout.decode().strip()
        return subprocess.run(["git", "-C", str(self.remote), "commit-tree", tree, *(["-p", parent] if parent else []),
                               "-m", message], stdout=subprocess.PIPE, check=True,
                              env=self.git_env).stdout.decode().strip()

    def set_stable(self, commit):
        """Move or delete latest-stable inside the remote, as a writer outside the workflow would."""
        command = ["update-ref", "refs/heads/latest-stable", commit] if commit else \
            ["update-ref", "-d", "refs/heads/latest-stable"]
        subprocess.run(["git", "-C", str(self.remote), *command], check=True, env=self.git_env)

    def seed_stable(self, message="previous catalog", parent=None):
        """Point latest-stable at a new commit and return it."""
        commit = self.make_commit(message, parent)
        self.set_stable(commit)
        self.assertEqual(self.stable(), commit)
        return commit

    def in_window(self, change):
        """Run `change` once, between promote's observation of the ref and its push."""
        counting, done = self.publisher.GIT, []

        def interleave(command, env):
            if "push" in command and not done:
                done.append(change())
            return counting(command, env)
        self.publisher.GIT = interleave
        return done

    def lease(self, command):
        return [word for word in command if word.startswith(("--force", "+")) or word == "-f"]

    def test_promotion_creates_an_absent_ref_at_the_catalog_commit(self):
        receipt, _ = self.promote()
        catalog = self.fixture.manifest["catalog"]
        self.assertEqual(self.stable(), catalog["commit"])
        self.assertEqual(self.git("rev-parse", "refs/heads/latest-stable^{tree}"), catalog["tree"])
        self.assertEqual(receipt["kind"], "promotion")
        self.assertEqual(receipt["identities"]["promotion_commit"], catalog["commit"])
        self.assertIsNone(receipt["observations"]["observed_preimage"])
        self.assertEqual(receipt["observations"]["stable_readback"]["parents"], [])
        self.assertEqual(set(receipt["observations"]["anonymous_downloads"].values()), {200})
        self.assertEqual(len(self.pushes), 1)
        receipt, _ = self.promote()  # a rerun finds the ref promoted and writes nothing
        self.assertEqual(self.effects(receipt), [("push", "already-promoted")])
        self.assertEqual(len(self.pushes), 1)

    def test_a_relative_unit_path_promotes(self):
        # `git -C` runs in the scratch repository, so the catalog bundle's path must not depend on the caller's cwd.
        unit = Path(self.fixture.unit)
        cwd = os.getcwd()
        os.chdir(unit.parent)
        self.addCleanup(os.chdir, cwd)
        receipt, _ = self.operation("promote", "--stable-preimage", "absent", "--git-remote", self.remote,
                                    receipts=self.promote_receipts(), unit=unit.name)
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(self.stable(), self.fixture.manifest["catalog"]["commit"])

    def test_promotion_fast_forwards_from_the_authorized_preimage(self):
        previous = self.seed_stable()
        receipt, _ = self.promote(preimage=previous)
        promoted = self.stable()
        catalog = self.fixture.manifest["catalog"]
        self.assertEqual(promoted, receipt["identities"]["promotion_commit"])
        self.assertEqual(self.git("rev-parse", f"{promoted}^{{tree}}"), catalog["tree"])
        self.assertEqual(self.git("rev-list", "--parents", "-n", "1", promoted).split()[1:], [previous])
        self.assertIn(f"Catalog-Commit: {catalog['commit']}", self.git("show", "-s", "--format=%B", promoted))
        (command,) = self.pushes
        self.assertEqual(self.lease(command), [f"--force-with-lease=refs/heads/latest-stable:{previous}"])
        self.assertEqual(command[-1], f"{promoted}:refs/heads/latest-stable")
        # A rerun with the same authority writes nothing and keeps the authorized preimage.
        receipt, _ = self.promote(preimage=previous)
        self.assertEqual(self.effects(receipt), [("push", "already-promoted")])
        self.assertEqual(receipt["identities"]["authorized_preimage"], previous)
        self.assertEqual(len(self.pushes), 1)
        # The promotion commit is derived, not chosen: the same preimage derives the same commit.
        self.git("update-ref", "refs/heads/latest-stable", previous)
        receipt, _ = self.promote(preimage=previous)
        self.assertEqual(self.stable(), promoted)

    def test_a_stale_preimage_refuses_without_writing(self):
        previous = self.seed_stable()
        _, stderr = self.promote(preimage="absent", expect=2)
        self.assertRegex(stderr, "stale or a competing writer")
        self.assertEqual(self.stable(), previous)
        self.promote(preimage="c" * 40, expect=2)
        self.assertEqual(self.stable(), previous)
        self.assertEqual(self.pushes, [])

    def test_a_competing_writer_between_observation_and_push_is_rejected_not_overwritten(self):
        previous = self.seed_stable()
        moved = self.in_window(lambda: self.seed_stable("competitor"))
        receipt, stderr = self.promote(preimage=previous, expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "ref moved")
        self.assertEqual(self.effects(receipt), [("push", "rejected")])
        self.assertEqual(self.stable(), moved[0])
        self.assertEqual(len(self.pushes), 1)

    def test_the_lease_refuses_a_rewind_to_an_ancestor_of_the_preimage(self):
        # Without the lease this push would be a fast-forward from the ancestor, and the remote would take it.
        ancestor = self.make_commit("older catalog")
        previous = self.seed_stable(parent=ancestor)
        self.in_window(lambda: self.set_stable(ancestor))
        receipt, stderr = self.promote(preimage=previous, expect=3)
        self.assertRegex(stderr, "ref moved")
        self.assertEqual(self.stable(), ancestor)
        self.assertEqual(self.effects(receipt), [("push", "rejected")])
        self.assertEqual(receipt["observations"]["final_ref"], ancestor)

    def test_the_lease_refuses_a_deleted_ref(self):
        previous = self.seed_stable()
        self.in_window(lambda: self.set_stable(None))
        receipt, stderr = self.promote(preimage=previous, expect=3)
        self.assertRegex(stderr, "ref moved")
        self.assertEqual(self.effects(receipt), [("push", "rejected")])
        self.assertIsNone(self.stable())
        self.assertEqual(len(self.pushes), 1)

    def test_the_create_lease_refuses_a_ref_that_appeared(self):
        appeared = self.in_window(lambda: self.seed_stable("appeared"))
        receipt, stderr = self.promote(preimage="absent", expect=3)
        self.assertRegex(stderr, "ref moved")
        self.assertEqual(self.effects(receipt), [("push", "rejected")])
        self.assertEqual(self.stable(), appeared[0])
        (command,) = self.pushes
        self.assertEqual(self.lease(command), ["--force-with-lease=refs/heads/latest-stable:"])

    def test_a_failed_readback_fetch_after_an_applied_push_is_unknown(self):
        previous = self.seed_stable()
        counting = self.publisher.GIT

        def blind_readback(command, env):
            if "fetch" in command and command[-1].endswith(":refs/heads/readback"):
                return subprocess.CompletedProcess(command, 128, b"", b"fatal: injected")
            return counting(command, env)
        self.publisher.GIT = blind_readback
        receipt, _ = self.promote(preimage=previous, expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.effects(receipt), [("push", "applied")])
        self.assertEqual(self.stable(), receipt["identities"]["promotion_commit"])
        self.assert_stable_ref_recovery(receipt)

    def test_promote_refuses_every_publication_identity_that_check_refuses(self):
        # The promote side of `test_check_refuses_every_receipt_identity_that_a_write_path_refuses`: each corruption of
        # a publication receipt's identities refuses promote itself, with no effect and no push.
        publication = json.loads(Path(self.publication).read_text())
        for (kind, field), corruptions in IDENTITY_CORRUPTIONS.items():
            if kind != "publication":
                continue
            for index, corrupt in enumerate(corruptions):
                with self.subTest(field=field, index=index):
                    receipt = json.loads(json.dumps(publication))
                    receipt["identities"][field] = corrupt(receipt["identities"].get(field))
                    path = self.save(receipt, f"publication-{field}-{index}.json")
                    receipts = [path if str(item) == str(self.publication) else item
                                for item in self.promote_receipts()]
                    self.assertIn(path, receipts)
                    result, _ = self.promote(expect=2, receipts=receipts)
                    self.assertEqual((self.effects(result), self.pushes), ([], []))
                    self.assertIn("the publication receipt", result["observations"]["result"])

    def test_a_swallowed_signal_after_the_push_is_recorded_sends_no_push(self):
        # A finalizer swallows the exception a signal raises after the push is recorded, before Git runs it: the check
        # just before the push stops it. No push, the write recorded `sent`, and the stable ref unchanged.
        previous = self.seed_stable()

        class Finalized:
            def __del__(self):
                signal.raise_signal(signal.SIGINT)  # the handler runs here, and the finalizer swallows its exception
                sum(range(10))
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in saved.items()])
        write = self.publisher.Record.write

        def recording(instance, action, **details):
            entry = write(instance, action, **details)
            if action == "push":
                Finalized()
                sum(range(10))
            return entry
        with unittest.mock.patch.object(self.publisher.Record, "write", recording):
            receipt, _ = self.promote(preimage=previous, expect=4)
        self.assertEqual(receipt["observations"]["result"], "the run was interrupted after a write was sent")
        self.assertEqual(self.effects(receipt), [("push", "sent")])
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.stable(), previous)

    def test_an_interrupt_after_the_push_is_unknown_and_names_the_stable_ref(self):
        previous = self.seed_stable()
        counting = self.publisher.GIT

        def interrupt_after_push(command, env):
            result = counting(command, env)
            if "push" in command:
                raise KeyboardInterrupt()
            return result
        self.publisher.GIT = interrupt_after_push
        receipt, _ = self.promote(preimage=previous, expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.effects(receipt), [("push", "sent")])
        self.assert_stable_ref_recovery(receipt)

    def assert_stable_ref_recovery(self, receipt):
        """observe does not read the stable ref: promote's recovery reads it with `git ls-remote`, and offers a
        same-preimage promote only as a retry after that comparison, since a ref still at the preimage is pushed."""
        self.assertIn("Read refs/heads/latest-stable back with `git ls-remote`", receipt["next_action"])
        self.assertIn("with the same preimage is a retry, not a read", receipt["next_action"])
        self.assertNotIn("observe", receipt["next_action"])
        # The promotion commit to compare with is the one the receipt binds before the push, not a local derivation.
        self.assertIn("the promotion commit this receipt records (`identities.promotion_commit`",
                      receipt["next_action"])
        self.assertRegex(receipt["identities"]["promotion_commit"], "^[0-9a-f]{40}$")

    def test_promotion_after_a_workflow_change_on_main_records_it_and_proceeds(self):
        change_workflows(self, self.fixture.repo)
        receipt, _ = self.promote()
        self.assertEqual(receipt["status"], "pass")
        self.assertIs(receipt["observations"]["workflows"]["workflows_match"], False)
        status, stdout, stderr = self.run_cli("check", "--operation", "promote", *self.common()[6:],
                                              *sum((["--receipt", p] for p in self.promote_receipts()), []))
        self.assertEqual(status, 0, stderr)
        self.assertIs(json.loads(stdout)["workflows_match"], False)

    def test_a_catalog_tree_with_workflow_files_refuses(self):
        probe = self.tmp / "probe.git"
        subprocess.run(["git", "init", "--quiet", "--bare", "--template=", "--object-format=sha1", str(probe)],
                       check=True, env=self.git_env)
        bundle = self.fixture.unit / f"computer-use-linux-{REAL}-catalog.bundle"
        subprocess.run(["git", "-C", str(probe), "fetch", "--quiet", str(bundle), "refs/heads/catalog:refs/heads/c"],
                       check=True, env=self.git_env)
        entry = subprocess.run(["git", "-C", str(probe), "ls-tree", "--name-only", "refs/heads/c"],
                               stdout=subprocess.PIPE, check=True, env=self.git_env).stdout.decode().split()[0]
        # Stand in for a catalog that carries workflow files: guard a directory this catalog does carry.
        with unittest.mock.patch.object(self.publisher, "CATALOG_FORBIDDEN_DIR", entry):
            receipt, stderr = self.promote(expect=2)
        self.assertRegex(stderr, f"the catalog tree holds {re.escape(entry)}")
        self.assertEqual(self.pushes, [])
        self.assertIsNone(self.stable())

    def test_a_tag_replaced_after_publication_refuses_promotion(self):
        published = json.loads(self.publication.read_text())["identities"]
        self.assertEqual((published["tag_object"], published["tag_object_type"]), (self.fixture.candidate, "commit"))
        self.stub.tags[TAG] = {"sha": "c" * 40, "type": "tag"}  # an annotated tag at the same candidate
        self.stub.annotated["c" * 40] = {"sha": self.fixture.candidate, "type": "commit"}
        receipt, stderr = self.promote(expect=2)
        self.assertRegex(stderr, "that the publication receipt records")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.pushes, [])
        self.assertIsNone(self.stable())

    def test_promote_against_stubs_needs_a_local_git_remote(self):
        calls = list(self.stub.calls)
        status, _, stderr = self.run_cli("promote", *self.common(), "--stable-preimage", "absent",
                                         *sum((["--receipt", p] for p in self.promote_receipts()), []))
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "runs only in .github/workflows/fork-release-publish.yml")
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.stub.calls, calls)

    def test_a_push_that_applies_but_reports_failure_passes_on_readback(self):
        previous = self.seed_stable()
        counting = self.publisher.GIT

        def applied_then_failed(command, env):
            result = counting(command, env)
            if "push" in command:
                return subprocess.CompletedProcess(command, 1, b"", b"error: injected after the update")
            return result
        self.publisher.GIT = applied_then_failed
        receipt, _ = self.promote(preimage=previous)
        self.assertEqual(receipt["status"], "pass")
        # Git showed no result for the push: the readback is recorded as seen, not as this run's write.
        self.assertEqual(self.effects(receipt), [("push", "unknown"), ("push-readback", "visible")])
        self.assertEqual(len(self.pushes), 1)

    def test_one_function_classifies_every_push_outcome(self):
        target = "a" * 40
        line = f"{target}:{self.publisher.STABLE_REF}"

        def pushed(exit_status, flag=None, summary="[new branch]"):
            stdout = f"To remote\n{flag}\t{line}\t{summary}\nDone\n" if flag is not None else ""
            return subprocess.CompletedProcess([], exit_status, stdout.encode(), b"")
        cases = (
            ("a zero exit without a line", pushed(0), "applied"),
            ("a zero exit with an update line", pushed(0, " ", "1111111..aaaaaaa"), "applied"),
            ("a zero exit with an up-to-date line", pushed(0, "=", "[up to date]"), "already-promoted"),
            ("a non-zero exit with a new-ref line", pushed(1, "*"), "applied"),
            ("a non-zero exit with a forced-update line", pushed(1, "+", "1111111...aaaaaaa (forced update)"),
             "applied"),
            ("a non-zero exit with an up-to-date line", pushed(1, "=", "[up to date]"), "already-promoted"),
            ("a non-zero exit with a rejected line", pushed(1, "!", "[rejected] (stale info)"), "rejected"),
            ("a non-zero exit with a remote-rejected line", pushed(1, "!", "[remote rejected] (declined)"), "rejected"),
            ("a non-zero exit with a remote-failure line", pushed(1, "!", "[remote failure] (no status)"), "unknown"),
            ("a non-zero exit without a line", pushed(128), "unknown"),
        )
        for label, result, outcome in cases:
            with self.subTest(label):
                self.assertEqual(self.publisher.push_outcome(result, target), outcome)

    def test_an_unacknowledged_push_whose_ref_shows_the_target_is_recorded_as_seen(self):
        # A competitor delivers the identical promotion commit, and this run's push exits non-zero with no line for
        # the ref: the ref is verified in full, and the receipt does not credit this run with the write.
        previous = self.seed_stable()
        pushing = self.publisher.GIT

        def competing(command, env):
            if "push" not in command:
                return pushing(command, env)
            work, refspec = command[command.index("-C") + 1], command[-1]
            subprocess.run(["git", "-C", work, "push", "--quiet", str(self.remote), refspec], env=env, check=True,
                           capture_output=True)
            return subprocess.CompletedProcess(command, 128, b"", b"fatal: the remote end hung up unexpectedly")
        with unittest.mock.patch.object(self.publisher, "GIT", competing):
            receipt, _ = self.promote(preimage=previous)
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(self.effects(receipt), [("push", "unknown"), ("push-readback", "visible")])
        self.assertEqual(self.stable(), receipt["identities"]["promotion_commit"])

    def test_a_failed_readback_after_the_push_is_unknown(self):
        previous = self.seed_stable()
        counting = self.publisher.GIT

        def blind_after_push(command, env):
            if "ls-remote" in command and self.pushes:
                return subprocess.CompletedProcess(command, 128, b"", b"fatal: injected")
            return counting(command, env)
        self.publisher.GIT = blind_after_push
        receipt, _ = self.promote(preimage=previous, expect=4)
        self.assertEqual(receipt["status"], "unknown")
        # Git reported the update applied; the failed readback leaves the run's outcome unresolved.
        self.assertEqual(self.effects(receipt), [("push", "applied")])
        self.assertEqual(len(self.pushes), 1)
        self.assert_stable_ref_recovery(receipt)

    def test_a_failed_public_download_withholds_promotion(self):
        name = sorted(self.fixture.assets())[0]
        for fault in (404, "corrupt"):
            with self.subTest(fault):
                self.stub.faults[f"public:{name}"] = fault
                _, stderr = self.promote(expect=2)
                self.assertRegex(stderr, f"anonymous download of {re.escape(name)} failed or differs")
                self.assertIsNone(self.stable())
        self.stub.faults.clear()
        _, stderr = self.promote(expect=2, receipts=self.promote_receipts(public_status="fail"))
        self.assertRegex(stderr, "public-download receipt status is 'fail'")
        self.assertIsNone(self.stable())

    def delete_published_asset(self):
        """Delete one of the published release's assets, as an authorized writer could at any time."""
        name = sorted(self.fixture.assets())[0]
        assets = self.stub.releases[self.release_id]["assets"]
        (asset_id,) = [a for a in assets if self.stub.assets[a]["name"] == name]
        assets.remove(asset_id)
        return name, self.stub.assets.pop(asset_id)["data"]

    def test_a_release_record_edited_at_one_read_only_withholds_promotion(self):
        for record in ("endpoint", "listing"):
            for label, fields, pattern in self.RECORD_EDITS:
                if "target_commitish" in fields:
                    continue  # a published release's target is not a recorded fact
                with self.subTest(record=record, edit=label):
                    self.set_stable(None)  # each case starts from the published release, not yet promoted
                    self.pushes.clear()
                    with self.record_shows(record, **fields):
                        receipt, stderr = self.promote(expect=2)
                    self.assertRegex(stderr, f"release {self.release_id} {pattern}")
                    self.assertEqual(self.effects(receipt), [])
                    self.assertEqual(self.pushes, [])
                    self.assertIsNone(self.stable())

    def test_a_lagging_listing_names_promote_as_the_step_to_run_again(self):
        with self.record_shows("listing", draft=True):
            receipt, stderr = self.promote(expect=2)
        self.assertRegex(stderr, f"release {self.release_id} is published at its own endpoint but a draft in the "
                                 "releases listing")
        self.assertRegex(receipt["next_action"], "read the release back with `observe`, and dispatch promote "
                                                 "again once it shows the same state at both")
        self.assertEqual((self.effects(receipt), self.pushes), ([], []))
        self.assertIsNone(self.stable())

    def test_a_ref_moved_after_the_readback_fails_the_promotion(self):
        # The stable ref is the last read of the readback pass: a competing writer that moves it while the release
        # and its downloads are checked after the push is seen, and the run does not pass.
        original, moved = self.publisher.GitHub.public_bytes, []

        def moved_during_the_final_checks(instance, tag, name):
            if self.pushes and not moved:
                moved.append(self.seed_stable("competitor during the final checks"))
            return original(instance, tag, name)
        with unittest.mock.patch.object(self.publisher.GitHub, "public_bytes", moved_during_the_final_checks):
            receipt, stderr = self.promote(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "a competing writer moved it after the readback")
        self.assertEqual(self.effects(receipt), [("push", "applied")])
        self.assertEqual(receipt["observations"]["final_ref"], moved[0])
        self.assertEqual(receipt["observations"]["stable_readback"]["commit"],
                         self.fixture.manifest["catalog"]["commit"])
        self.assertIn("assets_after_push", receipt["observations"])

    def test_a_failed_last_read_of_the_ref_keeps_the_push_unresolved(self):
        original, reads = self.publisher.remote_ref, []

        def last_read_fails(remote, env):
            reads.append(remote)
            if len(reads) == 3:  # the observation, the read after the push, and the last read of the readback pass
                raise self.publisher.ApiError("git ls-remote", "refs/heads/latest-stable", 128, unit="exit")
            return original(remote, env)
        with unittest.mock.patch.object(self.publisher, "remote_ref", last_read_fails):
            receipt, stderr = self.promote(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.effects(receipt), [("push", "applied")])
        self.assertIn("assets_after_push", receipt["observations"])
        self.assert_stable_ref_recovery(receipt)

    def test_an_applied_push_moved_again_by_a_competing_writer_is_recorded_applied(self):
        previous, moved = self.seed_stable(), []
        pushing = self.publisher.GIT

        def push_then_move(command, env):
            result = pushing(command, env)
            if "push" in command and not moved:
                moved.append(self.seed_stable("competitor after the push"))
            return result

        with unittest.mock.patch.object(self.publisher, "GIT", push_then_move):
            receipt, stderr = self.promote(preimage=previous, expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "a competing writer")
        (push,) = [entry for entry in receipt["observations"]["effects"] if entry["action"] == "push"]
        self.assertEqual((push["outcome"], push["exit"]), ("applied", 0))
        self.assertEqual(receipt["observations"]["final_ref"], moved[0])

    def test_a_public_download_receipt_with_no_observations_refuses(self):
        receipts = self.promote_receipts()
        receipts[1] = self.receipt("public-download", observations={})
        receipt, stderr = self.promote(expect=2, receipts=receipts)
        self.assertRegex(stderr, "the public-download receipt has no observations")
        self.assertEqual(self.effects(receipt), [])
        self.assertIsNone(self.stable())

    def test_an_asset_lost_just_before_the_push_withholds_it(self):
        original, observations = self.publisher.remote_ref, []

        def observe_then_lose(remote, env):
            if not observations:
                observations.append(self.delete_published_asset())
            return original(remote, env)

        with unittest.mock.patch.object(self.publisher, "remote_ref", observe_then_lose):
            receipt, stderr = self.promote(expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertRegex(stderr, f"just before the push: release {self.release_id} lacks")
        self.assertEqual(self.effects(receipt), [])
        self.assertEqual(self.pushes, [])
        self.assertIsNone(self.stable())

    def lose_asset_during_the_push(self, lose):
        pushing = self.publisher.GIT

        def push_then_lose(command, env):
            result = pushing(command, env)
            if "push" in command:
                lose()
            return result
        return unittest.mock.patch.object(self.publisher, "GIT", push_then_lose)

    def test_an_asset_lost_during_the_push_fails_the_promotion(self):
        lost = []
        with self.lose_asset_during_the_push(lambda: lost.append(self.delete_published_asset())):
            receipt, stderr = self.promote(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, f"after the push, {re.escape(self.publisher.STABLE_REF)} names the promotion commit, "
                                 f"but release {self.release_id} lacks")
        self.assertEqual(self.effects(receipt), [("push", "applied")])
        self.assertEqual(self.stable(), self.fixture.manifest["catalog"]["commit"])
        self.assertEqual(receipt["next_action"], self.publisher.REPAIR_PROMOTED_RELEASE)
        self.assertNotIn("assets_after_push", receipt["observations"])
        # A rerun refuses while the asset is missing; restored by hand with the manifest's bytes, it passes.
        receipt, _ = self.promote(expect=2)
        self.assertEqual(self.effects(receipt), [])
        name, data = lost[0]
        self.stub.add_asset(self.release_id, name, data)
        receipt, _ = self.promote()
        self.assertEqual(self.effects(receipt), [("push", "already-promoted")])
        self.assertEqual(len(self.pushes), 1)

    def test_a_failed_tag_read_after_the_push_does_not_hide_a_lost_asset(self):
        # An asset is deleted during the push, and the tag read after it fails. The confirmed missing asset decides
        # the run, with the promoted release's repair, and the failed tag read is named beside it.
        pushed, read = [], self.publisher.GitHub.tag

        def tag_after_the_push(instance, tag):
            if pushed:
                raise self.publisher.ApiError("GET", "git/ref/tags", 503)
            return read(instance, tag)
        with self.lose_asset_during_the_push(lambda: pushed.append(self.delete_published_asset())), \
                unittest.mock.patch.object(self.publisher.GitHub, "tag", tag_after_the_push):
            receipt, stderr = self.promote(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(receipt["next_action"], self.publisher.REPAIR_PROMOTED_RELEASE)
        self.assertRegex(stderr, f"but release {self.release_id} lacks .* \\(a read also failed: ")
        self.assertEqual(self.effects(receipt), [("push", "applied")])

    def test_a_failed_byte_read_after_the_push_does_not_hide_a_lost_asset(self):
        # An asset is deleted during the push, and the read of another asset's bytes after it fails. The missing asset,
        # which the listing confirms, decides the run with the promoted release's repair, naming the failed read.
        pushed, read = [], self.publisher.GitHub.asset_bytes

        def bytes_after_the_push(instance, asset_id):
            if pushed:
                raise self.publisher.ApiError("GET", "releases/assets", 503)
            return read(instance, asset_id)
        with self.lose_asset_during_the_push(lambda: pushed.append(self.delete_published_asset())), \
                unittest.mock.patch.object(self.publisher.GitHub, "asset_bytes", bytes_after_the_push):
            receipt, stderr = self.promote(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(receipt["next_action"], self.publisher.REPAIR_PROMOTED_RELEASE)
        self.assertRegex(stderr, f"but release {self.release_id} lacks .* \\(a read also failed: GET releases/assets")
        self.assertEqual(self.effects(receipt), [("push", "applied")])

    def test_a_failed_download_after_the_push_does_not_hide_a_changed_one(self):
        # During the push one asset's public download changes and another's stops answering. The changed download
        # decides the run with the promoted release's repair, naming the failed read beside it.
        first, last = sorted(self.fixture.assets())[0], sorted(self.fixture.assets())[-1]

        def change():
            self.stub.faults[f"public:{first}"] = 503
            self.stub.faults[f"public:{last}"] = "corrupt"
        with self.lose_asset_during_the_push(change):
            receipt, stderr = self.promote(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(receipt["next_action"], self.publisher.REPAIR_PROMOTED_RELEASE)
        self.assertRegex(stderr, f"anonymous download of {re.escape(last)} failed or differs \\(status 200\\) "
                                 "\\(a read also failed: ")

    def test_a_download_changed_during_the_push_fails_the_promotion(self):
        name = sorted(self.fixture.assets())[0]
        with self.lose_asset_during_the_push(lambda: self.stub.faults.__setitem__(f"public:{name}", "corrupt")):
            receipt, stderr = self.promote(expect=3)
        self.assertRegex(stderr, f"after the push, .* but anonymous download of {re.escape(name)} failed or differs")
        self.assertEqual(receipt["next_action"], self.publisher.REPAIR_PROMOTED_RELEASE)

    def test_a_download_error_after_the_push_is_a_failed_read(self):
        name = sorted(self.fixture.assets())[0]
        for status in (503, 500, 429, 408):
            with self.subTest(status):
                self.set_stable(None)
                try:
                    with self.lose_asset_during_the_push(
                            lambda: self.stub.faults.__setitem__(f"public:{name}", status)):
                        receipt, _ = self.promote(expect=4)
                finally:
                    self.stub.faults.clear()
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.effects(receipt), [("push", "applied")])
                self.assertNotEqual(receipt["next_action"], self.publisher.REPAIR_PROMOTED_RELEASE)
                self.assertNotIn("assets_after_push", receipt["observations"])

    def test_a_download_missing_after_the_push_fails_the_promotion(self):
        name = sorted(self.fixture.assets())[0]
        with self.lose_asset_during_the_push(lambda: self.stub.faults.__setitem__(f"public:{name}", 404)):
            receipt, stderr = self.promote(expect=3)
        self.assertRegex(stderr, f"anonymous download of {re.escape(name)} failed or differs \\(status 404\\)")
        self.assertEqual(receipt["next_action"], self.publisher.REPAIR_PROMOTED_RELEASE)

    def test_a_second_release_after_the_push_keeps_its_own_next_action(self):
        with self.lose_asset_during_the_push(lambda: self.stub.add_release()):
            receipt, stderr = self.promote(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "after the push, .* but the releases naming")
        self.assertRegex(receipt["next_action"], "^Reconcile the releases for this tag")

    def tag_changes(self):
        """Ways a writer with contents write could change the version's tag: none is the tag the receipts record."""
        self.stub.commits.add("c" * 40)
        return (("replaced at the same commit", lambda: self.annotate("b" * 40)),
                ("moved to another commit", lambda: self.stub.tags.__setitem__(TAG, {"sha": "c" * 40,
                                                                                     "type": "commit"})),
                ("deleted", lambda: self.stub.tags.pop(TAG)))

    def test_a_tag_changed_during_promote_s_checks_withholds_the_push(self):
        recorded = dict(self.stub.tags[TAG])
        for label, change in self.tag_changes():
            with self.subTest(label):
                previous = self.seed_stable(f"preimage {label}")
                original = self.publisher.GitHub.latest_release_id

                def change_after_entry(instance):  # after the entry checks, before the last read
                    change()
                    return original(instance)
                try:
                    with unittest.mock.patch.object(self.publisher.GitHub, "latest_release_id", change_after_entry):
                        receipt, stderr = self.promote(preimage=previous, expect=2)
                finally:
                    self.stub.tags[TAG] = dict(recorded)
                self.assertEqual(receipt["status"], "refused")
                self.assertRegex(stderr, f"tag {re.escape(TAG)} changed during promote's checks")
                self.assertEqual(receipt["next_action"], "Reconcile the tag with the receipts; the publisher never "
                                                         "moves or replaces a tag.")
                self.assertEqual(self.effects(receipt), [])
                self.assertEqual(self.pushes, [])
                self.assertEqual(self.stable(), previous)

    def test_a_tag_changed_during_the_push_fails_the_promotion(self):
        recorded = dict(self.stub.tags[TAG])
        for label, change in self.tag_changes():
            with self.subTest(label):
                previous = self.seed_stable(f"preimage {label}")
                self.pushes.clear()
                try:
                    with self.lose_asset_during_the_push(change):
                        receipt, stderr = self.promote(preimage=previous, expect=3)
                finally:
                    self.stub.tags[TAG] = dict(recorded)
                self.assertEqual(receipt["status"], "fail")
                self.assertRegex(stderr, f"after the push, {re.escape(self.publisher.STABLE_REF)} names the promotion "
                                         f"commit, but tag {re.escape(TAG)} reads as")
                self.assertEqual(receipt["next_action"], self.publisher.RESTORE_PROMOTED_TAG)
                self.assertEqual(self.effects(receipt), [("push", "applied")])
                self.assertEqual(len(self.pushes), 1)
        # Once the tag object is restored by hand, a rerun with the same preimage verifies without a write.
        receipt, _ = self.promote(preimage=previous)
        self.assertEqual(self.effects(receipt), [("push", "already-promoted")])
        self.assertEqual(len(self.pushes), 1)

    def test_a_tag_that_no_longer_peels_after_the_push_keeps_the_tag_recovery(self):
        previous = self.seed_stable()
        with self.lose_asset_during_the_push(lambda: self.annotate("b" * 40, "f" * 40, kind="tree")):
            receipt, stderr = self.promote(preimage=previous, expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, f"after the push, {re.escape(self.publisher.STABLE_REF)} names the promotion commit, "
                                 f"but tag {re.escape(TAG)} does not peel to a commit")
        self.assertEqual(receipt["next_action"], self.publisher.RESTORE_PROMOTED_TAG)
        self.assertEqual(self.effects(receipt), [("push", "applied")])

    def test_a_failed_tag_read_after_an_up_to_date_push_refuses(self):
        # Git reported the ref up to date, so this run wrote nothing: a failed read after it is a refusal.
        previous = self.seed_stable()
        original = self.publisher.GitHub.tag

        def failing(instance, tag):
            if self.pushes:
                raise self.publisher.ApiError("GET", "git/ref/tags/x", 502)
            return original(instance, tag)
        with self.competitor_pushes_the_same_commit(), \
                unittest.mock.patch.object(self.publisher.GitHub, "tag", failing):
            receipt, _ = self.promote(preimage=previous, expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertEqual(self.effects(receipt), [("push", "already-promoted")])

    def test_a_failed_last_ref_read_after_an_up_to_date_push_refuses(self):
        # Git reported the ref up to date, so this run wrote nothing: the last read of the ref, at the end of the
        # readback pass, failing is a refusal, not an unknown outcome.
        previous, original, reads = self.seed_stable(), self.publisher.remote_ref, []

        def last_read_fails(remote, env):
            reads.append(remote)
            if len(reads) == 3:  # the observation, the read after the push, and the last read of the readback pass
                raise self.publisher.ApiError("git ls-remote", "refs/heads/latest-stable", 128, unit="exit")
            return original(remote, env)
        with self.competitor_pushes_the_same_commit(), \
                unittest.mock.patch.object(self.publisher, "remote_ref", last_read_fails):
            receipt, stderr = self.promote(preimage=previous, expect=2)
        self.assertEqual(receipt["status"], "refused")
        self.assertEqual(self.effects(receipt), [("push", "already-promoted")])
        self.assertIn("assets_after_push", receipt["observations"])
        self.assertIn("at the end of the readback", stderr)

    def test_a_failed_tag_read_after_the_push_is_unknown(self):
        previous = self.seed_stable()
        original = self.publisher.GitHub.tag

        def failing(instance, tag):
            if self.pushes:
                raise self.publisher.ApiError("GET", "git/ref/tags/x", 502)
            return original(instance, tag)
        with unittest.mock.patch.object(self.publisher.GitHub, "tag", failing):
            receipt, stderr = self.promote(preimage=previous, expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.effects(receipt), [("push", "applied")])

    def competitor_pushes_the_same_commit(self, then=None):
        """Another writer delivers the identical promotion commit with an ordinary fast-forward just before
        promote's push; with `then`, it moves the ref again after that push."""
        pushing = self.publisher.GIT

        def push(command, env):
            if "push" not in command:
                return pushing(command, env)
            work, refspec = command[command.index("-C") + 1], command[-1]
            subprocess.run(["git", "-C", work, "push", "--quiet", str(self.remote), refspec], env=env, check=True,
                           capture_output=True)
            result = pushing(command, env)
            if then:
                then()
            return result
        return unittest.mock.patch.object(self.publisher, "GIT", push)

    def push_entry(self, receipt):
        (entry,) = [entry for entry in receipt["observations"]["effects"] if entry["action"] == "push"]
        return entry

    def test_a_push_that_git_reports_up_to_date_records_no_write(self):
        previous = self.seed_stable()
        with self.competitor_pushes_the_same_commit():
            receipt, _ = self.promote(preimage=previous)
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(self.effects(receipt), [("push", "already-promoted")])
        self.assertEqual(self.push_entry(receipt)["exit"], 0)
        self.assertIn("stable_readback", receipt["observations"])
        self.assertIn("assets_after_push", receipt["observations"])
        self.assertEqual(len(self.pushes), 1)

    def test_an_up_to_date_push_then_moved_by_a_competitor_fails_without_a_write(self):
        previous = self.seed_stable()
        with self.competitor_pushes_the_same_commit(lambda: self.seed_stable("competitor after the push")):
            receipt, stderr = self.promote(preimage=previous, expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "a competing writer")
        self.assertEqual(self.effects(receipt), [("push", "already-promoted")])

    def push_reporting_failure(self, apply, move=False, summary=None):
        """A push that exits non-zero without a refusal: it may apply first (a lost answer), then a competitor moves.

        With `summary`, the porcelain output marks the ref `!` with that summary and the exit is 1; otherwise there is
        no table and the exit is 128."""
        pushing = self.publisher.GIT

        def push(command, env):
            if "push" not in command:
                return pushing(command, env)
            if apply:
                pushing(command, env)
            if move:
                self.seed_stable("competitor after the push")
            if summary is not None:
                stdout = f"To remote\n!\t{command[-1]}\t{summary}\nDone\n".encode()
                return subprocess.CompletedProcess(command, 1, stdout, b"error: failed to push some refs")
            return subprocess.CompletedProcess(command, 128, b"", b"fatal: the remote end hung up unexpectedly")
        return unittest.mock.patch.object(self.publisher, "GIT", push)

    def test_a_remote_failure_line_is_not_a_refusal(self):
        # Git marks a ref `!` with [remote failure] when the remote did not report the update: it may have applied.
        previous = self.seed_stable()
        with self.push_reporting_failure(True, True, "[remote failure] (remote failed to report status)"):
            receipt, stderr = self.promote(preimage=previous, expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.effects(receipt), [("push", "unknown")])
        self.assertNotRegex(stderr, "refused")
        self.assert_stable_ref_recovery(receipt)

    def test_a_remote_rejected_line_is_a_refusal(self):
        # A pre-receive hook's refusal: nothing applied, and the ref still holds the preimage.
        previous = self.seed_stable()
        with self.push_reporting_failure(False, False, "[remote rejected] (pre-receive hook declined)"):
            receipt, stderr = self.promote(preimage=previous, expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(self.effects(receipt), [("push", "rejected")])
        self.assertRegex(stderr, "was not applied; the ref still holds the preimage")

    def competitor_delivers_and_the_push_is_refused(self, summary="[remote rejected] (failed to lock)"):
        """Another writer delivers the identical promotion commit, and the remote refuses promote's own push, which
        therefore never runs; return the list of promote's push attempts."""
        pushing, attempts = self.publisher.GIT, []

        def push(command, env):
            if "push" not in command:
                return pushing(command, env)
            attempts.append(command)
            work, refspec = command[command.index("-C") + 1], command[-1]
            subprocess.run(["git", "-C", work, "push", "--quiet", str(self.remote), refspec], env=env, check=True,
                           capture_output=True)
            stdout = f"To remote\n!\t{refspec}\t{summary}\nDone\n".encode()
            return subprocess.CompletedProcess(command, 1, stdout, b"error: failed to push some refs")
        return unittest.mock.patch.object(self.publisher, "GIT", push), attempts

    def test_a_refused_push_whose_ref_reads_as_the_promotion_commit_continues(self):
        # Another writer delivered the identical commit and the remote refused this push, so the ref is verified like
        # an up-to-date one: nothing written.
        previous = self.seed_stable()
        competing, attempts = self.competitor_delivers_and_the_push_is_refused()
        with competing:
            receipt, _ = self.promote(preimage=previous)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.pushes, [], "the publisher's own push ran")
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(self.effects(receipt), [("push", "rejected")])
        self.assertIn("assets_after_push", receipt["observations"])
        self.assertEqual(self.stable(), receipt["identities"]["promotion_commit"])

    def blind_after_push(self):
        """Fail every `git ls-remote` once a push has been sent."""
        inner, pushed = self.publisher.GIT, []

        def blind(command, env):
            if "ls-remote" in command and pushed:
                return subprocess.CompletedProcess(command, 128, b"", b"fatal: injected")
            if "push" in command:
                pushed.append(command)
            return inner(command, env)
        return unittest.mock.patch.object(self.publisher, "GIT", blind)

    def test_a_failed_readback_keeps_a_push_that_git_reported_as_no_write(self):
        # The porcelain line decides the effect; the failed readback decides only the status.
        cases = (("up to date", "already-promoted", self.competitor_pushes_the_same_commit),
                 ("rejected", "rejected",
                  lambda: self.push_reporting_failure(False, False, "[rejected] (stale info)")))
        for label, outcome, push in cases:
            with self.subTest(label):
                previous = self.seed_stable(f"preimage {label}")
                self.pushes.clear()
                with push(), self.blind_after_push():
                    receipt, _ = self.promote(preimage=previous, expect=2)
                self.assertEqual(receipt["status"], "refused")
                self.assertEqual(self.effects(receipt), [("push", outcome)])

    def blind_readback_fetch(self):
        """Fail promote's readback fetch of the stable ref."""
        inner = self.publisher.GIT

        def blind(command, env):
            if "fetch" in command and command[-1].endswith(":refs/heads/readback"):
                return subprocess.CompletedProcess(command, 128, b"", b"fatal: injected")
            return inner(command, env)
        return unittest.mock.patch.object(self.publisher, "GIT", blind)

    def test_a_failed_readback_fetch_without_a_write_refuses(self):
        # A run that sent no write refuses on a failed read; the ref's recovery read stays its next action.
        def competing_refusal():
            competing, _ = self.competitor_delivers_and_the_push_is_refused()
            return competing
        cases = (("already promoted", "already-promoted", None),
                 ("up to date", "already-promoted", self.competitor_pushes_the_same_commit),
                 ("refused, ref at the target", "rejected", competing_refusal))
        for label, outcome, push in cases:
            with self.subTest(label):
                previous = self.seed_stable(f"preimage {label}")
                if push is None:
                    self.promote(preimage=previous)
                with push() if push else contextlib.nullcontext(), self.blind_readback_fetch():
                    receipt, stderr = self.promote(preimage=previous, expect=2)
                self.assertEqual(receipt["status"], "refused")
                self.assertEqual(self.effects(receipt), [("push", outcome)])
                self.assertRegex(stderr, "could not be read back")
                self.assert_stable_ref_recovery(receipt)

    def test_a_failed_push_without_a_refusal_line_is_unknown(self):
        for label, apply, move in (("applied, then moved", True, True), ("not applied", False, False)):
            with self.subTest(label):
                previous = self.seed_stable(f"preimage {label}")
                with self.push_reporting_failure(apply, move):
                    receipt, stderr = self.promote(preimage=previous, expect=4)
                self.assertEqual(receipt["status"], "unknown")
                self.assertEqual(self.effects(receipt), [("push", "unknown")])
                self.assertNotRegex(stderr, "refused")
                self.assert_stable_ref_recovery(receipt)

    def test_a_failed_download_read_after_the_push_is_unknown(self):
        original = self.publisher.GitHub.public_bytes

        def unreadable(instance, tag, name):
            if self.pushes:
                raise self.publisher.ApiError("GET", "releases/download", reason="no response")
            return original(instance, tag, name)

        with unittest.mock.patch.object(self.publisher.GitHub, "public_bytes", unreadable):
            receipt, _ = self.promote(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.effects(receipt), [("push", "applied")])

    def test_the_assets_are_checked_again_after_an_applied_push(self):
        receipt, _ = self.promote()
        self.assertEqual(set(receipt["observations"]["assets_after_push"]["anonymous_downloads"].values()), {200})
        receipt, _ = self.promote()  # no push, so no check after one
        self.assertNotIn("assets_after_push", receipt["observations"])

    def test_an_unpublished_release_refuses(self):
        self.stub.releases[self.release_id]["draft"] = True
        _, stderr = self.promote(expect=2)
        self.assertRegex(stderr, "still a draft")
        self.assertIsNone(self.stable())

    def test_a_malformed_preimage_or_remote_refuses(self):
        _, stderr = self.promote(preimage="main", expect=2)
        self.assertRegex(stderr, "full commit ID or 'absent'")
        actions = {"GITHUB_ACTIONS": "true", "GITHUB_WORKFLOW_REF": self.publisher.WORKFLOW_REF}
        with unittest.mock.patch.dict(os.environ, actions):  # past the context guard, to the remote's own check
            status, _, stderr = self.run_cli("promote", *self.common(), "--stable-preimage", "absent",
                                             "--git-remote", "https://github.com/agent-sh/computer-use-linux.git",
                                             *sum((["--receipt", p] for p in self.promote_receipts()), []))
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "must be the repository")
        self.assertEqual(self.pushes, [])


# --------------------------------------------------------------------------
# Declared catalog-only route


class CatalogOnlyTest(PublisherCase):
    ACCOUNT_ZIP = f"computer-use-linux-{REAL}-account.zip"

    def setUp(self):
        super().setUp()
        self.remote = self.tmp / "remote.git"
        self.git_env = builder_tests.git_env()
        subprocess.run(["git", "init", "--quiet", "--bare", "--template=", "--object-format=sha1", str(self.remote)],
                       check=True, env=self.git_env)
        subprocess.run(["git", "-C", str(self.remote), "config", "receive.denyNonFastForwards", "true"], check=True,
                       env=self.git_env)

    def cat_common(self, unit=None, digest=None, archive=None):
        source = ["--unit-archive", archive] if archive is not None else ["--unit", unit or self.fixture.catalog_unit]
        return ["--api-url", self.stub.base, "--uploads-url", f"{self.stub.base}/uploads",
                "--download-base", self.stub.base, *source,
                "--manifest-sha256", self.fixture.catalog_digest if digest is None else digest]

    def cat_receipt(self, kind, status="pass", route=None, observations=None, **identities):
        if observations is None:
            observations = {"fixture": True}
            if kind == "native":
                observations["runtime_sha256"] = self.fixture.catalog_manifest["runtime"]["sha256"]
        return self.receipt(kind, status=status, digest=self.fixture.catalog_digest, route=route,
                            observations=observations, **identities)

    def cat_op(self, name, *extra, receipts=(), expect=0, unit=None, digest=None, archive=None, env=None):
        out = self.tmp / f"cat-{name}-receipt-{len(list(self.tmp.iterdir()))}.json"
        args = [name, *self.cat_common(unit=unit, digest=digest, archive=archive), *extra, "--receipt-out", out]
        for path in receipts:
            args += ["--receipt", path]
        with (unittest.mock.patch.dict(os.environ, env) if env else contextlib.nullcontext()):
            status, stdout, stderr = self.run_cli(*args)
        self.assertEqual(status, expect, stderr + stdout)
        receipt = json.loads(out.read_text())
        self.assertEqual(receipt["schema"], "computer-use-linux/release-receipt/v1")
        self.assertEqual(set(receipt), set(self.publisher.RECEIPT_KEYS))
        self.assertEqual(list(self.publisher.public_findings(receipt)), [], "an emitted receipt is not public-safe")
        return receipt, stdout, stderr, out.read_text()

    def cat_check(self, operation, receipts, *, unit=None, digest=None, archive=None):
        before = list(self.stub.requests)
        args = ["check", "--operation", operation, *self.cat_common(unit=unit, digest=digest, archive=archive)[6:],
                *sum((["--receipt", path] for path in receipts), [])]
        status, stdout, stderr = self.run_cli(*args)
        self.assertEqual(self.stub.requests, before)
        return status, stdout, stderr

    def stable(self):
        result = subprocess.run(["git", "-C", str(self.remote), "rev-parse", "--verify", "--quiet",
                                 "refs/heads/latest-stable"], stdout=subprocess.PIPE, env=self.git_env)
        return result.stdout.decode().strip() or None

    def test_catalog_only_check_stage_publish_promote_uses_two_assets_and_three_receipts(self):
        expected = sorted(self.fixture.catalog_assets())
        self.assertEqual(len(expected), 2)
        self.assertNotIn(self.ACCOUNT_ZIP, expected)

        construction = self.cat_receipt("construction")
        status, stdout, stderr = self.cat_check("stage", [construction])
        self.assertEqual(status, 0, stderr)
        self.assertEqual(json.loads(stdout)["status"], "valid")

        draft_receipt, _, _, _ = self.cat_op("stage", receipts=[construction])
        self.assertEqual(draft_receipt["status"], "pass")
        self.assertNotIn("both routes", draft_receipt["next_action"])
        release_id = draft_receipt["identities"]["release_id"]
        self.assertEqual(self.asset_names(release_id), expected)
        self.assertEqual([asset["name"] for asset in draft_receipt["identities"]["assets"]], expected)
        draft_path = self.save(draft_receipt, "cat-draft.json")

        publish_receipts = [draft_path, self.cat_receipt("native"), self.cat_receipt("route", route="catalog")]
        status, stdout, stderr = self.cat_check("publish", publish_receipts)
        self.assertEqual(status, 0, stderr)
        self.assertEqual(len(json.loads(stdout)["receipts"]), 3)

        pub_receipt, _, _, _ = self.cat_op("publish", receipts=publish_receipts)
        self.assertEqual(pub_receipt["status"], "pass")
        self.assertNotIn("both routes", pub_receipt["next_action"])
        self.assertFalse(self.stub.releases[release_id]["draft"])
        self.assertEqual(self.asset_names(release_id), expected)
        self.assertEqual([asset["name"] for asset in pub_receipt["identities"]["assets"]], expected)
        pub_path = self.save(pub_receipt, "cat-publication.json")

        promote_receipts = [pub_path, self.cat_receipt("public-download"), self.cat_receipt("route", route="catalog")]
        status, stdout, stderr = self.cat_check("promote", promote_receipts)
        self.assertEqual(status, 0, stderr)
        self.assertEqual(len(json.loads(stdout)["receipts"]), 3)

        promo_receipt, _, _, _ = self.cat_op("promote", "--stable-preimage", "absent", "--git-remote", self.remote,
                                             receipts=promote_receipts)
        self.assertEqual(promo_receipt["status"], "pass")
        self.assertEqual(sorted(promo_receipt["observations"]["anonymous_downloads"]), expected)
        self.assertEqual(self.stable(), self.fixture.catalog_manifest["catalog"]["commit"])

    def stage_catalog_only(self):
        draft_receipt, _, _, _ = self.cat_op("stage", receipts=[self.cat_receipt("construction")])
        return draft_receipt["identities"]["release_id"], self.save(draft_receipt, "cat-draft.json"), draft_receipt

    def publish_catalog_only(self):
        release_id, draft_path, _ = self.stage_catalog_only()
        pub_receipt, _, _, _ = self.cat_op(
            "publish", receipts=[draft_path, self.cat_receipt("native"), self.cat_receipt("route", route="catalog")])
        return release_id, self.save(pub_receipt, "cat-publication.json"), pub_receipt

    def test_undeclared_account_zip_and_unknown_route_receipts_are_refused_without_echoing(self):
        actions = {"GITHUB_ACTIONS": "true", "GITHUB_WORKFLOW_REF": self.publisher.WORKFLOW_REF}
        _, draft_path, _ = self.stage_catalog_only()
        pub_receipt, _, _, _ = self.cat_op(
            "publish", receipts=[draft_path, self.cat_receipt("native"), self.cat_receipt("route", route="catalog")])
        pub_path = self.save(pub_receipt, "cat-pub.json")

        # Supplying an account_zip route receipt (alone or with catalog) or an unknown/secret route name refuses
        # for both publish and promote (check and effect) and never echoes the undeclared route name.
        for operation, base in (("publish", [draft_path, self.cat_receipt("native")]),
                                ("promote", [pub_path, self.cat_receipt("public-download")])):
            extra_args = ("--stable-preimage", "absent", "--git-remote", self.remote) if operation == "promote" else ()
            for label, route_name, with_catalog, secret_parts in (
                    ("undeclared account_zip alone", "account_zip", False, ("account_zip",)),
                    ("undeclared account_zip alongside catalog", "account_zip", True, ("account_zip",)),
                    ("unknown route with secret", "token=abc123", True, ("token=abc123", "abc123")),
                    ("unhashable route value", ["catalog"], True, ())):
                with self.subTest(operation=operation, case=label):
                    bad = self.cat_receipt("route", route="placeholder")
                    record = json.loads(bad.read_text())
                    record["identities"]["route"] = route_name
                    bad.write_text(json.dumps(record))
                    receipts = [*base, bad] + ([self.cat_receipt("route", route="catalog")] if with_catalog else [])

                    status, stdout, stderr = self.cat_check(operation, receipts)
                    self.assertEqual(status, 2, stdout + stderr)
                    self.assertRegex(stderr, f"is not a receipt {operation} takes")
                    for part in secret_parts:
                        self.assertNotIn(part, stderr)
                        self.assertNotIn(part, stdout)

                    before = list(self.stub.requests)
                    receipt, stdout, stderr, text = self.cat_op(
                        operation, *extra_args, receipts=receipts, expect=2, env=actions)
                    self.assertEqual(self.stub.requests, before)
                    self.assertEqual(receipt["status"], "refused")
                    self.assertIn(f"is not a receipt {operation} takes", receipt["observations"]["result"])
                    for part in secret_parts:
                        for where, content in (("receipt", text), ("stdout", stdout), ("stderr", stderr)):
                            self.assertNotIn(part, content, f"{part!r} echoed in {where}")

    def test_catalog_route_receipt_defects_refuse_publish_and_promote(self):
        _, draft_path, _ = self.stage_catalog_only()
        pub_receipt, _, _, _ = self.cat_op(
            "publish", receipts=[draft_path, self.cat_receipt("native"), self.cat_receipt("route", route="catalog")])
        pub_path = self.save(pub_receipt, "cat-pub.json")

        for operation, base in (("publish", [draft_path, self.cat_receipt("native")]),
                                ("promote", [pub_path, self.cat_receipt("public-download")])):
            extra_args = ("--stable-preimage", "absent", "--git-remote", self.remote) if operation == "promote" else ()
            one_catalog = self.cat_receipt("route", route="catalog")
            cases = (
                ("missing catalog route", list(base), f"{operation} requires a passing route receipt for route catalog"),
                ("failed catalog route", [*base, self.cat_receipt("route", status="fail", route="catalog")],
                 "route catalog status is 'fail', not 'pass'"),
                ("unknown catalog route", [*base, self.cat_receipt("route", status="unknown", route="catalog")],
                 "route catalog status is 'unknown', not 'pass'"),
                ("refused catalog route", [*base, self.cat_receipt("route", status="refused", route="catalog")],
                 "route catalog status is 'refused', not 'pass'"),
                ("empty observations", [*base, self.cat_receipt("route", route="catalog", observations={})],
                 "the route receipt for route catalog has no observations"),
                ("duplicate catalog route (distinct)", [*base, self.cat_receipt("route", route="catalog"),
                                                        self.cat_receipt("route", route="catalog")],
                 "more than one route receipt for catalog"),
                ("duplicate catalog route (identical)", [*base, one_catalog, one_catalog],
                 "a receipt is supplied twice"),
            )
            for label, receipts, pattern in cases:
                with self.subTest(operation=operation, case=label):
                    status, _, stderr = self.cat_check(operation, receipts)
                    self.assertEqual(status, 2, stderr)
                    self.assertRegex(stderr, pattern)
                    before = list(self.stub.requests)
                    receipt, _, stderr, _ = self.cat_op(operation, *extra_args, receipts=receipts, expect=2)
                    self.assertEqual(self.stub.requests, before)
                    self.assertEqual(receipt["status"], "refused")
                    self.assertRegex(stderr, pattern)
        self.assertIsNone(self.stable())

    def test_draft_receipt_binding_account_zip_refuses_catalog_only_publish(self):
        _, _, draft_receipt = self.stage_catalog_only()
        forged = copy.deepcopy(draft_receipt)
        forged["identities"]["assets"].append({
            "id": 999999, "name": self.ACCOUNT_ZIP, "size": 12, "state": "uploaded", "digest": None})
        forged_path = self.save(forged, "draft-with-account.json")
        receipts = [forged_path, self.cat_receipt("native"), self.cat_receipt("route", route="catalog")]
        status, _, stderr = self.cat_check("publish", receipts)
        self.assertEqual(status, 2, stderr)
        self.assertIn("the draft receipt does not bind each approved asset once", stderr)
        before = list(self.stub.requests)
        receipt, _, stderr, _ = self.cat_op("publish", receipts=receipts, expect=2)
        self.assertEqual(self.stub.requests, before)
        self.assertEqual(receipt["next_action"], self.publisher.STAGE_AGAIN)
        self.assertIn("the draft receipt does not bind each approved asset once", stderr)

    def test_publisher_independently_refuses_invalid_or_contradictory_manifest_routes(self):
        actions = {"GITHUB_ACTIONS": "true", "GITHUB_WORKFLOW_REF": self.publisher.WORKFLOW_REF}
        good = copy.deepcopy(self.fixture.catalog_manifest["allocation"]["routes"]["catalog"])
        account_asset = next(a for a in self.fixture.manifest["assets"] if a["role"] == "account_zip")
        account_pkg = copy.deepcopy(self.fixture.manifest["packages"]["account_zip"])
        secret_route = "token=abc123"

        cases = (
            ("missing routes", lambda m: m["allocation"].pop("routes"),
             "must declare exactly the catalog route or both account_zip and catalog routes"),
            ("null routes", lambda m: m["allocation"].update(routes=None),
             "must declare exactly the catalog route or both account_zip and catalog routes"),
            ("empty routes", lambda m: m["allocation"].update(routes={}),
             "must declare exactly the catalog route or both account_zip and catalog routes"),
            ("unknown route", lambda m: m["allocation"]["routes"].update({secret_route: good}),
             "must declare exactly the catalog route or both account_zip and catalog routes"),
            ("without catalog", lambda m: m["allocation"].update(routes={"account_zip": good}),
             "must declare exactly the catalog route or both account_zip and catalog routes"),
            ("asset contradicts routes", lambda m: m["assets"].insert(0, copy.deepcopy(account_asset)),
             "assets do not match its declared routes"),
            ("unhashable asset role", lambda m: m["assets"][0].update(role=["catalog"]),
             "assets do not match its declared routes"),
            ("package contradicts routes", lambda m: m["packages"].update(account_zip=copy.deepcopy(account_pkg)),
             "packages do not match its declared routes"),
        )
        for index, (label, mutate, pattern) in enumerate(cases):
            with self.subTest(case=label):
                unit = self.tmp / f"bad-unit-{index}"
                shutil.copytree(self.fixture.catalog_unit, unit)
                manifest = copy.deepcopy(self.fixture.catalog_manifest)
                mutate(manifest)
                data = json.dumps(manifest).encode()
                (unit / "release-manifest.json").write_bytes(data)
                digest = sha256(data)
                construction = self.receipt("construction", digest=digest)

                # Normal path (builder + publisher) refuses before any request without leaking unknown route names.
                before = list(self.stub.requests)
                receipt, stdout, stderr, text = self.cat_op(
                    "stage", receipts=[construction], expect=2, unit=unit, digest=digest, env=actions)
                self.assertEqual(self.stub.requests, before)
                self.assertEqual(receipt["status"], "refused")
                for part in (secret_route, "abc123"):
                    for where, content in (("receipt", text), ("stdout", stdout), ("stderr", stderr)):
                        self.assertNotIn(part, content, f"{part!r} echoed in {where}")

                # Independent publisher check: even with BUILDER validation bypassed, publish.py still fails closed.
                with unittest.mock.patch.object(self.publisher.BUILDER, "validate_manifest", lambda m: None), \
                        unittest.mock.patch.object(self.publisher.BUILDER, "verify_outputs", lambda m, d: None):
                    receipt, stdout, stderr, text = self.cat_op(
                        "stage", receipts=[construction], expect=2, unit=unit, digest=digest, env=actions)
                self.assertEqual(self.stub.requests, before)
                self.assertEqual(receipt["status"], "refused")
                self.assertIn(pattern, receipt["observations"]["result"])
                for part in (secret_route, "abc123"):
                    for where, content in (("receipt", text), ("stdout", stdout), ("stderr", stderr)):
                        self.assertNotIn(part, content, f"{part!r} echoed in {where}")

        # Repeated JSON key inside allocation.routes refuses before any request.
        with self.subTest(case="repeated route JSON key"):
            unit = self.tmp / "dup-route-unit"
            shutil.copytree(self.fixture.catalog_unit, unit)
            raw = self.fixture.catalog_manifest_bytes.decode()
            dup = raw.replace('"catalog": {', '"catalog": ' + json.dumps(good) + ', "catalog": {', 1)
            self.assertNotEqual(dup, raw)
            data = dup.encode()
            (unit / "release-manifest.json").write_bytes(data)
            digest = sha256(data)
            before = list(self.stub.requests)
            receipt, _, _, _ = self.cat_op(
                "stage", receipts=[self.receipt("construction", digest=digest)], expect=2, unit=unit, digest=digest)
            self.assertEqual(self.stub.requests, before)
            self.assertEqual(receipt["status"], "refused")

    def test_stray_account_zip_in_unit_tar_or_directory_is_refused_and_never_uploaded(self):
        actions = {"GITHUB_ACTIONS": "true", "GITHUB_WORKFLOW_REF": self.publisher.WORKFLOW_REF}
        account_bytes = self.fixture.assets()[self.ACCOUNT_ZIP]
        # Pack a catalog-only unit tar that also contains the account ZIP.
        tar_path = self.tmp / "catalog-with-stray-account.tar"
        with tarfile.open(tar_path, "w") as tar:
            for path in sorted(self.fixture.catalog_unit.iterdir()):
                tar.add(path, arcname=path.name)
            info = tarfile.TarInfo(self.ACCOUNT_ZIP)
            info.size = len(account_bytes)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(account_bytes))

        construction = self.cat_receipt("construction")
        status, _, stderr = self.cat_check("stage", [construction], archive=tar_path)
        self.assertEqual(status, 2, stderr)
        self.assertIn("builder refuses the unit", stderr)

        receipt, stdout, stderr, text = self.cat_op(
            "stage", receipts=[construction], expect=2, archive=tar_path, env=actions)
        self.assertEqual(receipt["status"], "refused")
        self.assertEqual(self.stub.requests, [])
        self.assertEqual(self.stub.releases, {})
        self.assertEqual(self.stub.assets, {})
        for where, content in (("receipt", text), ("stdout", stdout), ("stderr", stderr)):
            self.assertNotIn(self.ACCOUNT_ZIP, content, f"stray name leaked into {where}")

        # Independent publisher guard: even with BUILDER.verify_outputs bypassed, publish.py still refuses the stray tar
        # entry without uploading or leaking its filename.
        with unittest.mock.patch.object(self.publisher.BUILDER, "verify_outputs", lambda m, d: None):
            receipt, stdout, stderr, text = self.cat_op(
                "stage", receipts=[construction], expect=2, archive=tar_path, env=actions)
        self.assertEqual(receipt["status"], "refused")
        self.assertEqual(self.stub.requests, [])
        self.assertIn("unexpected or non-regular entry", receipt["observations"]["result"])
        for where, content in (("receipt", text), ("stdout", stdout), ("stderr", stderr)):
            self.assertNotIn(self.ACCOUNT_ZIP, content, f"stray name leaked into {where}")

        # Same refusal when a stray account ZIP sits inside a --unit directory.
        stray_dir = self.tmp / "catalog-dir-with-stray-account"
        shutil.copytree(self.fixture.catalog_unit, stray_dir)
        (stray_dir / self.ACCOUNT_ZIP).write_bytes(account_bytes)
        receipt, stdout, stderr, text = self.cat_op(
            "stage", receipts=[construction], expect=2, unit=stray_dir, env=actions)
        self.assertEqual(receipt["status"], "refused")
        self.assertEqual(self.stub.requests, [])
        for where, content in (("receipt", text), ("stdout", stdout), ("stderr", stderr)):
            self.assertNotIn(self.ACCOUNT_ZIP, content, f"stray name leaked into {where}")

    def test_stray_account_asset_on_github_refuses_stage_publish_promote_and_reverts(self):
        actions = {"GITHUB_ACTIONS": "true", "GITHUB_WORKFLOW_REF": self.publisher.WORKFLOW_REF}
        account_bytes = self.fixture.assets()[self.ACCOUNT_ZIP]

        # 1. Stray account ZIP on an existing GitHub draft refuses stage without uploading anything.
        with self.subTest("stage refuses stray account asset on draft"):
            draft_id = self.stub.add_release(draft=True, target=self.fixture.candidate)
            stray_id = self.stub.add_asset(draft_id, self.ACCOUNT_ZIP, account_bytes)
            receipt, stdout, stderr, text = self.cat_op(
                "stage", receipts=[self.cat_receipt("construction")], expect=2, env=actions)
            self.assertEqual(receipt["status"], "refused")
            self.assertIn(f"unapproved asset (ID {stray_id})", receipt["observations"]["result"])
            self.assertEqual(self.effects(receipt), [])
            for where, content in (("receipt", text), ("stdout", stdout), ("stderr", stderr)):
                self.assertNotIn(self.ACCOUNT_ZIP, content)

        # 2. Stray account ZIP added to draft before publish refuses with no write.
        with self.subTest("publish refuses stray account asset before write"):
            self.reset()
            release_id, draft_path, _ = self.stage_catalog_only()
            stray_id = self.stub.add_asset(release_id, self.ACCOUNT_ZIP, account_bytes)
            receipt, _, stderr, _ = self.cat_op(
                "publish", receipts=[draft_path, self.cat_receipt("native"), self.cat_receipt("route", route="catalog")],
                expect=2)
            self.assertEqual(receipt["status"], "refused")
            self.assertIn(f"unapproved asset (ID {stray_id})", stderr)
            self.assertEqual(self.stub.count("publish"), 0)
            self.assertTrue(self.stub.releases[release_id]["draft"])

        # 3. Stray account ZIP appearing on GitHub in the publish window triggers revert-to-draft and fails closed.
        with self.subTest("stray account asset in publish window reverts to draft"):
            self.reset()
            release_id, draft_path, _ = self.stage_catalog_only()
            stray_holder = []

            def inject_account_zip(stub):
                stray_holder.append(stub.add_asset(release_id, self.ACCOUNT_ZIP, account_bytes))
            self.stub.before["publish"] = inject_account_zip
            receipt, stdout, stderr, text = self.cat_op(
                "publish", receipts=[draft_path, self.cat_receipt("native"), self.cat_receipt("route", route="catalog")],
                expect=3, env=actions)
            self.assertEqual(receipt["status"], "fail")
            self.assertEqual(self.effects(receipt), [("publish", "applied"), ("revert-to-draft", "applied")])
            self.assertTrue(self.stub.releases[release_id]["draft"], "release must be reverted to draft")
            self.assertIn(f"unapproved asset (ID {stray_holder[0]})", receipt["observations"]["result"])
            for where, content in (("receipt", text), ("stdout", stdout), ("stderr", stderr)):
                self.assertNotIn(self.ACCOUNT_ZIP, content)

        # 4. Stray account ZIP added to published release refuses promote with no push.
        with self.subTest("promote refuses stray account asset on published release"):
            self.reset()
            release_id, pub_path, _ = self.publish_catalog_only()
            stray_id = self.stub.add_asset(release_id, self.ACCOUNT_ZIP, account_bytes)
            receipt, _, stderr, _ = self.cat_op(
                "promote", "--stable-preimage", "absent", "--git-remote", self.remote,
                receipts=[pub_path, self.cat_receipt("public-download"), self.cat_receipt("route", route="catalog")],
                expect=2)
            self.assertEqual(receipt["status"], "refused")
            self.assertIn(f"unapproved asset (ID {stray_id})", stderr)
            self.assertIsNone(self.stable())


# --------------------------------------------------------------------------
# observe and its consumer


class ObserveTest(PublisherCase):
    def observe(self, *extra, expect=0):
        status, stdout, stderr = self.run_cli("observe", "--api-url", self.stub.base, "--full-version", REAL, *extra)
        self.assertEqual(status, expect, stderr)
        return json.loads(stdout) if status == 0 else stderr

    def test_the_builder_consumes_the_observed_publication_state(self):
        builder = load_module(self.fixture.repo / ".agents/fork-release/build.py", "consumer_builder")
        path = self.tmp / "state.json"
        path.write_text(json.dumps(self.observe("--publication-state")))
        self.assertEqual(builder.publication_state(path, REAL),
                         {"tag_object": None, "tag_object_type": None, "release_id": None})
        manifest = self.tmp / "manifest.json"
        manifest.write_bytes(self.fixture.manifest_bytes)
        self.assertEqual(builder_tests.run_cli(builder, "validate", manifest, "--publication-state", path)[0], 0)
        receipt, _ = self.stage()
        path.write_text(json.dumps(self.observe("--publication-state")))
        self.assertEqual(builder.publication_state(path, REAL)["release_id"], receipt["identities"]["release_id"])
        # Once staged, the draft's identity belongs in the draft receipt, so a renewed construction refuses (#69).
        status, _, stderr = builder_tests.run_cli(builder, "validate", manifest, "--publication-state", path)
        self.assertEqual(status, 2, stderr)

    def test_the_full_observation_is_refused_in_actions(self):
        # Workflow logs are public: in Actions only the validated publication state is printed.
        self.stage()
        with unittest.mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            status, stdout, stderr = self.run_cli("observe", "--api-url", self.stub.base, "--full-version", REAL)
            self.assertEqual((status, stdout), (2, ""))
            self.assertIn("the full observation is local-only", stderr)
            status, stdout, _ = self.run_cli("observe", "--api-url", self.stub.base, "--full-version", REAL,
                                             "--publication-state")
            self.assertEqual(status, 0)
            self.assertIn("release_id", json.loads(stdout))

    def test_observation_reads_drafts_and_assets_without_writing(self):
        self.stage()
        calls = list(self.stub.calls)
        observed = self.observe()
        self.assertEqual(self.stub.calls, calls)
        (release,) = observed["releases"]
        self.assertTrue(release["draft"])
        self.assertEqual(sorted(a["name"] for a in release["assets"]), sorted(self.fixture.assets()))

    def test_observation_shows_each_release_s_own_endpoint_beside_the_listing(self):
        # publish refuses while the two records disagree and names `observe` as the way to see when they agree.
        receipt, _ = self.stage()
        self.release_id = receipt["identities"]["release_id"]

        def release():
            observed = self.observe()
            assert isinstance(observed, dict)
            (listed,) = observed["releases"]
            return listed
        with self.record_shows("endpoint", draft=False):
            listed = release()
        self.assertTrue(listed["draft"])
        self.assertEqual({key: value for key, value in listed["endpoint"].items() if key != "assets"},
                         {"draft": False, "prerelease": False, "tag_name": TAG,
                          "target_commitish": self.fixture.candidate})
        with unittest.mock.patch.object(self.publisher.GitHub, "release", lambda instance, release_id: None):
            self.assertIsNone(release()["endpoint"])

    def test_observation_shows_the_asset_list_of_every_read_publish_compares(self):
        # A next action that names `observe` to compare asset lists can see every read the asset agreement rule
        # judges, apart from GitHub's answer to an update: the asset listing, the releases listing's record, and the
        # release's own endpoint, each apart; a record that lists none, or a malformed list, is told from an empty one.
        self.stage()

        def shown(edit=lambda assets: assets, methods=()):
            with self.embeds(edit, methods):
                (release,) = self.observe()["releases"]
            return ([{"id": asset["id"], "name": asset["name"]} for asset in release["assets"]],
                    release["listing_assets"], release["endpoint"]["assets"])
        listed, in_listing, at_endpoint = shown()
        self.assertEqual([sorted(shows, key=repr) for shows in (in_listing, at_endpoint)],
                         [sorted(listed, key=repr)] * 2)
        self.assertEqual(shown(lambda assets: assets[1:], ("release",)), (listed, in_listing, at_endpoint[1:]))
        self.assertEqual(shown(lambda assets: assets[1:], ("releases_for_tag",)), (listed, in_listing[1:], at_endpoint))
        for edit, expected in ((lambda assets: None, None), (lambda assets: [], []),
                               (lambda assets: assets + [{"id": "x", "name": "y"}], "malformed"),
                               (lambda assets: "assets", "malformed")):
            with self.subTest(expected=expected):
                self.assertEqual(shown(edit, ("release", "releases_for_tag"))[1:], (expected, expected))

    def test_an_ambiguous_state_refuses_a_publication_state_record(self):
        self.stub.add_release(target=self.fixture.candidate)
        self.stub.add_release(target=self.fixture.candidate)
        self.assertRegex(self.observe("--publication-state", expect=2), "ambiguous")


# --------------------------------------------------------------------------
# Workflow source


def jobs(text):
    """Return {job: block text} for the top-level jobs mapping of a workflow."""
    body = text.split("\njobs:\n", 1)[1]
    blocks, name = {}, None
    for line in body.splitlines():
        match = re.fullmatch(r"  ([A-Za-z0-9_-]+):", line)
        if match:
            name = match.group(1)
            blocks[name] = []
        elif name:
            blocks[name].append(line)
    return {key: "\n".join(lines) for key, lines in blocks.items()}


def job_permissions(block):
    match = re.search(r"\n    permissions:\n((?:      .*\n?)+)", "\n" + block + "\n")
    if not match:
        return None
    return {line.split(":")[0].strip(): line.split(":")[1].split("#")[0].strip()
            for line in match.group(1).splitlines() if line.strip()}


class WorkflowTest(unittest.TestCase):
    WORKFLOW = "fork-release-publish.yml"
    EFFECT_JOBS = {"effect"}
    # Every input is public-safe: a step name, run and artifact identifiers of this repository, digests, a commit ID.
    INPUTS = {"step", "unit_run_id", "unit_artifact", "manifest_sha256", "receipt_sha256", "receipt_runs",
              "stable_preimage"}

    def text(self):
        return (WORKFLOWS / self.WORKFLOW).read_text()

    def test_the_publisher_workflow_confines_write_access(self):
        text = self.text()
        guard = "github.repository == 'nisavid/computer-use-linux' && github.ref == 'refs/heads/main'"
        on = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertEqual(re.findall(r"(?m)^  ([a-z_]+):", on), ["workflow_dispatch"])
        self.assertRegex(text, r"(?m)^permissions: \{\}$")
        self.assertRegex(text, r"(?m)^concurrency:\n  group: fork-release-publication\n  cancel-in-progress: false$")
        self.assertNotIn("secrets.", text)
        self.assertNotIn("pull_request", text)
        blocks = jobs(text)
        self.assertEqual(set(blocks), {"validate"} | self.EFFECT_JOBS)
        writers = set()
        for job, block in blocks.items():
            permissions = job_permissions(block)
            self.assertIsNotNone(permissions, f"{job} must declare its permissions")
            self.assertEqual(set(permissions), {"contents", "actions"}, job)
            self.assertEqual(permissions["actions"], "read", job)
            if permissions["contents"] == "write":
                writers.add(job)
            else:
                self.assertEqual(permissions["contents"], "read", job)
            self.assertIn(guard, " ".join(block.split()), f"{job} lacks the repository and main guard")
            self.assertIn("bash .agents/fork-release/run-in-actions.sh", block, job)
            if job in self.EFFECT_JOBS:
                self.assertRegex(block, r"\n    needs: validate\n", job)
                # exec, here and in the script: the publisher is the step's process and receives its signals.
                self.assertIn("run: exec bash .agents/fork-release/run-in-actions.sh run", block)
                # A run whose receipt is missing fails its job rather than passing without the record.
                self.assertRegex(block, r"(?m)path: \$\{\{ runner\.temp \}\}/fork-release/out/\n"
                                        r" +if-no-files-found: error$")
            else:
                self.assertIn("run-in-actions.sh check", block)
                self.assertNotIn("GITHUB_TOKEN:", block, "only the effect job holds the write token for the publisher")
        self.assertEqual(writers, self.EFFECT_JOBS)
        for line in text.splitlines():
            if "uses:" in line:
                self.assertRegex(line, r"uses: [\w./-]+@[0-9a-f]{40}( |$)")
        self.assertEqual(text.count("actions/checkout@"), text.count("persist-credentials: false"))

    def test_inputs_are_public_safe_and_reach_scripts_only_through_the_environment(self):
        text = self.text()
        inputs = text.split("    inputs:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertEqual(set(re.findall(r"(?m)^      ([a-z0-9_]+):$", inputs)), self.INPUTS)
        self.assertNotRegex(inputs.lower(), r"base64|receipts:|token|account|path")
        for match in re.finditer(r"\$\{\{ *inputs\.([a-z0-9_]+) *\}\}", text):
            self.assertIn(match.group(1), self.INPUTS)
            line = text[text.rfind("\n", 0, match.start()) + 1:text.find("\n", match.end())]
            self.assertRegex(line, r"^ +[A-Z0-9_]+:\s", line)
        script = (ROOT / ".agents/fork-release/run-in-actions.sh").read_text()
        for name in ("STEP", "UNIT_RUN_ID", "UNIT_ARTIFACT", "MANIFEST_SHA256", "RECEIPT_SHA256", "RECEIPT_RUNS",
                     "STABLE_PREIMAGE"):
            self.assertRegex(script, rf"\${{?{name}\b", f"the script must check {name}")
        self.assertNotIn("set -x", script)
        self.assertRegex(script, r'(?m)^  exec python3 "\$publisher" check --operation "\$STEP" ')
        self.assertRegex(script, r'(?m)^exec python3 "\$publisher" "\$STEP" ')
        work = re.search(r'(?m)^work="\$RUNNER_TEMP/([^"]+)"$', script).group(1)
        out = re.search(r'--receipt-out "\$work/([^"$]+)/\$STEP-receipt\.json"', script).group(1)
        upload = re.search(r"(?m)^ +path: \$\{\{ runner\.temp \}\}/(\S+)$", text).group(1)
        self.assertEqual(f"{work}/{out}/", upload, "the effect job must upload the directory the script writes to")
        self.assertNotIn("eval", script)

    def test_the_stable_preimage_is_checked_before_any_download_in_both_modes(self):
        self.assertIn("STABLE_PREIMAGE: ${{ inputs.stable_preimage }}", jobs(self.text())["validate"])
        script = ROOT / ".agents/fork-release/run-in-actions.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "bin").mkdir()
            calls = tmp / "gh-calls"
            fake = tmp / "bin" / "gh"
            # The fake gh records that a download began, then fails it, which ends the script.
            fake.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\nexit 1\n')
            fake.chmod(0o755)
            base = {"PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp),
                    "GITHUB_REPOSITORY": OWNER_REPO, "UNIT_RUN_ID": "1", "UNIT_ARTIFACT": "unit",
                    "MANIFEST_SHA256": "a" * 64, "RECEIPT_SHA256": "b" * 64, "RECEIPT_RUNS": ""}
            refused = [("promote", None), ("promote", ""), ("promote", "c" * 39), ("promote", "Absent"),
                       ("stage", "c" * 39), ("publish", "latest")]
            accepted = [("promote", "absent"), ("promote", "c" * 40), ("stage", None), ("stage", ""),
                        ("publish", "absent"), ("publish", "c" * 40)]
            for mode in ("check", "run"):
                for (step, preimage), refuses in [(case, True) for case in refused] + [
                        (case, False) for case in accepted]:
                    with self.subTest(mode=mode, step=step, preimage=preimage):
                        calls.unlink(missing_ok=True)
                        env = base | {"STEP": step} | ({} if preimage is None else {"STABLE_PREIMAGE": preimage})
                        result = subprocess.run(["bash", str(script), mode], env=env, capture_output=True, text=True)
                        if refuses:
                            self.assertEqual(result.returncode, 2, result.stderr)
                            self.assertIn("stable_preimage must be a commit ID or absent", result.stderr)
                            self.assertFalse(calls.exists(), "the check must come before any download")
                        else:
                            self.assertEqual(result.returncode, 1, result.stderr)
                            self.assertTrue(calls.read_text().startswith("run download 1 "))

    def test_the_runner_hands_every_input_to_the_publisher(self):
        script = ROOT / ".agents/fork-release/run-in-actions.sh"
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "bin").mkdir()
            argv = tmp / "publisher-argv"
            # A fake gh: the unit download writes the archive, an earlier run's lookup names a completed publisher run
            # on main, and its receipt download writes one file. Nothing reaches GitHub.
            gh = tmp / "bin" / "gh"
            gh.write_text('#!/bin/sh\n'
                          'case "$1 $2" in\n'
                          '  "run download")\n'
                          '    while [ "$#" -gt 0 ]; do [ "$1" = --dir ] && dir=$2; shift; done\n'
                          '    mkdir -p "$dir"; : > "$dir/release-unit.tar"; : > "$dir/receipt.json" ;;\n'
                          '  "api repos/"*) echo ".github/workflows/fork-release-publish.yml main completed" ;;\n'
                          '  *) exit 1 ;;\n'
                          'esac\n')
            # A fake python3 records the publisher's argv, one argument per line, and writes nothing.
            python = tmp / "bin" / "python3"
            python.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{argv}"\n')
            for fake in (gh, python):
                fake.chmod(0o755)
            digests = ["d" * 64, "e" * 64]
            base = {"PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp),
                    "GITHUB_REPOSITORY": OWNER_REPO, "UNIT_RUN_ID": "1", "UNIT_ARTIFACT": "unit",
                    "MANIFEST_SHA256": "a" * 64, "RECEIPT_SHA256": ",".join(digests), "RECEIPT_RUNS": "7 8"}
            work = tmp / "fork-release"
            common = ["--unit-archive", f"{work}/unit-artifact/release-unit.tar", "--manifest-sha256", "a" * 64,
                      "--receipt-dir", f"{work}/unit-artifact", "--receipt-dir", f"{work}/receipts",
                      "--receipt-sha256", digests[0], "--receipt-sha256", digests[1]]
            publisher = str(script.parent / "publish.py")
            cases = [("check", "promote", [publisher, "check", "--operation", "promote", *common]),
                     ("run", "promote", [publisher, "promote", *common, "--stable-preimage", "f" * 40,
                                         "--receipt-out", f"{work}/out/promote-receipt.json"]),
                     ("run", "publish", [publisher, "publish", *common,
                                         "--receipt-out", f"{work}/out/publish-receipt.json"])]
            for mode, step, expected in cases:
                with self.subTest(mode=mode, step=step):
                    argv.unlink(missing_ok=True)
                    env = base | {"STEP": step} | ({"STABLE_PREIMAGE": "f" * 40} if step == "promote" else {})
                    result = subprocess.run(["bash", str(script), mode], env=env, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(argv.read_text().splitlines(), expected)

    def fake_runner(self, tmp):
        """A fake gh that records each call and answers an earlier run's lookup with $ORIGIN, and a fake python3 that
        writes nothing: the runner's base environment, and the file of gh calls."""
        (tmp / "bin").mkdir()
        calls = tmp / "gh-calls"
        gh = tmp / "bin" / "gh"
        gh.write_text('#!/bin/sh\n'
                      f'echo "$*" >> "{calls}"\n'
                      'case "$1 $2" in\n'
                      '  "run download")\n'
                      '    while [ "$#" -gt 0 ]; do [ "$1" = --dir ] && dir=$2; shift; done\n'
                      '    mkdir -p "$dir"; : > "$dir/release-unit.tar" ;;\n'
                      '  "api repos/"*) printf "%s\\n" "$ORIGIN" ;;\n'
                      '  *) exit 1 ;;\n'
                      'esac\n')
        python = tmp / "bin" / "python3"
        python.write_text('#!/bin/sh\nexit 0\n')
        for fake in (gh, python):
            fake.chmod(0o755)
        base = {"PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp), "STEP": "publish",
                "GITHUB_REPOSITORY": OWNER_REPO, "UNIT_RUN_ID": "1", "UNIT_ARTIFACT": "unit",
                "MANIFEST_SHA256": "a" * 64, "RECEIPT_SHA256": "b" * 64, "RECEIPT_RUNS": "",
                "ORIGIN": ".github/workflows/fork-release-publish.yml main completed"}
        return base, calls

    def test_receipt_lists_with_digits_of_another_script_are_refused_in_a_utf8_locale(self):
        # In a UTF-8 locale a bracket range such as [0-9] can match a fullwidth or Arabic-Indic digit, or a fullwidth
        # letter: the two list checks match in the C locale, so each is refused before any download.
        names = subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout.split()
        utf8 = next((name for name in names if name.lower().replace("-", "") == "en_us.utf8"), None)
        if utf8 is None:
            self.skipTest("no en_US UTF-8 locale on this host")
        script = ROOT / ".agents/fork-release/run-in-actions.sh"
        refused = [("RECEIPT_RUNS", "\uff17", "receipt_runs must hold only run IDs and spaces"),
                   ("RECEIPT_RUNS", "7 \u0668", "receipt_runs must hold only run IDs and spaces"),
                   ("RECEIPT_SHA256", "\uff42" * 64, "receipt_sha256 must hold only digests, commas, and spaces")]
        with tempfile.TemporaryDirectory() as tmp:
            base, calls = self.fake_runner(Path(tmp))
            for name, value, message in refused:
                with self.subTest(name=name, value=value):
                    calls.unlink(missing_ok=True)
                    result = subprocess.run(["bash", str(script), "run"], env=base | {"LC_ALL": utf8, name: value},
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(message, result.stderr)
                    self.assertFalse(calls.exists(), "the check must come before any download")

    def test_receipt_lists_with_a_line_break_or_a_tab_are_refused_before_any_download(self):
        # `read` takes only the first line of its input: a list split across lines would lose its later entries. Each
        # list holds only its entries, commas (for digests), and spaces, and is refused otherwise before any download.
        # A run named twice is refused there too: its receipt artifacts would be extracted twice into one folder.
        script = ROOT / ".agents/fork-release/run-in-actions.sh"
        digests = ("b" * 64, "c" * 64)
        refused = [("RECEIPT_SHA256", "\n".join(digests), "receipt_sha256 must hold only digests, commas, and spaces"),
                   ("RECEIPT_SHA256", "\t".join(digests), "receipt_sha256 must hold only digests, commas, and spaces"),
                   ("RECEIPT_SHA256", f"{digests[0]}\n", "receipt_sha256 must hold only digests, commas, and spaces"),
                   ("RECEIPT_RUNS", "7\n8", "receipt_runs must hold only run IDs and spaces"),
                   ("RECEIPT_RUNS", "7\t8", "receipt_runs must hold only run IDs and spaces"),
                   ("RECEIPT_RUNS", "7 8 7", "receipt_runs names run 7 twice")]
        accepted = [("RECEIPT_SHA256", ",".join(digests)), ("RECEIPT_SHA256", " ".join(digests)),
                    ("RECEIPT_SHA256", f"{digests[0]}, {digests[1]}"), ("RECEIPT_RUNS", "7 8"), ("RECEIPT_RUNS", "")]
        with tempfile.TemporaryDirectory() as tmp:
            base, calls = self.fake_runner(Path(tmp))
            for name, value, message in refused:
                with self.subTest(name=name, value=value):
                    calls.unlink(missing_ok=True)
                    result = subprocess.run(["bash", str(script), "run"], env=base | {name: value},
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(message, result.stderr)
                    self.assertFalse(calls.exists(), "the check must come before any download")
            for name, value in accepted:
                with self.subTest(name=name, value=value):
                    calls.unlink(missing_ok=True)
                    result = subprocess.run(["bash", str(script), "run"], env=base | {name: value},
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    lines = calls.read_text().splitlines()
                    self.assertTrue(lines[0].startswith("run download 1 "))
                    if name == "RECEIPT_RUNS":
                        self.assertEqual([line.split()[2] for line in lines[1:] if line.startswith("run download")],
                                         value.split())

    def test_a_receipt_run_must_be_a_completed_publisher_run_on_main(self):
        # GitHub may name the workflow file with a ref suffix. The bare path and an `@main` suffix are the publisher's
        # workflow on main; any other ref, another workflow, another branch, or an unfinished run is refused before its
        # receipts are downloaded. No suffix is stripped.
        script = ROOT / ".agents/fork-release/run-in-actions.sh"
        path = ".github/workflows/fork-release-publish.yml"
        accepted = [f"{path} main completed", f"{path}@main main completed"]
        refused = [f"{path}@other main completed", f"{path}@refs/heads/other main completed",
                   f"{path}@refs/heads/main main completed", f"{path}@main@other main completed",
                   ".github/workflows/ci.yml main completed", ".github/workflows/ci.yml@main main completed",
                   f"{path} other completed", f"{path}@main other completed", f"{path} main in_progress",
                   f"{path}@main main queued", f"{path} main completed extra", f"x{path} main completed"]
        with tempfile.TemporaryDirectory() as tmp:
            base, calls = self.fake_runner(Path(tmp))
            for origin in accepted + refused:
                with self.subTest(origin=origin):
                    calls.unlink(missing_ok=True)
                    result = subprocess.run(["bash", str(script), "run"],
                                            env=base | {"RECEIPT_RUNS": "7", "ORIGIN": origin},
                                            capture_output=True, text=True)
                    downloads = [line for line in calls.read_text().splitlines() if line.startswith("run download 7 ")]
                    if origin in accepted:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(len(downloads), 1)
                    else:
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn("run 7 is not a completed fork-release-publish run on main", result.stderr)
                        self.assertEqual(downloads, [])

    def test_remaining_publisher_wrapper_inputs_are_refused_before_any_download(self):
        script = ROOT / ".agents/fork-release/run-in-actions.sh"
        with tempfile.TemporaryDirectory() as tmp:
            base, calls = self.fake_runner(Path(tmp))
            refused = [
                ("missing mode", "", {}, "usage: run-in-actions.sh check|run"),
                ("bad mode", "stage", {}, "usage: run-in-actions.sh check|run"),
                ("empty STEP", "run", {"STEP": ""}, "step must be stage, publish, or promote"),
                ("invalid STEP", "run", {"STEP": "check"}, "step must be stage, publish, or promote"),
                ("uppercase STEP", "run", {"STEP": "STAGE"}, "step must be stage, publish, or promote"),
                ("empty UNIT_RUN_ID", "run", {"UNIT_RUN_ID": ""}, "unit_run_id must be a workflow run ID"),
                ("non-numeric UNIT_RUN_ID", "run", {"UNIT_RUN_ID": "abc"}, "unit_run_id must be a workflow run ID"),
                ("long UNIT_RUN_ID", "run", {"UNIT_RUN_ID": "1" * 21}, "unit_run_id must be a workflow run ID"),
                ("empty UNIT_ARTIFACT", "run", {"UNIT_ARTIFACT": ""}, "unit_artifact must be an artifact name"),
                ("leading dash UNIT_ARTIFACT", "run", {"UNIT_ARTIFACT": "-unit"},
                 "unit_artifact must be an artifact name"),
                ("slash UNIT_ARTIFACT", "run", {"UNIT_ARTIFACT": "a/b"}, "unit_artifact must be an artifact name"),
                ("long UNIT_ARTIFACT", "run", {"UNIT_ARTIFACT": "a" * 101}, "unit_artifact must be an artifact name"),
                ("empty MANIFEST_SHA256", "run", {"MANIFEST_SHA256": ""}, "manifest_sha256 must be a SHA-256 digest"),
                ("short MANIFEST_SHA256", "run", {"MANIFEST_SHA256": "a" * 63},
                 "manifest_sha256 must be a SHA-256 digest"),
                ("uppercase MANIFEST_SHA256", "run", {"MANIFEST_SHA256": "A" * 64},
                 "manifest_sha256 must be a SHA-256 digest"),
                ("empty RECEIPT_SHA256", "run", {"RECEIPT_SHA256": ""},
                 "receipt_sha256 must name one to eight digests"),
                ("blank RECEIPT_SHA256", "run", {"RECEIPT_SHA256": "   "},
                 "receipt_sha256 must name one to eight digests"),
                ("nine RECEIPT_SHA256", "run", {"RECEIPT_SHA256": " ".join(f"{i:064x}" for i in range(1, 10))},
                 "receipt_sha256 must name one to eight digests"),
                ("short entry in RECEIPT_SHA256", "run", {"RECEIPT_SHA256": "b" * 63},
                 "each receipt_sha256 entry must be a SHA-256 digest"),
                ("five RECEIPT_RUNS", "run", {"RECEIPT_RUNS": "1 2 3 4 5"}, "receipt_runs names at most four runs"),
                ("long entry in RECEIPT_RUNS", "run", {"RECEIPT_RUNS": "1" * 21},
                 "each receipt_runs entry must be a workflow run ID"),
            ]
            for label, mode, override, message in refused:
                with self.subTest(label):
                    calls.unlink(missing_ok=True)
                    argv = ["bash", str(script)] + ([mode] if mode else [])
                    result = subprocess.run(argv, env=base | override, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(message, result.stderr)
                    self.assertFalse(calls.exists(), "the check must come before any download")
            accepted = [
                ("eight receipts", {"RECEIPT_SHA256": " ".join(f"{i:064x}" for i in range(1, 9))}),
                ("four receipt runs", {"RECEIPT_RUNS": "1 2 3 4"}),
            ]
            for label, override in accepted:
                with self.subTest(label):
                    calls.unlink(missing_ok=True)
                    result = subprocess.run(["bash", str(script), "check"], env=base | override,
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(calls.exists())

    def test_the_publisher_wrapper_runs_real_publisher_check_against_a_fixture_artifact(self):
        # Exercises run-in-actions.sh with a fake gh and the REAL python3 + publish.py check.
        fixture = Fixture.get()
        script = fixture.repo / ".agents/fork-release/run-in-actions.sh"
        with tempfile.TemporaryDirectory(prefix="cul-real-wrapper-check-") as scratch:
            tmp = Path(scratch)
            artifact = tmp / "artifact"
            artifact.mkdir()
            pack_unit_tar(fixture.unit, artifact / "release-unit.tar")
            base_receipt = {
                "schema": "computer-use-linux/release-receipt/v1",
                "kind": "construction",
                "status": "pass",
                "manifest_sha256": fixture.digest,
                "procedure_revision": "fixture",
                "invocation": {"operation": "construct"},
                "observed_at": "2026-12-17T00:00:00Z",
                "evidence": [],
                "prerequisite_receipts": [],
                "identities": {"full_version": REAL},
                "observations": {"reproduction": {"runs": 2, "byte_equal": True}},
                "limitations": ["fixture"],
                "next_action": "stage",
            }
            valid_bytes = json.dumps(base_receipt).encode()
            (artifact / "construction-receipt.json").write_bytes(valid_bytes)
            empty_bytes = json.dumps({**base_receipt, "observations": {}}).encode()
            (artifact / "empty-construction-receipt.json").write_bytes(empty_bytes)

            (tmp / "bin").mkdir()
            gh = tmp / "bin" / "gh"
            gh.write_text(
                "#!/bin/sh\n"
                'if [ "$1 $2" = "run download" ]; then\n'
                '  while [ "$#" -gt 0 ]; do [ "$1" = --dir ] && dir=$2; shift; done\n'
                '  mkdir -p "$dir"\n'
                f'  cp "{artifact}/release-unit.tar" "{artifact}/construction-receipt.json" '
                f'"{artifact}/empty-construction-receipt.json" "$dir/"\n'
                "  exit 0\n"
                "fi\n"
                "exit 1\n"
            )
            gh.chmod(0o755)
            env = case_environment(os.environ) | {
                "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(tmp),
                "GITHUB_REPOSITORY": OWNER_REPO,
                "STEP": "stage",
                "UNIT_RUN_ID": "42",
                "UNIT_ARTIFACT": "fork-release-unit",
                "MANIFEST_SHA256": fixture.digest,
                "RECEIPT_SHA256": sha256(valid_bytes),
                "RECEIPT_RUNS": "",
            }
            result = subprocess.run(["bash", str(script), "check"], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "valid")
            self.assertEqual(report["operation"], "stage")
            self.assertEqual(report["manifest_sha256"], fixture.digest)
            self.assertEqual(report["receipts"][0]["sha256"], sha256(valid_bytes))

            bad = subprocess.run(["bash", str(script), "check"],
                                 env=env | {"RECEIPT_SHA256": sha256(empty_bytes)},
                                 capture_output=True, text=True)
            self.assertEqual(bad.returncode, 2, bad.stderr)
            self.assertIn("the construction receipt has no observations", bad.stderr)

    def test_upstream_crate_and_npm_publishers_stay_guarded(self):
        blocks = jobs((WORKFLOWS / "ci.yml").read_text())
        upstream = "github.repository == 'agent-sh/computer-use-linux'"
        for job in ("release-binary", "publish-release"):
            self.assertIn(upstream, blocks[job])
        for job in ("publish-crate", "publish-npm"):
            self.assertRegex(blocks[job], r"\n    needs: \[publish-release\]\n")
        self.assertIn("python3 scripts/fork_release_publish_test.py",
                      (WORKFLOWS / "fork-release.yml").read_text())
        self.assertEqual(sorted(path.name for path in WORKFLOWS.glob("fork-release*.yml")),
                         ["fork-release-construct.yml", "fork-release-publish.yml", "fork-release.yml"])


def pack_unit_tar(unit_dir, archive_path):
    """Pack a construction directory's plain top-level files into an uncompressed tar."""
    with tarfile.open(archive_path, "w:") as tar:
        for path in sorted(Path(unit_dir).iterdir(), key=lambda entry: entry.name):
            info = tarfile.TarInfo(path.name)
            data = path.read_bytes()
            info.size = len(data)
            info.mode = 0o755 if os.access(path, os.X_OK) else 0o644
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))


def commit_records_branch(repo, ref, files):
    """Create a parentless commit holding `files` ({path: bytes}) and update `ref` to it."""
    env = builder_tests.git_env()
    with tempfile.TemporaryDirectory(prefix="cul-records-index-") as scratch:
        index_env = {**env, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        builder_tests.sh("git", "-C", repo, "read-tree", "--empty", env=index_env)
        for path, data in sorted(files.items()):
            mode, body = data if isinstance(data, tuple) else ("100644", data)
            blob = builder_tests.sh("git", "-C", repo, "hash-object", "-w", "--stdin",
                                    env=index_env, input=body).stdout.decode().strip()
            builder_tests.sh("git", "-C", repo, "update-index", "--add", "--cacheinfo",
                             f"{mode},{blob},{path}", env=index_env)
        tree = builder_tests.sh("git", "-C", repo, "write-tree", env=index_env).stdout.decode().strip()
        commit = builder_tests.sh("git", "-C", repo, "commit-tree", tree, env=env,
                                  input=b"fixture: release records\n").stdout.decode().strip()
        builder_tests.sh("git", "-C", repo, "update-ref", ref, commit, env=env)
        return commit


# Ordinary upstream release notes: line breaks, an upstream URL, non-ASCII text, and more than 1,000 characters.
UPSTREAM_NOTES = (
    "## Fixture upstream notes\r\n\r\n"
    "- Fixed input \u2013 see https://github.com/agent-sh/computer-use-linux/pull/1?x=1#top\n"
    + "- Another fixture change line\n" * 50
)


def resolver_observation(destination, notes):
    """Write the latest-observation record that `upstream-release-input.py` resolves and retains; only its GitHub and
    Git reads are stubbed."""
    resolver = load_module(ROOT / ".agents/upstream-release-input.py", "construct_test_resolver")
    tag_object, commit = "a" * 40, "b" * 40
    release = {"id": 72, "tag_name": "v0.7.72", "draft": False, "prerelease": False,
               "published_at": "2026-12-17T00:00:00Z", "body": notes}
    api = {"releases/latest": release,
           "git/ref/tags/v0.7.72": {"ref": "refs/tags/v0.7.72", "object": {"sha": tag_object, "type": "tag"}}}
    git = {"FETCH_HEAD^{object}": tag_object.encode(), tag_object: b"tag", f"{tag_object}^{{commit}}": commit.encode(),
           f"{commit}:Cargo.toml": b'[package]\nversion = "0.7.72"\n'}
    resolver.api = lambda repo, endpoint: api[endpoint]
    resolver.git = lambda *args: git[args[-1]]
    selected = base64.b64encode(json.dumps(release).encode())
    resolver.retain(resolver.resolve("agent-sh/computer-use-linux", "v0.7.72", commit, selected), Path(destination))


class ConstructReceiptTest(unittest.TestCase):
    """Construction helper and receipt producer: preflight, build, verify, public safety, and statuses."""

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="cul-fork-construct-test-")
        directory = Path(cls.temporary.name)
        repo = directory / "repo"
        env = builder_tests.git_env()
        builder_tests.sh("git", "clone", "--quiet", "--template=", "--no-hardlinks", str(ROOT), str(repo), env=env)
        target = repo / ".agents/fork-release"
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(ROOT / ".agents/fork-release", target, ignore=shutil.ignore_patterns("__pycache__"))
        builder_tests.apply_version(repo, REAL)
        cls.candidate = builder_tests.commit_all(repo, f"fixture: {REAL} candidate on main")
        cls.repo = repo
        cls.builder = builder_tests.load_builder(repo / ".agents/fork-release")
        builder_tests.stub_builder(cls.builder, reported=lambda command: REAL)
        cls.publisher = load_module(repo / ".agents/fork-release/publish.py", f"construct_test_pub_{id(cls)}")

        cls.baseline_path = builder_tests.baseline_record(directory, repo, cls.candidate)
        cls.allocation_path = builder_tests.allocation_receipt(directory / "allocation.json", cls.candidate,
                                                               cls.baseline_path)
        catalog_route = {"rule": "fixture", "identity": f"computer-use-linux@{REAL}", "result": "free"}
        cls.catalog_allocation_path = builder_tests.allocation_receipt(
            directory / "catalog-allocation.json", cls.candidate, cls.baseline_path, routes={"catalog": catalog_route})
        cls.pub_state_path = builder_tests.publication_state_record(directory / "publication-state.json")
        cls.latest_path = directory / "latest-observation.json"
        resolver_observation(cls.latest_path, UPSTREAM_NOTES)

        cls.records_ref = "refs/heads/release-records"
        cls.records_files = {
            "baseline.json": cls.baseline_path.read_bytes(),
            "allocation.json": cls.allocation_path.read_bytes(),
            "catalog-allocation.json": cls.catalog_allocation_path.read_bytes(),
            "publication-state.json": cls.pub_state_path.read_bytes(),
            "latest-observation.json": cls.latest_path.read_bytes(),
        }
        cls.records_commit = commit_records_branch(repo, cls.records_ref, cls.records_files)
        cls.digests = {name: sha256(body) for name, body in cls.records_files.items()}

        cls.two_route_unit = directory / "two-route-unit"
        status = builder_tests.construct(
            cls.builder, repo, cls.candidate, REAL, cls.baseline_path, cls.two_route_unit,
            "--allocation-receipt", str(cls.allocation_path), "--publication-state", str(cls.pub_state_path),
            "--latest-observation", str(cls.latest_path))
        assert status == 0, "two-route fixture construction failed"
        cls.two_route_manifest_bytes = (cls.two_route_unit / "release-manifest.json").read_bytes()
        cls.two_route_manifest_sha256 = sha256(cls.two_route_manifest_bytes)
        cls.two_route_manifest = json.loads(cls.two_route_manifest_bytes)

        cls.catalog_unit = directory / "catalog-unit"
        status = builder_tests.construct(
            cls.builder, repo, cls.candidate, REAL, cls.baseline_path, cls.catalog_unit,
            "--allocation-receipt", str(cls.catalog_allocation_path), "--publication-state", str(cls.pub_state_path))
        assert status == 0, "catalog-only fixture construction failed"
        cls.catalog_manifest_bytes = (cls.catalog_unit / "release-manifest.json").read_bytes()
        cls.catalog_manifest_sha256 = sha256(cls.catalog_manifest_bytes)
        cls.catalog_manifest = json.loads(cls.catalog_manifest_bytes)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="cul-fork-construct-case-")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        self.construct_path = self.repo / ".agents/fork-release/construct.py"
        self.construct_module = load_module(self.construct_path, f"construct_{id(self)}")

    def run_construct(self, *args, env=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        base = case_environment(os.environ)
        patch = unittest.mock.patch.dict(os.environ, base | (env or {}), clear=True)
        with patch, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = self.construct_module.main([str(arg) for arg in args])
        return status, stdout.getvalue(), stderr.getvalue()

    def base_args(self, *, allocation="allocation.json", pub_state="publication-state.json",
                  latest="latest-observation.json", records_commit=None, candidate=None,
                  full_version=REAL, review_ref="pull/105"):
        args = [
            "--source-repo", str(self.repo),
            "--candidate", candidate or self.candidate,
            "--full-version", full_version,
            "--records-ref", self.records_ref,
            "--records-commit", records_commit or self.records_commit,
            "--allocation-receipt-sha256", self.digests[allocation],
            "--baseline-sha256", self.digests["baseline.json"],
            "--publication-state-sha256", self.digests[pub_state],
            "--source-review-ref", review_ref,
        ]
        if latest is not None:
            args += ["--latest-observation-sha256", self.digests[latest]]
        return args

    def build_dir_for(self, unit_dir, name="build"):
        directory = self.tmp / name
        directory.mkdir(parents=True, exist_ok=True)
        pack_unit_tar(unit_dir, directory / "first-unit.tar")
        pack_unit_tar(unit_dir, directory / "second-unit.tar")
        return directory

    def test_passing_construction_receipt_fields_public_safety_and_publisher_check(self):
        actions_env = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_WORKFLOW_REF": f"{OWNER_REPO}/.github/workflows/fork-release-construct.yml@refs/heads/main",
            "GITHUB_RUN_ID": "987654321",
            "GITHUB_RUN_ATTEMPT": "2",
            "GITHUB_SHA": self.candidate,
            "GITHUB_REF": "refs/heads/main",
        }
        cases = [
            ("two-route", self.two_route_unit, self.two_route_manifest, self.two_route_manifest_sha256,
             "allocation.json", "latest-observation.json", 6, ["account_zip", "catalog"]),
            ("catalog-only", self.catalog_unit, self.catalog_manifest, self.catalog_manifest_sha256,
             "catalog-allocation.json", None, 5, ["catalog"]),
        ]
        for label, unit_dir, manifest, digest, alloc_name, latest_name, output_count, routes in cases:
            with self.subTest(label):
                build_dir = self.build_dir_for(unit_dir, f"build-{label}")
                unit_out = self.tmp / f"out-{label}" / "release-unit.tar"
                receipt_out = self.tmp / f"out-{label}" / "construction-receipt.json"
                artifact_dir = self.tmp / f"artifact-{label}"
                status, stdout, stderr = self.run_construct(
                    "verify", *self.base_args(allocation=alloc_name, latest=latest_name),
                    "--build-dir", build_dir, "--unit-out", unit_out, "--receipt-out", receipt_out,
                    "--artifact-dir", artifact_dir, env=actions_env)
                self.assertEqual(status, 0, stderr + stdout)
                self.assertTrue(unit_out.is_file())
                self.assertTrue(receipt_out.is_file())
                self.assertEqual(sorted(p.name for p in artifact_dir.iterdir()),
                                 ["construction-receipt.json", "release-unit.tar"])

                raw_receipt = receipt_out.read_bytes()
                self.assertLessEqual(len(raw_receipt), self.publisher.MAX_RECEIPT_BYTES)
                self.assertEqual((artifact_dir / "construction-receipt.json").read_bytes(), raw_receipt)
                self.assertEqual((artifact_dir / "release-unit.tar").read_bytes(), unit_out.read_bytes())

                receipt = json.loads(raw_receipt)
                self.assertEqual(set(receipt), set(self.publisher.RECEIPT_KEYS))
                self.assertEqual(list(self.publisher.public_findings(receipt)), [])
                self.assertEqual(receipt["schema"], self.publisher.RECEIPT_SCHEMA)
                self.assertEqual(receipt["kind"], "construction")
                self.assertEqual(receipt["status"], "pass")
                self.assertEqual(receipt["manifest_sha256"], digest)
                self.assertEqual(receipt["procedure_revision"], self.candidate)
                self.assertRegex(receipt["observed_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

                workflow_inv = receipt["invocation"]["workflow"]
                self.assertEqual(workflow_inv["github_workflow_ref"], actions_env["GITHUB_WORKFLOW_REF"])
                self.assertEqual(workflow_inv["github_run_id"], "987654321")
                self.assertEqual(workflow_inv["github_run_attempt"], "2")
                self.assertEqual(workflow_inv["github_sha"], self.candidate)
                self.assertEqual(workflow_inv["github_ref"], "refs/heads/main")
                self.assertEqual(receipt["invocation"]["dispatch"]["candidate_commit"], self.candidate)
                self.assertEqual(receipt["invocation"]["dispatch"]["records_commit"], self.records_commit)
                self.assertEqual(receipt["invocation"]["dispatch"]["source_review_ref"], "pull/105")

                role_list = [entry["role"] for entry in receipt["evidence"]]
                expected_roles = {"allocation_receipt", "incorporated_baseline", "publication_state",
                                  "build_manifest", "catalog_bundle"}
                if latest_name is not None:
                    expected_roles.add("latest_observation")
                self.assertEqual(set(role_list), expected_roles)
                self.assertEqual(len(role_list), len(expected_roles))
                pub_entries = [entry for entry in receipt["evidence"] if entry["role"] == "publication_state"]
                self.assertEqual(pub_entries, [{
                    "role": "publication_state",
                    "source_commit": self.records_commit,
                    "sha256": self.digests["publication-state.json"],
                }])
                manifest_entries = [entry for entry in receipt["evidence"] if entry["role"] == "build_manifest"]
                self.assertEqual(manifest_entries, [{
                    "role": "build_manifest",
                    "name": "release-manifest.json",
                    "sha256": digest,
                }])

                self.assertEqual(len(receipt["prerequisite_receipts"]), 1)
                self.assertEqual(receipt["prerequisite_receipts"][0]["kind"], "allocation")
                self.assertEqual(receipt["prerequisite_receipts"][0]["sha256"], self.digests[alloc_name])

                identities = receipt["identities"]
                self.assertEqual(identities["repository"], OWNER_REPO)
                self.assertEqual(identities["full_version"], REAL)
                self.assertEqual(identities["candidate_commit"], self.candidate)
                self.assertEqual(identities["runtime_sha256"], manifest["runtime"]["sha256"])
                self.assertEqual(identities["catalog_commit"], manifest["catalog"]["commit"])
                self.assertEqual(identities["tag_ref"], f"refs/tags/{TAG}")
                self.assertEqual(identities["routes"], routes)
                self.assertEqual(identities["assets"], manifest["assets"])

                obs = receipt["observations"]
                self.assertEqual(obs["source_and_build"]["builder_revision"], self.candidate)
                self.assertEqual(obs["source_and_build"]["toolchain"]["channel"], manifest["build"]["toolchain"]["channel"])
                self.assertEqual(set(obs["source_and_build"]["host_tools"]), {"cc", "ld"})
                self.assertNotIn("elf_interpreter", obs["source_and_build"]["runtime_inputs"])
                self.assertEqual(obs["source_and_build"]["runtime_inputs"]["needed_libraries"],
                                 manifest["build"]["runtime_inputs"]["needed_libraries"])
                self.assertEqual(obs["reproduction"]["runs"], 2)
                self.assertTrue(obs["reproduction"]["equal_file_sets"])
                self.assertTrue(obs["reproduction"]["byte_equal"])
                self.assertEqual(obs["reproduction"]["file_count"], output_count)
                self.assertEqual(len(obs["reproduction"]["outputs"]), output_count)
                self.assertEqual(obs["runtime"]["reported_version"], REAL)
                self.assertEqual(obs["runtime"]["sha256"], manifest["runtime"]["sha256"])
                self.assertEqual(sorted(obs["packages"]), routes)
                for route in routes:
                    self.assertEqual(obs["packages"][route]["sha256"], manifest["packages"][route]["sha256"])
                    self.assertEqual(obs["packages"][route]["modes"], ["0644", "0755"])
                self.assertEqual(obs["pins"]["runtime_sha256"], manifest["runtime"]["sha256"])
                self.assertEqual(obs["validation"]["builder_validate"], "pass")
                self.assertEqual(obs["validation"]["publisher_offline_check"], "pass")
                self.assertEqual(obs["review"]["source_review_ref"], "pull/105")
                self.assertEqual(obs["review"]["post_build_manifest_review"], "pending_before_stage")

                limitations_text = " ".join(receipt["limitations"]).lower()
                self.assertIn("option a", limitations_text)
                self.assertIn("the repository owner decided", limitations_text)
                self.assertIn("no write github_token scope", limitations_text)
                self.assertNotIn("no write permission", limitations_text)
                self.assertIn("caches scoped to main", limitations_text)
                self.assertIn("upload artifacts into its own run", limitations_text)
                self.assertIn("contained", limitations_text)
                self.assertIn("manifest review", limitations_text)
                # The receipt attributes the build job's claims instead of presenting them as verified.
                self.assertIn("does not confirm facts that the build job records", limitations_text)
                self.assertIn("that two builds ran", limitations_text)
                self.assertIn("only whether the two archives it receives hold equal files", limitations_text)
                self.assertIn("does not compare the packaged files with candidate_commit", limitations_text)
                self.assertIn("fork-release-publish.yml", receipt["next_action"])
                self.assertIn("step=stage", receipt["next_action"])

                # Output tar is uncompressed with plain top-level files and 0755/0644 modes.
                with tarfile.open(unit_out, "r:") as tar:
                    members = tar.getmembers()
                    self.assertEqual(len(members), output_count)
                    for member in members:
                        self.assertTrue(member.isfile())
                        self.assertNotIn("/", member.name)
                        expected_mode = 0o755 if member.name == self.builder.RUNTIME_ASSET else 0o644
                        self.assertEqual(member.mode, expected_mode)

                # Real publisher `check --operation stage` accepts the emitted tar and receipt.
                check = subprocess.run(
                    [sys.executable, str(self.repo / ".agents/fork-release/publish.py"),
                     "check", "--operation", "stage", "--unit-archive", str(unit_out),
                     "--manifest-sha256", digest, "--receipt", str(receipt_out)],
                    capture_output=True, text=True, env=case_environment(os.environ))
                self.assertEqual(check.returncode, 0, check.stderr + check.stdout)

    def test_raw_manifest_unsafe_fields_never_leak_into_construction_receipt(self):
        build_dir = self.build_dir_for(self.two_route_unit, "build-unsafe-check")
        receipt_out = self.tmp / "receipt.json"
        status, _, stderr = self.run_construct(
            "verify", *self.base_args(), "--build-dir", build_dir, "--receipt-out", receipt_out,
            env={"GITHUB_ACTIONS": "true", "GITHUB_WORKFLOW_REF": "evil/other.yml", "GITHUB_RUN_ID": "bad-id"})
        self.assertEqual(status, 0, stderr)
        text = receipt_out.read_text()
        for forbidden in ("/lib64/ld-linux-x86-64.so.2", "\x1f", "=/source", "=/cargo",
                          "release-builder@computer-use-linux.invalid", str(self.tmp), "evil/other.yml", "bad-id"):
            self.assertNotIn(forbidden, text)
        receipt = json.loads(text)
        self.assertEqual(receipt["invocation"]["workflow"]["github_workflow_ref"], "unrecognized")
        self.assertEqual(receipt["invocation"]["workflow"]["github_run_id"], "unrecognized")
        self.assertEqual(list(self.publisher.public_findings(receipt)), [])

    def test_construction_refusal_statuses_on_preconditions_and_post_draft(self):
        build_dir = self.build_dir_for(self.two_route_unit, "build-refuse")
        # 1. Post-draft publication-state record (release_id present) -> refused until #69.
        post_draft_bytes = json.dumps({
            "schema": "computer-use-linux/publication-state/v1", "status": "pass",
            "repository": OWNER_REPO, "tag_ref": f"refs/tags/{TAG}",
            "tag_object": None, "tag_object_type": None, "release_id": 42,
        }).encode()
        # 2. Non-public-safe input record (host path inside baseline / latest observation).
        unsafe_latest_bytes = json.dumps({"note": "/home/private/secret.txt"}).encode()
        extra_files = {
            **self.records_files,
            "post-draft-state.json": post_draft_bytes,
            "unsafe-latest.json": unsafe_latest_bytes,
        }
        extra_commit = commit_records_branch(self.repo, "refs/heads/release-records-extra", extra_files)
        extra_digests = {name: sha256(body) for name, body in extra_files.items()}
        # 3. Unmerged commit not on main.
        side_commit = builder_tests.derive_candidate(self.repo, self.candidate, {"README.md": b"side\n"})

        cases = [
            ("post-draft release_id", [
                "--records-ref", "refs/heads/release-records-extra", "--records-commit", extra_commit,
                "--publication-state-sha256", extra_digests["post-draft-state.json"]], None),
            ("non-public-safe latest observation", [
                "--records-ref", "refs/heads/release-records-extra", "--records-commit", extra_commit,
                "--latest-observation-sha256", extra_digests["unsafe-latest.json"]], "/home/private/secret.txt"),
            ("missing record digest", ["--allocation-receipt-sha256", "f" * 64], None),
            ("records_commit outside records_ref", ["--records-commit", self.candidate], None),
            ("candidate not on main", ["--candidate", side_commit], None),
            ("synthetic version", ["--full-version", builder_tests.SYNTHETIC], None),
            ("invalid source_review_ref", ["--source-review-ref", "https://example.com/private/1"],
             "https://example.com/private/1"),
        ]
        for label, overrides, secret_text in cases:
            with self.subTest(label):
                args = list(self.base_args())
                for index in range(0, len(overrides), 2):
                    flag, value = overrides[index], overrides[index + 1]
                    if flag in args:
                        args[args.index(flag) + 1] = value
                    else:
                        args += [flag, value]
                unit_out = self.tmp / f"refuse-unit-{abs(hash(label))}.tar"
                receipt_out = self.tmp / f"refuse-receipt-{abs(hash(label))}.json"
                status, _, stderr = self.run_construct(
                    "verify", *args, "--build-dir", build_dir, "--unit-out", unit_out, "--receipt-out", receipt_out)
                self.assertEqual(status, 2, stderr)
                self.assertFalse(unit_out.exists())
                self.assertTrue(receipt_out.is_file())
                receipt = json.loads(receipt_out.read_text())
                self.assertEqual(set(receipt), set(self.publisher.RECEIPT_KEYS))
                self.assertEqual(receipt["kind"], "construction")
                self.assertEqual(receipt["status"], "refused")
                self.assertTrue(receipt["observations"])
                self.assertEqual(list(self.publisher.public_findings(receipt)), [])
                if secret_text:
                    self.assertNotIn(secret_text, receipt_out.read_text())
                    self.assertNotIn(secret_text, stderr)

    def test_the_resolvers_latest_observation_is_accepted_with_its_exact_release_notes(self):
        record = json.loads(self.records_files["latest-observation.json"])
        self.assertEqual(record["release"]["body"], UPSTREAM_NOTES)
        self.assertEqual({where for where, _ in self.publisher.public_findings(record)}, {"$.release.body"})
        digest = self.digests["latest-observation.json"]

        status, stdout, stderr = self.run_construct("preflight", *self.base_args())
        self.assertEqual(status, 0, stderr + stdout)
        printed = stdout + stderr

        receipt_out = self.tmp / "receipt.json"
        status, stdout, stderr = self.run_construct(
            "verify", *self.base_args(), "--build-dir", self.build_dir_for(self.two_route_unit),
            "--receipt-out", receipt_out)
        self.assertEqual(status, 0, stderr + stdout)
        self.assertEqual(self.two_route_manifest["latest_observation_sha256"], digest)
        receipt = json.loads(receipt_out.read_text())
        self.assertEqual(receipt["observations"]["source_and_build"]["latest_observation_sha256"], digest)
        self.assertEqual([entry["sha256"] for entry in receipt["evidence"] if entry["role"] == "latest_observation"],
                         [digest])
        printed += stdout + stderr + receipt_out.read_text()
        for line in ("Fixture upstream notes", "see https://github.com/agent-sh", "Another fixture change line"):
            self.assertIn(line, UPSTREAM_NOTES)
            self.assertNotIn(line, printed)

    def test_only_the_release_notes_of_a_resolver_record_skip_the_public_safety_check(self):
        secret = "/home/private/secret.txt"
        observation = json.loads(self.records_files["latest-observation.json"])
        baseline = json.loads(self.records_files["baseline.json"])
        allocation = json.loads(self.records_files["allocation.json"])
        release = observation["release"]
        latest, base, alloc = "--latest-observation-sha256", "--baseline-sha256", "--allocation-receipt-sha256"
        cases = [
            ("another release field", latest, {**observation, "release": {**release, "tag": secret}}),
            ("an extra release key", latest, {**observation, "release": {**release, secret: True}}),
            ("a top-level value", latest, {**observation, "note": secret}),
            ("a body outside the release", latest, {**observation, "body": secret}),
            ("a body that is not a string", latest, {**observation, "release": {**release, "body": [secret]}}),
            ("a release that is not an object", latest, {**observation, "release": [{"body": secret}]}),
            ("another schema", latest,
             {"schema": "computer-use-linux/upstream-release-input/v2", "release": {"body": secret}}),
            ("no schema", latest, {"release": {"body": secret}}),
            ("a resolver record as the baseline", base, {**observation, "release": {**release, "body": secret}}),
            ("baseline diagnostics", base, {**baseline, "diagnostics": f"first line\n{secret}"}),
            ("an allocation reason", alloc, {**allocation, "observations": {"reason": f"first line\n{secret}"}}),
        ]
        files = dict(self.records_files)
        for index, (_, _, record) in enumerate(cases):
            files[f"unsafe-{index}.json"] = json.dumps(record).encode()
        ref = "refs/heads/release-records-unsafe"
        commit = commit_records_branch(self.repo, ref, files)
        for index, (label, flag, _) in enumerate(cases):
            with self.subTest(label):
                args = self.base_args(records_commit=commit)
                args[args.index("--records-ref") + 1] = ref
                args[args.index(flag) + 1] = sha256(files[f"unsafe-{index}.json"])
                status, stdout, stderr = self.run_construct("preflight", *args)
                self.assertEqual(status, 2, stderr + stdout)
                self.assertIn("is not public-safe", stderr)

    def test_construction_failure_statuses_on_build_output_defects(self):
        def make_bad_build(name, mutate):
            first = self.tmp / f"{name}-first"
            second = self.tmp / f"{name}-second"
            shutil.copytree(self.two_route_unit, first)
            shutil.copytree(self.two_route_unit, second)
            build_dir = self.tmp / f"{name}-build"
            build_dir.mkdir()
            mutate(first, second, build_dir)
            if not (build_dir / "first-unit.tar").exists():
                pack_unit_tar(first, build_dir / "first-unit.tar")
            if not (build_dir / "second-unit.tar").exists():
                pack_unit_tar(second, build_dir / "second-unit.tar")
            return build_dir

        def mutate_diff_bytes(first, second, build_dir):
            (second / self.builder.RUNTIME_ASSET).write_bytes(b"different-runtime")

        def mutate_bad_mode(first, second, build_dir):
            os.chmod(first / self.builder.RUNTIME_ASSET, 0o644)
            os.chmod(second / self.builder.RUNTIME_ASSET, 0o644)

        def mutate_extra_file_in_build_dir(first, second, build_dir):
            (build_dir / "stray.txt").write_text("stray")

        def mutate_compressed_tar(first, second, build_dir):
            with tarfile.open(build_dir / "first-unit.tar", "w:gz") as tar:
                for p in sorted(first.iterdir()):
                    tar.add(p, arcname=p.name)

        def mutate_manifest_sha256_mismatch(first, second, build_dir):
            for directory in (first, second):
                (directory / "release-manifest.json.sha256").write_text("0" * 64 + "  release-manifest.json\n")

        def mutate_wrong_unit_routes(first, second, build_dir):
            # Valid catalog-only unit, but dispatch named the two-route allocation receipt.
            pack_unit_tar(self.catalog_unit, build_dir / "first-unit.tar")
            pack_unit_tar(self.catalog_unit, build_dir / "second-unit.tar")

        cases = [
            ("non-reproducible bytes", mutate_diff_bytes),
            ("wrong runtime mode", mutate_bad_mode),
            ("unexpected file in build artifact", mutate_extra_file_in_build_dir),
            ("compressed tar refused", mutate_compressed_tar),
            ("manifest sha256 file mismatch", mutate_manifest_sha256_mismatch),
            ("unit binds another allocation receipt", mutate_wrong_unit_routes),
        ]
        for label, mutate in cases:
            with self.subTest(label):
                build_dir = make_bad_build(label.replace(" ", "_"), mutate)
                unit_out = self.tmp / f"fail-unit-{abs(hash(label))}.tar"
                receipt_out = self.tmp / f"fail-receipt-{abs(hash(label))}.json"
                status, _, stderr = self.run_construct(
                    "verify", *self.base_args(), "--build-dir", build_dir,
                    "--unit-out", unit_out, "--receipt-out", receipt_out)
                self.assertEqual(status, 3, stderr)
                self.assertFalse(unit_out.exists())
                self.assertTrue(receipt_out.is_file())
                receipt = json.loads(receipt_out.read_text())
                self.assertEqual(set(receipt), set(self.publisher.RECEIPT_KEYS))
                self.assertEqual(receipt["kind"], "construction")
                self.assertEqual(receipt["status"], "fail")
                self.assertTrue(receipt["observations"])
                self.assertEqual(list(self.publisher.public_findings(receipt)), [])

    def test_verify_normalizes_archive_modes_and_packs_the_canonical_unit(self):
        build_dir = self.build_dir_for(self.two_route_unit)
        canonical = (build_dir / "first-unit.tar").read_bytes()
        with tarfile.open(build_dir / "first-unit.tar", "r:") as source, \
                tarfile.open(build_dir / "second-unit.tar", "w:") as target:
            for member in source.getmembers():
                member.mode = 0o700 if member.name == self.builder.RUNTIME_ASSET else 0o600
                target.addfile(member, source.extractfile(member))
        self.assertNotEqual((build_dir / "second-unit.tar").read_bytes(), canonical)
        unit_out = self.tmp / "release-unit.tar"
        status, stdout, stderr = self.run_construct(
            "verify", *self.base_args(), "--build-dir", build_dir, "--unit-out", unit_out)
        self.assertEqual(status, 0, stderr + stdout)
        self.assertEqual(unit_out.read_bytes(), canonical)

    def test_build_subcommand_constructs_twice_checks_parity_and_packs_tars(self):
        calls = []

        def fake_build_construct(source_repo, candidate, full_version, baseline_path, allocation_path,
                                 pub_state_path, latest_path, output_dir):
            calls.append(Path(output_dir).name)
            extra = ["--allocation-receipt", str(allocation_path), "--publication-state", str(pub_state_path)]
            if latest_path is not None:
                extra += ["--latest-observation", str(latest_path)]
            rc = builder_tests.construct(self.builder, source_repo, candidate, full_version,
                                         baseline_path, output_dir, *extra)
            if rc != 0:
                raise self.construct_module.BuildFailure("stub build failed")

        out_dir = self.tmp / "build-out"
        out_dir.mkdir()  # as the workflow wrapper does: an empty directory is not occupied
        with unittest.mock.patch.object(self.construct_module, "RUN_BUILD_CONSTRUCT", fake_build_construct):
            status, stdout, stderr = self.run_construct("build", *self.base_args(), "--output-dir", out_dir)
        self.assertEqual(status, 0, stderr + stdout)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sorted(p.name for p in out_dir.iterdir()), ["first-unit.tar", "second-unit.tar"])
        self.assertNotIn(str(self.tmp), stdout)
        summary = json.loads(stdout)
        self.assertEqual(summary["status"], "built")
        self.assertEqual(summary["runs"], 2)
        self.assertTrue(summary["byte_equal"])
        self.assertEqual(list(self.publisher.public_findings(summary)), [])

        # A rerun into the earlier output directory is refused before it builds, and keeps the first pair.
        first_pair = {path.name: path.read_bytes() for path in out_dir.iterdir()}
        for actions in ({}, {"GITHUB_ACTIONS": "true"}):
            with self.subTest(actions=actions), unittest.mock.patch.object(
                    self.construct_module, "RUN_BUILD_CONSTRUCT", fake_build_construct):
                status, stdout, stderr = self.run_construct(
                    "build", *self.base_args(), "--output-dir", out_dir, env=actions)
                self.assertEqual(status, 2, stderr + stdout)
                self.assertIn("--output-dir", stderr)
                self.assertEqual(str(out_dir) in stderr, not actions)
                self.assertEqual(len(calls), 2)
                self.assertEqual({path.name: path.read_bytes() for path in out_dir.iterdir()}, first_pair)

        # Non-reproducible second build fails before packing.
        def nondeterministic(source_repo, candidate, full_version, baseline_path, allocation_path,
                             pub_state_path, latest_path, output_dir):
            fake_build_construct(source_repo, candidate, full_version, baseline_path, allocation_path,
                                 pub_state_path, latest_path, output_dir)
            if len(calls) == 4:
                (Path(output_dir) / self.builder.RUNTIME_ASSET).write_bytes(b"drift")

        bad_out = self.tmp / "bad-build-out"
        with unittest.mock.patch.object(self.construct_module, "RUN_BUILD_CONSTRUCT", nondeterministic):
            status, _, stderr = self.run_construct("build", *self.base_args(), "--output-dir", bad_out)
        self.assertEqual(status, 3, stderr)
        self.assertFalse((bad_out / "first-unit.tar").exists())

    def test_verify_refuses_an_occupied_destination_and_keeps_the_earlier_pair(self):
        good = self.build_dir_for(self.two_route_unit, "good-build")
        broken = self.tmp / "broken-build"
        broken.mkdir()
        artifact_dir, unit_out = self.tmp / "artifact", self.tmp / "release-unit.tar"
        artifact_dir.mkdir()  # an empty directory is not occupied
        status, stdout, stderr = self.run_construct(
            "verify", *self.base_args(), "--build-dir", good, "--artifact-dir", artifact_dir, "--unit-out", unit_out)
        self.assertEqual(status, 0, stderr + stdout)

        def snapshot():
            return {path.name: path.read_bytes() for path in [*artifact_dir.iterdir(), unit_out]}

        first = snapshot()
        self.assertEqual(sorted(first), ["construction-receipt.json", "release-unit.tar"])
        a_file, dangling = self.tmp / "a-file", self.tmp / "dangling"
        a_file.write_text("kept")
        dangling.symlink_to(self.tmp / "absent")
        cases = [
            ("the earlier artifact directory", "--artifact-dir", artifact_dir),
            ("a file as the artifact directory", "--artifact-dir", a_file),
            ("a dangling link as the artifact directory", "--artifact-dir", dangling),
            ("the earlier unit file", "--unit-out", unit_out),
            ("a dangling link as the unit file", "--unit-out", dangling),
            ("the earlier unit file with a trailing slash", "--unit-out", f"{unit_out}/"),
        ]
        for (label, option, destination), (build_label, build_dir), actions in itertools.product(
                cases, [("valid build", good), ("broken build", broken)], ({}, {"GITHUB_ACTIONS": "true"})):
            with self.subTest(label, build=build_label, actions=actions):
                receipt_out = self.tmp / "rerun-receipt.json"
                receipt_out.write_text("an earlier receipt")
                status, stdout, stderr = self.run_construct(
                    "verify", *self.base_args(), "--build-dir", build_dir, option, destination,
                    "--receipt-out", receipt_out, env=actions)
                self.assertEqual(status, 2, stderr + stdout)
                self.assertIn(option, stderr)
                self.assertEqual(str(destination) in stderr, not actions)
                self.assertNotIn(str(destination), stdout + receipt_out.read_text())
                receipt = json.loads(receipt_out.read_text())
                self.assertEqual(receipt["status"], "refused")
                self.assertIn(option, receipt["observations"]["result"])
                self.assertEqual(list(self.publisher.public_findings(receipt)), [])
                self.assertEqual(snapshot(), first)
                self.assertEqual(a_file.read_text(), "kept")
                self.assertFalse((self.tmp / "absent").exists())

    def test_preflight_dirty_checkout_publisher_failure_and_unsafe_manifest_field(self):
        # 1. preflight passes on valid inputs and prints public-safe JSON.
        status, stdout, stderr = self.run_construct("preflight", *self.base_args())
        self.assertEqual(status, 0, stderr + stdout)
        summary = json.loads(stdout)
        self.assertEqual(summary["status"], "preflight-passed")
        self.assertEqual(summary["candidate_commit"], self.candidate)
        self.assertEqual(list(self.publisher.public_findings(summary)), [])

        # 2. verify fails closed (status=fail, exit 3, no unit written) if publish.py check fails.
        build_dir = self.build_dir_for(self.two_route_unit, "build-pub-fail")
        unit_out = self.tmp / "pub-fail-unit.tar"
        receipt_out = self.tmp / "pub-fail-receipt.json"
        with unittest.mock.patch.object(
                self.construct_module, "RUN_PUBLISHER_CHECK",
                side_effect=self.construct_module.BuildFailure("publisher check failed", stage="publisher_check")):
            status, _, stderr = self.run_construct(
                "verify", *self.base_args(), "--build-dir", build_dir,
                "--unit-out", unit_out, "--receipt-out", receipt_out)
        self.assertEqual(status, 3, stderr)
        self.assertFalse(unit_out.exists())
        receipt = json.loads(receipt_out.read_text())
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(receipt["observations"]["stage"], "publisher_check")
        self.assertEqual(list(self.publisher.public_findings(receipt)), [])

        # 3. verify fails closed if a manifest value copied into observations fails public_findings.
        unsafe_obs = lambda manifest, outputs, pre: {"host_tool": "/usr/local/private/cc"}
        unsafe_unit = self.tmp / "unsafe-obs-unit.tar"
        unsafe_receipt = self.tmp / "unsafe-obs-receipt.json"
        with unittest.mock.patch.object(self.construct_module, "build_pass_observations", unsafe_obs):
            status, _, stderr = self.run_construct(
                "verify", *self.base_args(), "--build-dir", build_dir,
                "--unit-out", unsafe_unit, "--receipt-out", unsafe_receipt)
        self.assertEqual(status, 3, stderr)
        self.assertFalse(unsafe_unit.exists())
        self.assertNotIn("/usr/local/private/cc", unsafe_receipt.read_text())
        receipt = json.loads(unsafe_receipt.read_text())
        self.assertEqual(receipt["status"], "fail")
        self.assertEqual(receipt["observations"]["stage"], "public_safety")
        self.assertEqual(list(self.publisher.public_findings(receipt)), [])

        # 4. Dirty construct.py refuses both preflight and verify without writing a unit.
        original = self.construct_path.read_bytes()
        self.addCleanup(self.construct_path.write_bytes, original)
        self.construct_path.write_bytes(original + b"\n# dirty\n")
        status, _, stderr = self.run_construct("preflight", *self.base_args())
        self.assertEqual(status, 2, stderr)
        self.assertIn("differs from revision", stderr)
        dirty_unit = self.tmp / "dirty-unit.tar"
        dirty_receipt = self.tmp / "dirty-receipt.json"
        status, _, stderr = self.run_construct(
            "verify", *self.base_args(), "--build-dir", build_dir,
            "--unit-out", dirty_unit, "--receipt-out", dirty_receipt)
        self.assertEqual(status, 2, stderr)
        self.assertFalse(dirty_unit.exists())
        receipt = json.loads(dirty_receipt.read_text())
        self.assertEqual(receipt["status"], "refused")
        self.assertEqual(receipt["procedure_revision"], "unknown")
        self.assertEqual(list(self.publisher.public_findings(receipt)), [])


class ConstructWorkflowTest(unittest.TestCase):
    WORKFLOW = "fork-release-construct.yml"
    INPUTS = {
        "candidate_commit",
        "full_version",
        "records_commit",
        "allocation_receipt_sha256",
        "baseline_sha256",
        "publication_state_sha256",
        "latest_observation_sha256",
        "source_review_ref",
    }

    def text(self):
        return (WORKFLOWS / self.WORKFLOW).read_text()

    def test_the_construction_workflow_enforces_guards_permissions_and_pins(self):
        text = self.text()
        guard = "github.repository == 'nisavid/computer-use-linux' && github.ref == 'refs/heads/main'"
        on = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertEqual(re.findall(r"(?m)^  ([a-z_]+):", on), ["workflow_dispatch"])
        self.assertRegex(text, r"(?m)^permissions: \{\}$")
        self.assertNotIn("secrets.", text)
        self.assertNotIn("pull_request", text)
        self.assertNotRegex(text, r"(?m):\s*write\b", "construct workflow must grant no write GITHUB_TOKEN scope")

        blocks = jobs(text)
        self.assertEqual(set(blocks), {"preflight", "build", "verify"})
        self.assertNotIn("observe-state", blocks)

        expected_perms = {
            "preflight": {"contents": "read"},
            "build": {"contents": "read"},
            "verify": {"contents": "read", "actions": "read"},
        }
        for job, block in blocks.items():
            permissions = job_permissions(block)
            self.assertEqual(permissions, expected_perms[job], job)
            self.assertIn(guard, " ".join(block.split()), f"{job} lacks the repository and main guard")
            self.assertIn("bash .agents/fork-release/construct-in-actions.sh", block, job)
            self.assertNotIn("GITHUB_TOKEN:", block, f"{job} must not pass GITHUB_TOKEN")
            self.assertNotIn("GH_TOKEN:", block, f"{job} must not pass GH_TOKEN")
            self.assertIn("fetch-depth: 0", block, job)

        self.assertIn("construct-in-actions.sh preflight", blocks["preflight"])

        build_block = blocks["build"]
        self.assertRegex(build_block, r"\n    needs: preflight\n")
        self.assertRegex(build_block, r"\n    runs-on: ubuntu-24\.04\n")
        self.assertIn("construct-in-actions.sh build", build_block)
        self.assertNotIn("rust-cache", build_block)
        self.assertNotIn("actions/cache", build_block)
        self.assertNotIn("apt-get", build_block)
        self.assertRegex(build_block, r"(?m)name: fork-release-build-\$\{\{ github\.run_id \}\}-\$\{\{ github\.run_attempt \}\}$")
        self.assertRegex(build_block, r"(?m)path: \$\{\{ runner\.temp \}\}/fork-release-construct/build/\n"
                                      r" +retention-days: 1\n"
                                      r" +if-no-files-found: error$")

        verify_block = blocks["verify"]
        self.assertRegex(verify_block, r"\n    needs: build\n")
        self.assertIn("construct-in-actions.sh verify", verify_block)
        self.assertIn("actions/download-artifact@", verify_block)
        self.assertRegex(verify_block, r"(?m)name: fork-release-unit\n"
                                       r" +path: \$\{\{ runner\.temp \}\}/fork-release-construct/unit/\n"
                                       r" +if-no-files-found: error$")
        self.assertRegex(verify_block, r"(?m)if: failure\(\)\n"
                                       r" +uses: actions/upload-artifact@[0-9a-f]{40}.*\n"
                                       r" +with:\n"
                                       r" +name: fork-release-construction-receipt-\$\{\{ github\.run_id \}\}-\$\{\{ github\.run_attempt \}\}\n"
                                       r" +path: \$\{\{ runner\.temp \}\}/fork-release-construct/receipt/\n"
                                       r" +if-no-files-found: ignore$")

        for line in text.splitlines():
            if "uses:" in line:
                self.assertRegex(line, r"uses: [\w./-]+@[0-9a-f]{40}( |$)")
        self.assertEqual(text.count("actions/checkout@"), 3)
        self.assertEqual(text.count("actions/checkout@"), text.count("persist-credentials: false"))

        # Parse the YAML when PyYAML is available to confirm structural validity.
        try:
            import yaml  # type: ignore[import-not-found]
        except ImportError:
            return
        parsed = yaml.safe_load(text)
        # PyYAML parses unquoted `on:` as boolean True.
        triggers = parsed.get("on", parsed.get(True))
        self.assertEqual(list(triggers), ["workflow_dispatch"])
        self.assertEqual(parsed["permissions"], {})
        self.assertEqual(set(parsed["jobs"]), {"preflight", "build", "verify"})
        self.assertEqual(parsed["jobs"]["build"]["permissions"], {"contents": "read"})
        self.assertEqual(parsed["jobs"]["build"]["runs-on"], "ubuntu-24.04")

    def test_construction_inputs_are_public_safe_and_reach_scripts_only_through_env(self):
        text = self.text()
        inputs = text.split("    inputs:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertEqual(set(re.findall(r"(?m)^      ([a-z0-9_]+):$", inputs)), self.INPUTS)
        self.assertNotRegex(inputs.lower(), r"base64|receipts:|token|account|path")
        for match in re.finditer(r"\$\{\{ *inputs\.([a-z0-9_]+) *\}\}", text):
            self.assertIn(match.group(1), self.INPUTS)
            line = text[text.rfind("\n", 0, match.start()) + 1:text.find("\n", match.end())]
            self.assertRegex(line, r"^ +[A-Z0-9_]+:\s", line)
        script = (ROOT / ".agents/fork-release/construct-in-actions.sh").read_text()
        for name in (
            "CANDIDATE_COMMIT", "FULL_VERSION", "RECORDS_COMMIT",
            "ALLOCATION_RECEIPT_SHA256", "BASELINE_SHA256",
            "PUBLICATION_STATE_SHA256", "LATEST_OBSERVATION_SHA256", "SOURCE_REVIEW_REF",
        ):
            self.assertRegex(script, rf"\${{?{name}\b", f"the script must check {name}")
        self.assertNotIn("set -x", script)
        self.assertNotIn("eval", script)
        work = re.search(r'(?m)^work="\$RUNNER_TEMP/([^"]+)"$', script).group(1)
        self.assertEqual(work, "fork-release-construct")
        self.assertIn('--output-dir "$work/build"', script)
        self.assertIn('--build-dir "$work/in"', script)
        self.assertIn('--artifact-dir "$work/unit"', script)
        self.assertIn('--receipt-out "$work/receipt/construction-receipt.json"', script)

    def fake_construct_runner(self, tmp):
        (tmp / "bin").mkdir()
        git_calls = tmp / "git-calls"
        py_argv = tmp / "python-argv"
        git_stub = tmp / "bin" / "git"
        git_stub.write_text(f'#!/bin/sh\necho "$*" >> "{git_calls}"\nexit 0\n')
        py_stub = tmp / "bin" / "python3"
        py_stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{py_argv}"\nexit 0\n')
        for fake in (git_stub, py_stub):
            fake.chmod(0o755)
        base = {
            "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp),
            "CANDIDATE_COMMIT": "1" * 40,
            "FULL_VERSION": REAL,
            "RECORDS_COMMIT": "2" * 40,
            "ALLOCATION_RECEIPT_SHA256": "a" * 64,
            "BASELINE_SHA256": "b" * 64,
            "PUBLICATION_STATE_SHA256": "c" * 64,
            "LATEST_OBSERVATION_SHA256": "",
            "SOURCE_REVIEW_REF": "pull/105",
        }
        return base, git_calls, py_argv

    def test_construct_wrapper_refuses_malformed_inputs_before_any_git_call(self):
        script = ROOT / ".agents/fork-release/construct-in-actions.sh"
        with tempfile.TemporaryDirectory() as tmp:
            base, git_calls, py_argv = self.fake_construct_runner(Path(tmp))
            refused = [
                ("missing mode", "", {}, "usage: construct-in-actions.sh preflight|build|verify"),
                ("bad mode", "stage", {}, "usage: construct-in-actions.sh preflight|build|verify"),
                ("short candidate", "preflight", {"CANDIDATE_COMMIT": "1" * 39},
                 "candidate_commit must be a 40-character lowercase commit ID"),
                ("uppercase candidate", "preflight", {"CANDIDATE_COMMIT": "A" * 40},
                 "candidate_commit must be a 40-character lowercase commit ID"),
                ("synthetic version", "preflight", {"FULL_VERSION": builder_tests.SYNTHETIC},
                 "full_version must be a non-synthetic release version"),
                ("bad version", "preflight", {"FULL_VERSION": "v0.7.11"},
                 "full_version must be a non-synthetic release version"),
                ("bad records_commit", "preflight", {"RECORDS_COMMIT": "not-a-sha"},
                 "records_commit must be a 40-character lowercase commit ID"),
                ("short allocation digest", "preflight", {"ALLOCATION_RECEIPT_SHA256": "a" * 63},
                 "allocation_receipt_sha256 must be a SHA-256 digest"),
                ("uppercase baseline digest", "preflight", {"BASELINE_SHA256": "B" * 64},
                 "baseline_sha256 must be a SHA-256 digest"),
                ("newline publication state digest", "preflight", {"PUBLICATION_STATE_SHA256": "c" * 64 + "\n"},
                 "publication_state_sha256 must be a SHA-256 digest"),
                ("bad latest digest", "preflight", {"LATEST_OBSERVATION_SHA256": "d" * 63},
                 "latest_observation_sha256 must be empty or a SHA-256 digest"),
                ("empty source_review_ref", "preflight", {"SOURCE_REVIEW_REF": ""},
                 "source_review_ref must be a public-safe review reference"),
                ("host path review ref", "preflight", {"SOURCE_REVIEW_REF": "/etc/passwd"},
                 "source_review_ref must be a public-safe review reference"),
                ("external URL review ref", "preflight", {"SOURCE_REVIEW_REF": "https://example.com/pull/1"},
                 "source_review_ref must be a public-safe review reference"),
                ("repo URL with query review ref", "preflight",
                 {"SOURCE_REVIEW_REF": f"https://github.com/{OWNER_REPO}/pull/1?x=1"},
                 "source_review_ref must be a public-safe review reference"),
                ("email review ref", "preflight", {"SOURCE_REVIEW_REF": "user@example.com"},
                 "source_review_ref must be a public-safe review reference"),
                ("tab review ref", "preflight", {"SOURCE_REVIEW_REF": "pull/1\t2"},
                 "source_review_ref must be a public-safe review reference"),
                ("missing RUNNER_TEMP", "preflight", {"RUNNER_TEMP": ""}, "RUNNER_TEMP must be set"),
            ]
            for label, mode, override, message in refused:
                with self.subTest(label):
                    git_calls.unlink(missing_ok=True)
                    py_argv.unlink(missing_ok=True)
                    argv = ["bash", str(script)] + ([mode] if mode else [])
                    result = subprocess.run(argv, env=base | override, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn(message, result.stderr)
                    self.assertFalse(git_calls.exists(), "refusal must occur before git fetch")
                    self.assertFalse(py_argv.exists(), "refusal must occur before python3")

            names = subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout.split()
            utf8 = next((name for name in names if name.lower().replace("-", "") == "en_us.utf8"), None)
            if utf8 is not None:
                git_calls.unlink(missing_ok=True)
                result = subprocess.run(
                    ["bash", str(script), "preflight"],
                    env=base | {"LC_ALL": utf8, "SOURCE_REVIEW_REF": "pull/\uff11\uff10\uff15"},
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse(git_calls.exists())

    def test_construct_wrapper_forwards_inputs_and_fetches_release_records(self):
        script = ROOT / ".agents/fork-release/construct-in-actions.sh"
        with tempfile.TemporaryDirectory() as tmp:
            base, git_calls, py_argv = self.fake_construct_runner(Path(tmp))
            work = Path(tmp) / "fork-release-construct"
            producer = str(script.parent / "construct.py")
            common = [
                "--candidate", "1" * 40,
                "--full-version", REAL,
                "--records-ref", "refs/remotes/origin/release-records",
                "--records-commit", "2" * 40,
                "--allocation-receipt-sha256", "a" * 64,
                "--baseline-sha256", "b" * 64,
                "--publication-state-sha256", "c" * 64,
                "--source-review-ref", "pull/105",
            ]
            cases = [
                ("preflight", {}, [producer, "preflight", *common]),
                ("build", {"LATEST_OBSERVATION_SHA256": "d" * 64},
                 [producer, "build", *common, "--latest-observation-sha256", "d" * 64,
                  "--output-dir", f"{work}/build"]),
                ("verify", {"SOURCE_REVIEW_REF": f"https://github.com/{OWNER_REPO}/pull/105"},
                 [producer, "verify", *common[:-1], f"https://github.com/{OWNER_REPO}/pull/105",
                  "--build-dir", f"{work}/in", "--artifact-dir", f"{work}/unit",
                  "--receipt-out", f"{work}/receipt/construction-receipt.json"]),
            ]
            for mode, override, expected in cases:
                with self.subTest(mode=mode):
                    git_calls.unlink(missing_ok=True)
                    py_argv.unlink(missing_ok=True)
                    result = subprocess.run(["bash", str(script), mode], env=base | override,
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        git_calls.read_text().splitlines(),
                        ["fetch --no-tags --quiet origin refs/heads/release-records:refs/remotes/origin/release-records"],
                    )
                    self.assertEqual(py_argv.read_text().splitlines(), expected)

    def test_construct_wrapper_runs_real_preflight_and_verify_against_local_origin(self):
        with tempfile.TemporaryDirectory(prefix="cul-construct-wrapper-e2e-") as scratch:
            tmp = Path(scratch)
            env_git = builder_tests.git_env()
            seed = tmp / "seed"
            builder_tests.sh("git", "clone", "--quiet", "--template=", "--no-hardlinks",
                             str(ROOT), str(seed), env=env_git)
            target = seed / ".agents/fork-release"
            shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(ROOT / ".agents/fork-release", target, ignore=shutil.ignore_patterns("__pycache__"))
            builder_tests.apply_version(seed, REAL)
            # `-B` also works from a detached HEAD, which a clone of a pull request checkout has.
            builder_tests.sh("git", "-C", seed, "checkout", "--quiet", "-B", "main", env=env_git)
            candidate = builder_tests.commit_all(seed, f"fixture: {REAL} on main")

            baseline = builder_tests.baseline_record(tmp, seed, candidate)
            allocation = builder_tests.allocation_receipt(tmp / "allocation.json", candidate, baseline)
            pub_state = builder_tests.publication_state_record(tmp / "pub-state.json")
            records_files = {
                "baseline.json": baseline.read_bytes(),
                "allocation.json": allocation.read_bytes(),
                "publication-state.json": pub_state.read_bytes(),
            }
            records_commit = commit_records_branch(seed, "refs/heads/release-records", records_files)
            digests = {name: sha256(body) for name, body in records_files.items()}

            origin = tmp / "origin.git"
            builder_tests.sh("git", "clone", "--quiet", "--bare", "--template=", str(seed), str(origin), env=env_git)
            checkout = tmp / "checkout"
            builder_tests.sh("git", "clone", "--quiet", "--template=", "--branch", "main", "--single-branch",
                             str(origin), str(checkout), env=env_git)

            # Build a stub unit from the checkout and place first-unit.tar + second-unit.tar in $work/in.
            builder = builder_tests.load_builder(checkout / ".agents/fork-release")
            builder_tests.stub_builder(builder, reported=lambda command: REAL)
            unit_dir = tmp / "unit"
            rc = builder_tests.construct(builder, checkout, candidate, REAL, baseline, unit_dir,
                                         "--allocation-receipt", str(allocation),
                                         "--publication-state", str(pub_state))
            self.assertEqual(rc, 0)
            runner_temp = tmp / "runner-temp"
            build_in = runner_temp / "fork-release-construct/in"
            build_in.mkdir(parents=True)
            pack_unit_tar(unit_dir, build_in / "first-unit.tar")
            pack_unit_tar(unit_dir, build_in / "second-unit.tar")

            wrapper = checkout / ".agents/fork-release/construct-in-actions.sh"
            run_env = case_environment(os.environ) | {
                "RUNNER_TEMP": str(runner_temp),
                "CANDIDATE_COMMIT": candidate,
                "FULL_VERSION": REAL,
                "RECORDS_COMMIT": records_commit,
                "ALLOCATION_RECEIPT_SHA256": digests["allocation.json"],
                "BASELINE_SHA256": digests["baseline.json"],
                "PUBLICATION_STATE_SHA256": digests["publication-state.json"],
                "LATEST_OBSERVATION_SHA256": "",
                "SOURCE_REVIEW_REF": "pull/105",
            }
            pre = subprocess.run(["bash", str(wrapper), "preflight"], cwd=checkout, env=run_env,
                                 capture_output=True, text=True)
            self.assertEqual(pre.returncode, 0, pre.stderr + pre.stdout)
            self.assertEqual(json.loads(pre.stdout)["status"], "preflight-passed")

            ver = subprocess.run(["bash", str(wrapper), "verify"], cwd=checkout, env=run_env,
                                 capture_output=True, text=True)
            self.assertEqual(ver.returncode, 0, ver.stderr + ver.stdout)
            summary = json.loads(ver.stdout)
            self.assertEqual(summary["status"], "pass")
            unit_out_dir = runner_temp / "fork-release-construct/unit"
            self.assertEqual(sorted(p.name for p in unit_out_dir.iterdir()),
                             ["construction-receipt.json", "release-unit.tar"])
            # The docs send the operator to these printed digests, not to the downloaded artifact.
            with tarfile.open(unit_out_dir / "release-unit.tar", "r:") as tar:
                manifest_bytes = tar.extractfile("release-manifest.json").read()
            self.assertEqual(summary["manifest_sha256"], sha256(manifest_bytes))
            self.assertEqual(summary["receipt_sha256"],
                             sha256((unit_out_dir / "construction-receipt.json").read_bytes()))
            receipt = json.loads((unit_out_dir / "construction-receipt.json").read_text())
            self.assertEqual(receipt["status"], "pass")

            # Hand the emitted fork-release-unit artifact straight into run-in-actions.sh check.
            pub_bin = tmp / "pub-bin"
            pub_bin.mkdir()
            gh = pub_bin / "gh"
            gh.write_text(
                "#!/bin/sh\n"
                'if [ "$1 $2" = "run download" ]; then\n'
                '  while [ "$#" -gt 0 ]; do [ "$1" = --dir ] && dir=$2; shift; done\n'
                '  mkdir -p "$dir"\n'
                f'  cp "{unit_out_dir}/release-unit.tar" "{unit_out_dir}/construction-receipt.json" "$dir/"\n'
                "  exit 0\n"
                "fi\n"
                "exit 1\n"
            )
            gh.chmod(0o755)
            pub_wrapper = checkout / ".agents/fork-release/run-in-actions.sh"
            pub_env = case_environment(os.environ) | {
                "PATH": f"{pub_bin}:{os.environ['PATH']}",
                "RUNNER_TEMP": str(tmp / "pub-runner-temp"),
                "GITHUB_REPOSITORY": OWNER_REPO,
                "STEP": "stage",
                "UNIT_RUN_ID": "99",
                "UNIT_ARTIFACT": "fork-release-unit",
                "MANIFEST_SHA256": receipt["manifest_sha256"],
                "RECEIPT_SHA256": sha256((unit_out_dir / "construction-receipt.json").read_bytes()),
                "RECEIPT_RUNS": "",
            }
            handoff = subprocess.run(["bash", str(pub_wrapper), "check"], cwd=checkout, env=pub_env,
                                     capture_output=True, text=True)
            self.assertEqual(handoff.returncode, 0, handoff.stderr + handoff.stdout)
            self.assertEqual(json.loads(handoff.stdout)["status"], "valid")


class DocumentationTest(unittest.TestCase):
    def test_documented_invocations_parse(self):
        publisher = load_module(ROOT / ".agents/fork-release/publish.py", "doc_publisher")
        text = (ROOT / "docs/agents/release-unit.md").read_text()
        commands = re.findall(r"python3 \.agents/fork-release/publish\.py ((?:[^\n\\]|\\\n)+)", text)
        self.assertGreaterEqual(len({command.split()[0] for command in commands}), 5, commands)
        for command in commands:
            words = re.sub(r"<[^>]+>", "x", command.replace("\\\n", " ")).split()
            words = [("0" * 64 if previous in ("--manifest-sha256", "--receipt-sha256") else word)
                     for previous, word in zip([""] + words, words)]
            with self.subTest(command), contextlib.redirect_stderr(io.StringIO()):
                args = publisher.build_parser().parse_args(words)
                if args.command in publisher.OPERATIONS:
                    # A write operation shown for a local run runs only against a loopback stub.
                    with unittest.mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "", "GITHUB_WORKFLOW_REF": ""}):
                        publisher.check_context(args)
        dispatch = re.findall(r"gh workflow run fork-release-publish\.yml((?:[^\n\\]|\\\n)+)", text)
        self.assertTrue(dispatch)
        for command in dispatch:
            fields = set(re.findall(r"-f ([a-z0-9_]+)=", command))
            self.assertLessEqual(fields, WorkflowTest.INPUTS, command)

    def test_documented_construction_invocations_parse(self):
        construct = load_module(ROOT / ".agents/fork-release/construct.py", "doc_construct")
        text = (ROOT / "docs/agents/release-unit.md").read_text()
        commands = re.findall(r"python3 \.agents/fork-release/construct\.py ((?:[^\n\\]|\\\n)+)", text)
        self.assertEqual({command.split()[0] for command in commands}, {"preflight", "build", "verify"}, commands)
        for command in commands:
            words = re.sub(r"<[^>]+>", "x", command.replace("\\\n", " ")).split()
            with self.subTest(command), contextlib.redirect_stderr(io.StringIO()):
                construct.build_parser().parse_args(words)
        dispatch = re.findall(r"gh workflow run fork-release-construct\.yml((?:[^\n\\]|\\\n)+)", text)
        self.assertTrue(dispatch)
        for command in dispatch:
            fields = set(re.findall(r"-f ([a-z0-9_]+)=", command))
            self.assertLessEqual(fields, ConstructWorkflowTest.INPUTS, command)
            required = ConstructWorkflowTest.INPUTS - {"latest_observation_sha256"}
            self.assertTrue(required.issubset(fields), command)


if __name__ == "__main__":
    unittest.main(verbosity=2)
