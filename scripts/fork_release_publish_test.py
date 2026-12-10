#!/usr/bin/env python3
"""Regression tests for the fork release publisher and its workflows.

The publisher runs against an in-process stub of the GitHub REST endpoints it
uses and local bare Git remotes. It stages, publishes, and promotes a real
(non-synthetic) unit that the builder constructs from a stub runtime and a
fixture allocation receipt. Nothing here reaches GitHub, allocates a version,
or writes a real release, tag, asset, or ref.
"""

import base64
import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import unittest.mock
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import fork_release_test as builder_tests  # noqa: E402

REAL = builder_tests.REAL
TAG = f"v{REAL}"
OWNER_REPO = "nisavid/computer-use-linux"
TOKEN = "fixture-token"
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
        self.faults = {}  # operation -> "drop-before" | "drop-after" | "starter" | int status | "corrupt"
        self.before = {}  # operation -> callable(stub), run once before the operation applies
        self.calls = []
        self.violations = []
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
        result = effect(fault)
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
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def authorized(self, public):
                header = self.headers.get("Authorization")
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
                match = re.fullmatch(rf"{repo}/releases", path)
                if match and method == "GET":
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
                        return 200, stub.release_json(release_id), "json"
                    request = json.loads(payload)

                    def update(fault):
                        release = stub.releases[release_id]
                        stub.last_update = request
                        if request.get("draft") is False and release["draft"]:
                            release["draft"] = False
                            if release["tag_name"] not in stub.tags:
                                stub.tags[release["tag_name"]] = {"sha": release["target_commitish"],
                                                                  "type": "commit"}
                            if request.get("make_latest", "true") == "true":
                                stub.latest_id = release_id
                        return 200, stub.release_json(release_id), "json"
                    result = stub.apply("publish", update)
                    return result if len(result) == 3 else (*result, "json")
                match = re.fullmatch(rf"{repo}/releases/(\d+)/assets", path)
                if match:
                    assets = stub.releases[int(match.group(1))]["assets"]
                    items = [stub.asset_json(a) for a in assets]
                    return 200, items[(page - 1) * 100:page * 100], "json"
                match = re.fullmatch(rf"/uploads{repo}/releases/(\d+)/assets", path)
                if match and method == "POST":
                    release_id, name = int(match.group(1)), query["name"][0]

                    def upload(fault):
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
                        return 302, f"http://localhost:{stub.port}/blob/{asset_id}", "redirect"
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
        self.publisher_path = self.repo / ".agents/fork-release/publish.py"

    def assets(self):
        return {asset["name"]: (self.unit / asset["name"]).read_bytes() for asset in self.manifest["assets"]}


def tearDownModule():
    if Fixture._instance is not None:
        Fixture._instance.temporary.cleanup()


# --------------------------------------------------------------------------
# Test base


class PublisherCase(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture.get()
        self.publisher = load_module(self.fixture.publisher_path, f"publisher_{id(self)}")
        self.publisher.READBACK_DELAY = 0
        self.stub = Stub()
        self.addCleanup(self.stub.close)
        self.stub.commits.add(self.fixture.candidate)
        scratch = tempfile.TemporaryDirectory(prefix="cul-fork-publish-case-")
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        self.env = unittest.mock.patch.dict(os.environ, {"GITHUB_TOKEN": TOKEN})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.receipts = {}

    def tearDown(self):
        self.assertEqual(self.stub.violations, [])

    def receipt(self, kind, status="pass", digest=None, route=None, **identities):
        record = {"schema": "computer-use-linux/release-receipt/v1", "kind": kind, "status": status,
                  "manifest_sha256": self.fixture.digest if digest is None else digest,
                  "procedure_revision": "fixture", "invocation": {"fixture": True}, "observed_at": "2026-12-10T00:00:00Z",
                  "evidence": [], "prerequisite_receipts": [], "identities": dict(identities),
                  "observations": {"fixture": True}, "limitations": ["fixture"], "next_action": "none"}
        if route:
            record["identities"]["route"] = route
        path = self.tmp / f"{kind}-{route or 'unit'}-{len(self.receipts)}.json"
        self.receipts[path] = record
        path.write_text(json.dumps(record))
        return path

    def run_cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = self.publisher.main([str(arg) for arg in args])
        return status, stdout.getvalue(), stderr.getvalue()

    def common(self, unit=None):
        return ["--api-url", self.stub.base, "--uploads-url", f"{self.stub.base}/uploads",
                "--download-base", self.stub.base, "--unit", unit or self.fixture.unit,
                "--manifest-sha256", self.fixture.digest]

    def operation(self, name, *extra, receipts=(), expect=0, unit=None):
        out = self.tmp / f"{name}-receipt-{len(list(self.tmp.iterdir()))}.json"
        args = [name, *self.common(unit), *extra, "--receipt-out", out]
        for path in receipts:
            args += ["--receipt", path]
        status, stdout, stderr = self.run_cli(*args)
        self.assertEqual(status, expect, stderr + stdout)
        receipt = json.loads(out.read_text())
        self.assertEqual(receipt["schema"], "computer-use-linux/release-receipt/v1")
        self.assertEqual(set(receipt), set(self.publisher.RECEIPT_KEYS))
        return receipt, stderr

    def stage(self, expect=0, **kwargs):
        return self.operation("stage", receipts=[self.receipt("construction")], expect=expect, **kwargs)

    def publish_receipts(self, draft):
        return [draft, self.receipt("native"), self.receipt("route", route="account_zip"),
                self.receipt("route", route="catalog")]

    def staged_release(self):
        (release_id,) = [r for r in self.stub.releases if self.stub.releases[r]["tag_name"] == TAG]
        return release_id

    def asset_names(self, release_id):
        return sorted(self.stub.assets[a]["name"] for a in self.stub.releases[release_id]["assets"])

    def effects(self, receipt):
        return [(e["action"], e.get("outcome")) for e in receipt["observations"]["effects"]]


# --------------------------------------------------------------------------
# stage


class StageTest(PublisherCase):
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
        self.assertRegex(stderr, "unapproved asset 'notes.txt'")
        self.stub.releases[release_id]["assets"].clear()
        name = sorted(self.fixture.assets())[0]
        self.stub.add_asset(release_id, name, b"", state="starter")
        _, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "incomplete upload")

    def test_release_state_refusals(self):
        cases = [
            ("published", dict(draft=False, target=self.fixture.candidate), "already published"),
            ("prerelease", dict(target=self.fixture.candidate, prerelease=True), "is a prerelease"),
            ("other source", dict(target="f" * 40), "not the candidate"),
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
        self.assertEqual(self.effects(receipt)[:2], [("create-draft", "unknown"), ("create-draft-readback", "applied")])
        self.stage()
        self.assertEqual(self.stub.count("create"), 1)

    def test_an_unknown_create_with_nothing_visible_stops_unknown(self):
        self.stub.faults["create"] = "drop-before"
        receipt, _ = self.stage(expect=4)
        self.assertEqual(receipt["status"], "unknown")
        self.assertEqual(self.stub.count("create"), 1)
        self.assertEqual(self.stub.releases, {})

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

    def test_a_failed_upload_that_leaves_a_starter_asset_fails(self):
        name = sorted(self.fixture.assets())[0]
        self.stub.faults[f"upload:{name}"] = "starter"
        receipt, stderr = self.stage(expect=3)
        self.assertRegex(stderr, "incomplete upload")
        self.assertEqual(self.stub.count(f"upload:{name}"), 1)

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
        self.assertEqual(self.stub.calls, [])

    def test_a_receipt_missing_a_field_refuses(self):
        path = self.receipt("construction")
        record = json.loads(path.read_text())
        del record["limitations"]
        path.write_text(json.dumps(record))
        status, _, stderr = self.run_cli("stage", *self.common(), "--receipt", path)
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "must hold exactly")

    def test_an_altered_unit_refuses(self):
        unit = self.tmp / "unit"
        shutil.copytree(self.fixture.unit, unit)
        name = sorted(self.fixture.assets())[0]
        (unit / name).write_bytes(b"altered")
        _, stderr = self.stage(expect=2, unit=unit)
        self.assertRegex(stderr, "builder refuses the unit")
        self.assertEqual(self.stub.calls, [])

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
        receipt, stderr = self.stage(expect=2)
        self.assertRegex(stderr, "differs from revision")
        self.assertEqual(self.stub.calls, [])


# --------------------------------------------------------------------------
# publish


class PublishTest(PublisherCase):
    def setUp(self):
        super().setUp()
        receipt, _ = self.stage()
        self.release_id = receipt["identities"]["release_id"]
        self.draft = self.tmp / "draft.json"
        self.draft.write_text(json.dumps(receipt))

    def publish(self, expect=0, receipts=None):
        return self.operation("publish", receipts=receipts or self.publish_receipts(self.draft), expect=expect)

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
        _, stderr = self.publish(expect=2)
        self.assertRegex(stderr, "differs from the manifest")
        self.assertNotIn("publish", self.stub.calls)

    def test_latest_selection_observed_on_fails(self):
        self.stub.latest_override = self.release_id
        receipt, stderr = self.publish(expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "selects release .* as latest")

    def test_an_unknown_publication_is_read_back_not_repeated(self):
        self.stub.faults["publish"] = "drop-after"
        receipt, _ = self.publish()
        self.assertEqual(self.stub.count("publish"), 1)
        self.assertEqual(self.effects(receipt), [("publish", "unknown")])
        self.stub.releases[self.release_id]["draft"] = True
        self.stub.tags.clear()
        self.stub.faults["publish"] = "drop-before"
        receipt, _ = self.publish(expect=4)
        self.assertEqual(self.stub.count("publish"), 2)  # one per run
        self.assertTrue(self.stub.releases[self.release_id]["draft"])


# --------------------------------------------------------------------------
# promote


class PromoteTest(PublisherCase):
    def setUp(self):
        super().setUp()
        receipt, _ = self.stage()
        self.release_id = receipt["identities"]["release_id"]
        draft = self.tmp / "draft.json"
        draft.write_text(json.dumps(receipt))
        publication, _ = self.operation("publish", receipts=self.publish_receipts(draft))
        self.publication = self.tmp / "publication.json"
        self.publication.write_text(json.dumps(publication))
        self.remote = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--quiet", "--bare", str(self.remote)], check=True)
        self.git_env = builder_tests.git_env()

    def promote_receipts(self, public_status="pass"):
        return [self.publication, self.receipt("public-download", status=public_status),
                self.receipt("route", route="account_zip"), self.receipt("route", route="catalog")]

    def promote(self, preimage="absent", expect=0, receipts=None):
        return self.operation("promote", "--stable-preimage", preimage, "--git-remote", self.remote,
                              receipts=receipts or self.promote_receipts(), expect=expect)

    def stable(self):
        result = subprocess.run(["git", "-C", str(self.remote), "rev-parse", "--verify", "--quiet",
                                 "refs/heads/latest-stable"], stdout=subprocess.PIPE)
        return result.stdout.decode().strip() or None

    def seed_stable(self):
        """Point latest-stable at an unrelated commit and return it."""
        work = self.tmp / "seed"
        subprocess.run(["git", "init", "--quiet", str(work)], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "--quiet", "--allow-empty", "-m", "previous catalog"],
                       check=True, env=self.git_env)
        subprocess.run(["git", "-C", str(work), "push", "--quiet", str(self.remote), "HEAD:refs/heads/latest-stable"],
                       check=True, env=self.git_env)
        return self.stable()

    def test_promotion_creates_an_absent_ref_at_the_catalog_commit(self):
        receipt, _ = self.promote()
        catalog = self.fixture.manifest["catalog"]
        self.assertEqual(self.stable(), catalog["commit"])
        tree = subprocess.run(["git", "-C", str(self.remote), "rev-parse", "refs/heads/latest-stable^{tree}"],
                              stdout=subprocess.PIPE).stdout.decode().strip()
        self.assertEqual(tree, catalog["tree"])
        self.assertEqual(receipt["kind"], "promotion")
        self.assertIsNone(receipt["observations"]["observed_preimage"])
        self.assertEqual(receipt["observations"]["catalog_readback"]["commit"], catalog["commit"])
        self.assertEqual(set(receipt["observations"]["anonymous_downloads"].values()), {200})

    def test_promotion_moves_only_from_the_authorized_preimage(self):
        previous = self.seed_stable()
        receipt, _ = self.promote(preimage=previous)
        self.assertEqual(self.stable(), self.fixture.manifest["catalog"]["commit"])
        self.assertEqual(receipt["observations"]["observed_preimage"], previous)
        receipt, _ = self.promote(preimage=previous, expect=2)  # a second run sees the ref already moved
        self.assertRegex(receipt["observations"]["result"], "not the authorized preimage")

    def test_a_stale_preimage_refuses_without_writing(self):
        previous = self.seed_stable()
        _, stderr = self.promote(preimage="absent", expect=2)
        self.assertRegex(stderr, "stale or a competing writer")
        self.assertEqual(self.stable(), previous)
        _, stderr = self.promote(preimage="c" * 40, expect=2)
        self.assertEqual(self.stable(), previous)

    def test_a_competing_writer_between_observation_and_push_is_not_overwritten(self):
        previous = self.seed_stable()
        competitor = {}
        original = self.publisher.GIT

        def interleave(command, env):
            if "push" in command:
                work = self.tmp / "competitor"
                subprocess.run(["git", "init", "--quiet", str(work)], check=True)
                subprocess.run(["git", "-C", str(work), "commit", "--quiet", "--allow-empty", "-m", "competitor"],
                               check=True, env=self.git_env)
                subprocess.run(["git", "-C", str(work), "push", "--quiet", "--force", str(self.remote),
                                "HEAD:refs/heads/latest-stable"], check=True, env=self.git_env)
                competitor["commit"] = self.stable()
            return original(command, env)
        self.publisher.GIT = interleave
        receipt, stderr = self.promote(preimage=previous, expect=3)
        self.assertEqual(receipt["status"], "fail")
        self.assertRegex(stderr, "competing writer")
        self.assertEqual(self.stable(), competitor["commit"])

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

    def test_an_unpublished_release_refuses(self):
        self.stub.releases[self.release_id]["draft"] = True
        _, stderr = self.promote(expect=2)
        self.assertRegex(stderr, "still a draft")
        self.assertIsNone(self.stable())

    def test_a_malformed_preimage_or_remote_refuses(self):
        _, stderr = self.promote(preimage="main", expect=2)
        self.assertRegex(stderr, "full commit ID or 'absent'")
        status, _, stderr = self.run_cli("promote", *self.common(), "--stable-preimage", "absent",
                                         "--git-remote", "https://github.com/agent-sh/computer-use-linux.git",
                                         *sum((["--receipt", p] for p in self.promote_receipts()), []))
        self.assertEqual(status, 2)
        self.assertRegex(stderr, "must be the repository")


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

    def test_observation_reads_drafts_and_assets_without_writing(self):
        self.stage()
        calls = list(self.stub.calls)
        observed = self.observe()
        self.assertEqual(self.stub.calls, calls)
        (release,) = observed["releases"]
        self.assertTrue(release["draft"])
        self.assertEqual(sorted(a["name"] for a in release["assets"]), sorted(self.fixture.assets()))

    def test_an_ambiguous_state_refuses_a_publication_state_record(self):
        self.stub.add_release(target=self.fixture.candidate)
        self.stub.add_release(target=self.fixture.candidate)
        self.assertRegex(self.observe("--publication-state", expect=2), "ambiguous")


class SplitReceiptsTest(unittest.TestCase):
    def test_receipts_are_written_byte_for_byte(self):
        publisher = load_module(ROOT / ".agents/fork-release/publish.py", "split_publisher")
        with tempfile.TemporaryDirectory() as directory:
            raw = [b'{"a": 1}\n', b"{\n  \"b\": 2\n}"]
            env = {"RECEIPTS": json.dumps([base64.b64encode(item).decode() for item in raw]),
                   "RECEIPT_DIR": str(Path(directory) / "receipts")}
            with unittest.mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(publisher.main(["split-receipts"]), 0)
            written = sorted((Path(directory) / "receipts").iterdir())
            self.assertEqual([path.read_bytes() for path in written], raw)
            for bad in ("{}", "[]", '["not base64!"]', "not json"):
                with unittest.mock.patch.dict(os.environ, {**env, "RECEIPTS": bad,
                                                           "RECEIPT_DIR": str(Path(directory) / bad[:2])}), \
                        contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(publisher.main(["split-receipts"]), 2, bad)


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
    EFFECT_JOBS = {"fork-release-stage.yml": {"stage"}, "fork-release-promote.yml": {"publish", "promote"}}

    def test_publisher_workflows_confine_write_access(self):
        guard = "github.repository == 'nisavid/computer-use-linux' && github.ref == 'refs/heads/main'"
        for name, effect_jobs in self.EFFECT_JOBS.items():
            with self.subTest(name):
                text = (WORKFLOWS / name).read_text()
                on = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
                self.assertEqual(re.findall(r"(?m)^  ([a-z_]+):", on), ["workflow_dispatch"])
                self.assertRegex(text, r"(?m)^permissions: \{\}$")
                self.assertRegex(text, r"(?m)^concurrency:\n  group: fork-release-publication\n"
                                       r"  cancel-in-progress: false$")
                self.assertNotIn("secrets.", text)
                self.assertNotIn("pull_request", text)
                blocks = jobs(text)
                writers = set()
                for job, block in blocks.items():
                    permissions = job_permissions(block)
                    self.assertIsNotNone(permissions, f"{job} must declare its permissions")
                    self.assertLessEqual(set(permissions), {"contents", "actions"}, job)
                    self.assertEqual(permissions.get("actions"), "read", job)
                    if permissions.get("contents") == "write":
                        writers.add(job)
                    else:
                        self.assertEqual(permissions.get("contents"), "read", job)
                    self.assertIn(guard, " ".join(block.split()), f"{job} lacks the repository and main guard")
                    if job in effect_jobs:
                        self.assertRegex(block, r"\n    needs: validate\n", job)
                self.assertEqual(writers, effect_jobs)
                for line in text.splitlines():
                    if "uses:" in line:
                        self.assertRegex(line, r"uses: [\w./-]+@[0-9a-f]{40}( |$)")
                self.assertEqual(text.count("actions/checkout@"), text.count("persist-credentials: false"))
                # Inputs reach scripts only through the environment, never spliced into a run block.
                for match in re.finditer(r"\$\{\{ *inputs\.([a-z_]+) *\}\}", text):
                    line = text[text.rfind("\n", 0, match.start()) + 1:text.find("\n", match.end())]
                    self.assertRegex(line, r"^ +(?:[A-Z_]+|name|run-id):\s", line)
                self.assertNotIn("GITHUB_TOKEN: ${{ github.token }}",
                                 "\n".join(block for job, block in blocks.items() if job not in effect_jobs))

    def test_upstream_crate_and_npm_publishers_stay_guarded(self):
        blocks = jobs((WORKFLOWS / "ci.yml").read_text())
        upstream = "github.repository == 'agent-sh/computer-use-linux'"
        for job in ("release-binary", "publish-release"):
            self.assertIn(upstream, blocks[job])
        for job in ("publish-crate", "publish-npm"):
            self.assertRegex(blocks[job], r"\n    needs: \[publish-release\]\n")
        self.assertIn("python3 scripts/fork_release_publish_test.py",
                      (WORKFLOWS / "fork-release.yml").read_text())


class DocumentationTest(unittest.TestCase):
    def test_documented_invocations_parse(self):
        publisher = load_module(ROOT / ".agents/fork-release/publish.py", "doc_publisher")
        text = (ROOT / "docs/agents/release-unit.md").read_text()
        commands = re.findall(r"python3 \.agents/fork-release/publish\.py ((?:[^\n\\]|\\\n)+)", text)
        self.assertGreaterEqual(len({command.split()[0] for command in commands}), 5, commands)
        for command in commands:
            words = re.sub(r"<[^>]+>", "x", command.replace("\\\n", " ")).split()
            words = [("0" * 64 if previous == "--manifest-sha256" else word)
                     for previous, word in zip([""] + words, words)]
            with self.subTest(command), contextlib.redirect_stderr(io.StringIO()):
                publisher.build_parser().parse_args(words)


if __name__ == "__main__":
    unittest.main(verbosity=2)
