#!/usr/bin/env python3
"""Stage, publish, and promote a computer-use-linux fork release unit.

`stage` creates or reconciles one draft release for a constructed, reviewed
release unit and uploads only its missing assets. `publish` publishes that
existing draft unchanged, with GitHub latest selection off. `promote` moves
`refs/heads/latest-stable` from its authorized preimage to the unit's catalog
commit. `observe` reads the release destination back without writing.

Each operation validates the unit with the builder in this directory and
checks the repository, source, version, tag, assets, release state, and
destination before its first write, reads every write back, and never repeats
a write whose outcome is unknown. docs/agents/release-unit.md (Publisher)
defines the interface; docs/agents/release-preparation.md, the procedure.
"""

import argparse
import base64
import datetime
import hashlib
import http.client
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PUBLISHER_DIR = Path(__file__).resolve().parent
PUBLISHER_FILES = ("build.py", "publish.py")
REPOSITORY = "nisavid/computer-use-linux"
RECEIPT_SCHEMA = "computer-use-linux/release-receipt/v1"
PUBLICATION_STATE_SCHEMA = "computer-use-linux/publication-state/v1"
RECEIPT_KEYS = ("schema", "kind", "status", "manifest_sha256", "procedure_revision", "invocation", "observed_at",
                "evidence", "prerequisite_receipts", "identities", "observations", "limitations", "next_action")
STATUSES = ("pass", "fail", "refused", "unknown")
ROUTES = ("account_zip", "catalog")
STABLE_REF = "refs/heads/latest-stable"
MANIFEST_NAME = "release-manifest.json"
HEX40 = re.compile(r"[0-9a-f]{40}")
HEX64 = re.compile(r"[0-9a-f]{64}")
DEFAULT_API = "https://api.github.com"
DEFAULT_UPLOADS = "https://uploads.github.com"
DEFAULT_DOWNLOADS = "https://github.com"
USER_AGENT = "computer-use-linux-fork-release-publisher"
CONTENT_TYPES = {"runtime": "application/octet-stream", "account_zip": "application/zip", "catalog": "application/zip"}
# Receipts that each operation requires, passing and bound to the reviewed manifest digest.
REQUIRED_RECEIPTS = {
    "stage": (("construction", None),),
    "publish": (("draft", None), ("native", None), ("route", "account_zip"), ("route", "catalog")),
    "promote": (("publication", None), ("public-download", None), ("route", "account_zip"), ("route", "catalog")),
}
EXIT = {"pass": 0, "refused": 2, "fail": 3, "unknown": 4}
READBACK_ATTEMPTS = 5
READBACK_DELAY = 2.0


class Stop(Exception):
    """End the operation with a receipt status; nothing further may be written in this run."""

    def __init__(self, status, message, next_action):
        super().__init__(message)
        self.status = status
        self.next_action = next_action


def refuse(message, next_action="Correct the input or the destination state, then run the operation again."):
    raise Stop("refused", message, next_action)


def require(condition, message, next_action=None):
    if not condition:
        refuse(message, *([next_action] if next_action else []))


class UnknownOutcome(Exception):
    """A write was sent and its result is unknown: read the destination back; never send it again."""


class ApiError(Exception):
    def __init__(self, method, url, status, body):
        super().__init__(f"{method} {url} returned HTTP {status}: {body[:300]!r}")
        self.status = status


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_builder():
    spec = importlib.util.spec_from_file_location("fork_release_build", PUBLISHER_DIR / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def strict_json(data, what):
    def pairs(items):
        seen = {}
        for key, value in items:
            require(key not in seen, f"{what} repeats JSON key {key!r}")
            seen[key] = value
        return seen
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
    except (ValueError, RecursionError) as error:
        refuse(f"{what} is not valid UTF-8 JSON: {error}")


# --------------------------------------------------------------------------
# Identity of the procedure that runs


def run(command, *, env=None, check=True):
    result = subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode != 0:
        refuse(f"command failed ({result.returncode}): {' '.join(map(str, command))}: "
               + result.stderr.decode("utf-8", "replace").strip())
    return result


def publisher_identity():
    """Return the clean revision the publisher and builder are committed at."""
    git = ["git", "-C", str(PUBLISHER_DIR)]
    top = run([*git, "rev-parse", "--show-toplevel"]).stdout.decode().strip()
    revision = run([*git, "rev-parse", "--verify", "HEAD^{commit}"]).stdout.decode().strip()
    for name in PUBLISHER_FILES:
        path = (PUBLISHER_DIR / name).relative_to(top)
        committed = run(["git", "-C", top, "cat-file", "blob", f"{revision}:{path}"]).stdout
        require((PUBLISHER_DIR / name).read_bytes() == committed,
                f"publisher file {path} differs from revision {revision}; run only committed, reviewed source")
    return revision


# --------------------------------------------------------------------------
# The release unit


def extract_unit(archive, destination):
    """Extract a flat tar of regular files; refuse links, directories, and unsafe names."""
    try:
        with tarfile.open(archive, "r:") as tar:
            members = tar.getmembers()
            names = [member.name for member in members]
            require(len(names) == len(set(names)), "unit archive repeats an entry")
            for member in members:
                require(member.isfile() and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", member.name) is not None,
                        f"unit archive entry {member.name!r} is not a plain top-level file")
            for member in members:
                source = tar.extractfile(member)
                target = Path(destination) / member.name
                with open(target, "xb") as handle:
                    shutil.copyfileobj(source, handle)
                os.chmod(target, 0o755 if member.mode & 0o100 else 0o644)
    except (OSError, tarfile.TarError) as error:
        refuse(f"cannot read the unit archive: {error}")


def load_unit(builder, unit_dir, reviewed_sha256, repository):
    """Validate the unit against its reviewed digest and the builder; return (manifest, digest)."""
    require(isinstance(reviewed_sha256, str) and HEX64.fullmatch(reviewed_sha256) is not None,
            "the reviewed manifest digest must be 64 lowercase hex characters")
    require(repository == REPOSITORY, f"this publisher serves only {REPOSITORY}, not {repository!r}")
    path = Path(unit_dir) / MANIFEST_NAME
    try:
        data = path.read_bytes()
    except OSError as error:
        refuse(f"cannot read the release manifest: {error}")
    digest = sha256_bytes(data)
    require(digest == reviewed_sha256,
            f"release manifest digest {digest} differs from the reviewed digest {reviewed_sha256}")
    try:
        manifest = builder.load_json_bytes(data, "release manifest")
        builder.validate_manifest(manifest)
        builder.verify_outputs(manifest, unit_dir)
    except builder.Refusal as error:
        refuse(f"the builder refuses the unit: {error}")
    require(manifest["allocation"]["synthetic"] is False, "a synthetic unit is ineligible for publishing")
    for where, value in (("manifest", manifest["repository"]), ("publication", manifest["publication"]["repository"]),
                         ("runtime asset", manifest["runtime"]["asset"]["repository"]),
                         ("catalog", manifest["catalog"]["repository"])):
        require(value == repository, f"{where} repository {value!r} differs from {repository}")
    return manifest, digest


def expected_assets(manifest):
    return {asset["name"]: asset for asset in manifest["assets"]}


def tag_name(manifest):
    return "v" + manifest["allocation"]["full_version"]


# --------------------------------------------------------------------------
# Prerequisite receipts


def load_receipts(paths, operation, digest):
    """Load receipts, require the operation's set, and return (by requirement, evidence list)."""
    found, evidence = {}, []
    for path in paths:
        try:
            data = Path(path).read_bytes()
        except OSError as error:
            refuse(f"cannot read receipt {path}: {error}")
        receipt = strict_json(data, f"receipt {path}")
        require(isinstance(receipt, dict) and set(receipt) == set(RECEIPT_KEYS),
                f"receipt {path} must hold exactly {list(RECEIPT_KEYS)}")
        require(receipt["schema"] == RECEIPT_SCHEMA, f"receipt {path} has another schema")
        require(receipt["status"] in STATUSES, f"receipt {path} has an unknown status {receipt['status']!r}")
        for key in ("kind", "procedure_revision", "observed_at", "next_action"):
            require(isinstance(receipt[key], str), f"receipt {path} {key} must be a string")
        for key in ("invocation", "identities", "observations"):
            require(isinstance(receipt[key], dict), f"receipt {path} {key} must be an object")
        for key in ("evidence", "prerequisite_receipts", "limitations"):
            require(isinstance(receipt[key], list), f"receipt {path} {key} must be a list")
        route = receipt["identities"].get("route") if receipt["kind"] == "route" else None
        key = (receipt["kind"], route)
        require(key not in found, f"more than one {receipt['kind']} receipt{' for ' + route if route else ''}")
        found[key] = receipt
        evidence.append({"kind": receipt["kind"], "route": route, "status": receipt["status"],
                         "sha256": sha256_bytes(data)})
    for kind, route in REQUIRED_RECEIPTS[operation]:
        what = f"{kind} receipt{' for route ' + route if route else ''}"
        receipt = found.get((kind, route))
        require(receipt is not None, f"{operation} requires a passing {what}",
                f"Supply the passing {what} for this manifest; {operation} waits for it.")
        require(receipt["manifest_sha256"] == digest, f"the {what} binds another manifest",
                "Supply receipts observed for this release unit; evidence for another unit does not carry over.")
        require(receipt["status"] == "pass", f"the {what} status is {receipt['status']!r}, not 'pass'",
                f"Resolve the {what} first: a failed or unknown result (an account partial write included) "
                "withholds this operation until a passing receipt replaces it.")
    extra = set(found) - set(REQUIRED_RECEIPTS[operation])
    require(not extra, f"{operation} takes no {sorted(kind for kind, _ in extra)} receipt")
    return found, evidence


# --------------------------------------------------------------------------
# GitHub


def check_url(url, what):
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    loopback = host == "localhost"
    try:
        loopback = loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    require(parts.scheme == "https" or (parts.scheme == "http" and loopback),
            f"{what} must use HTTPS (plain HTTP only for a loopback test stub): {url}")
    return parts


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    """The REST calls the publisher makes; every write maps an uncertain result to UnknownOutcome."""

    def __init__(self, repository, token, api=DEFAULT_API, uploads=DEFAULT_UPLOADS, downloads=DEFAULT_DOWNLOADS,
                 timeout=120):
        for url, what in ((api, "API URL"), (uploads, "uploads URL"), (downloads, "download base")):
            check_url(url, what)
        self.repository, self.token, self.timeout = repository, token, timeout
        self.api, self.uploads, self.downloads = api.rstrip("/"), uploads.rstrip("/"), downloads.rstrip("/")
        self.opener = urllib.request.build_opener(NoRedirect)

    def _send(self, method, url, body=None, headers=None, auth=True):
        """Return (status, headers, body); follow GET redirects, dropping authorization off the original host."""
        origin = urllib.parse.urlsplit(url).netloc
        for _ in range(6):
            check_url(url, "request URL")
            request = urllib.request.Request(url, data=body, method=method)
            request.add_header("User-Agent", USER_AGENT)
            request.add_header("X-GitHub-Api-Version", "2022-11-28")
            for name, value in (headers or {}).items():
                request.add_header(name, value)
            if auth and self.token and urllib.parse.urlsplit(url).netloc == origin:
                request.add_header("Authorization", f"Bearer {self.token}")
            try:
                with self.opener.open(request, timeout=self.timeout) as response:
                    return response.status, response.headers, response.read()
            except urllib.error.HTTPError as error:
                with error:
                    payload = error.read()
                if method == "GET" and error.code in (301, 302, 303, 307, 308) and error.headers.get("Location"):
                    url = urllib.parse.urljoin(url, error.headers["Location"])
                    continue
                return error.code, error.headers, payload
        raise ApiError(method, url, 310, b"too many redirects")

    def _call(self, method, url, body=None, headers=None, auth=True, write=False):
        try:
            status, response_headers, payload = self._send(method, url, body, headers, auth)
        except (OSError, http.client.HTTPException, socket.timeout) as error:
            if write:
                raise UnknownOutcome(f"{method} {url}: {type(error).__name__}: {error}") from None
            raise ApiError(method, url, 0, str(error).encode()) from None
        if write and (status >= 500 or status in (408, 429)):
            raise UnknownOutcome(f"{method} {url} returned HTTP {status}")
        return status, response_headers, payload

    def _repo(self, path):
        return f"{self.api}/repos/{self.repository}{path}"

    def get_json(self, path, absent_ok=False):
        url = self._repo(path)
        status, _, payload = self._call("GET", url, headers={"Accept": "application/vnd.github+json"})
        if status == 404 and absent_ok:
            return None
        if status != 200:
            raise ApiError("GET", url, status, payload)
        return strict_json(payload, f"GET {url}")

    def paged(self, path):
        items, page = [], 1
        while True:
            batch = self.get_json(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
            require(isinstance(batch, list), f"GET {path} did not return a list")
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    def releases_for_tag(self, tag):
        return [release for release in self.paged("/releases") if release.get("tag_name") == tag]

    def release(self, release_id):
        return self.get_json(f"/releases/{release_id}", absent_ok=True)

    def release_assets(self, release_id):
        return self.paged(f"/releases/{release_id}/assets")

    def latest_release_id(self):
        latest = self.get_json("/releases/latest", absent_ok=True)
        return None if latest is None else latest.get("id")

    def commit_exists(self, sha):
        return self.get_json(f"/git/commits/{sha}", absent_ok=True) is not None

    def tag(self, tag):
        """Return {tag_object, tag_object_type, commit} for an existing tag ref, or None."""
        ref = self.get_json(f"/git/ref/tags/{urllib.parse.quote(tag, safe='')}", absent_ok=True)
        if ref is None:
            return None
        require(isinstance(ref, dict) and ref.get("ref") == f"refs/tags/{tag}", f"tag ref lookup returned {ref!r}")
        obj = ref.get("object") or {}
        result = {"tag_object": obj.get("sha"), "tag_object_type": obj.get("type")}
        kind, sha = obj.get("type"), obj.get("sha")
        for _ in range(8):
            if kind != "tag":
                break
            peeled = self.get_json(f"/git/tags/{sha}")
            kind, sha = peeled["object"]["type"], peeled["object"]["sha"]
        require(kind == "commit" and isinstance(sha, str) and HEX40.fullmatch(sha),
                f"tag {tag} does not peel to a commit")
        result["commit"] = sha
        return result

    def create_release(self, payload):
        url = self._repo("/releases")
        status, _, body = self._call("POST", url, json.dumps(payload).encode(),
                                     {"Accept": "application/vnd.github+json", "Content-Type": "application/json"},
                                     write=True)
        if status != 201:
            raise ApiError("POST", url, status, body)
        return strict_json(body, "created release")

    def update_release(self, release_id, payload):
        url = self._repo(f"/releases/{release_id}")
        status, _, body = self._call("PATCH", url, json.dumps(payload).encode(),
                                     {"Accept": "application/vnd.github+json", "Content-Type": "application/json"},
                                     write=True)
        if status != 200:
            raise ApiError("PATCH", url, status, body)
        return strict_json(body, "updated release")

    def upload_asset(self, release_id, name, data, content_type):
        url = (f"{self.uploads}/repos/{self.repository}/releases/{release_id}/assets"
               f"?name={urllib.parse.quote(name, safe='')}")
        status, _, body = self._call("POST", url, data,
                                     {"Accept": "application/vnd.github+json", "Content-Type": content_type},
                                     write=True)
        if status != 201:
            raise ApiError("POST", url, status, body)
        return strict_json(body, "uploaded asset")

    def asset_bytes(self, asset_id):
        url = self._repo(f"/releases/assets/{asset_id}")
        status, _, payload = self._call("GET", url, headers={"Accept": "application/octet-stream"})
        if status != 200:
            raise ApiError("GET", url, status, payload)
        return payload

    def public_bytes(self, tag, name):
        url = (f"{self.downloads}/{self.repository}/releases/download/"
               f"{urllib.parse.quote(tag, safe='')}/{urllib.parse.quote(name, safe='')}")
        status, _, payload = self._call("GET", url, auth=False)
        return status, payload


def readback(read, settled):
    """Read until `settled(value)` or the attempts run out; return the last value. Reads only, never writes."""
    value = read()
    for _ in range(READBACK_ATTEMPTS - 1):
        if settled(value):
            break
        time.sleep(READBACK_DELAY)
        value = read()
    return value


# --------------------------------------------------------------------------
# Observations


def check_tag(gh, manifest, observations):
    """Observe the version's tag; refuse one that peels anywhere but the candidate."""
    tag = tag_name(manifest)
    observed = gh.tag(tag)
    observations["tag"] = observed
    candidate = manifest["candidate_commit"]
    publication = manifest["publication"]
    if observed is not None:
        require(observed["commit"] == candidate,
                f"tag {tag} peels to {observed['commit']}, not the candidate {candidate}: the source is stale",
                "Reconcile the existing tag with the release inventory; the publisher never moves a tag.")
    if publication["tag_object"] is not None:
        require(observed is not None and (observed["tag_object"], observed["tag_object_type"])
                == (publication["tag_object"], publication["tag_object_type"]),
                f"the manifest binds tag object {publication['tag_object']} ({publication['tag_object_type']}), "
                f"but the observed tag is {observed}")
    return observed


def check_release(release, manifest, draft, digest_note=None):
    tag = tag_name(manifest)
    candidate = manifest["candidate_commit"]
    require(release.get("tag_name") == tag, f"release {release.get('id')} names tag {release.get('tag_name')!r}")
    require(release.get("prerelease") is False, f"release {release.get('id')} is a prerelease")
    if draft:
        require(release.get("draft") is True, f"release {release.get('id')} for {tag} is already published",
                "Staging changes only a draft; use publish/promote, or reconcile the published release.")
        require(release.get("target_commitish") == candidate,
                f"draft {release.get('id')} targets {release.get('target_commitish')!r}, not the candidate {candidate}",
                "Reconcile the draft: it was staged for another source.")
    else:
        require(release.get("draft") is False, f"release {release.get('id')} for {tag} is still a draft")


def describe_asset(asset):
    return {key: asset.get(key) for key in ("id", "name", "size", "state", "digest")}


def verify_asset(gh, asset, expected):
    """Return None when a provider asset holds exactly the expected bytes, else the reason it differs."""
    if asset.get("state") != "uploaded":
        return f"state is {asset.get('state')!r}, not 'uploaded' (an incomplete upload)"
    if asset.get("size") != expected["size"]:
        return f"size {asset.get('size')} differs from {expected['size']}"
    digest = asset.get("digest")
    if digest is not None and digest != f"sha256:{expected['sha256']}":
        return f"provider digest {digest} differs from sha256:{expected['sha256']}"
    data = gh.asset_bytes(asset["id"])
    if len(data) != expected["size"] or sha256_bytes(data) != expected["sha256"]:
        return f"retrieved bytes hash to {sha256_bytes(data)}, not {expected['sha256']}"
    return None


def classify_assets(gh, assets, manifest):
    """Return ({name: verified asset}, missing names); refuse anything unapproved, incomplete, or different."""
    expected = expected_assets(manifest)
    present = {}
    for asset in assets:
        name = asset.get("name")
        require(name not in present, f"the release holds asset {name!r} twice")
        require(name in expected, f"the release holds unapproved asset {name!r} ({describe_asset(asset)})",
                "Reconcile the unapproved asset; the publisher never deletes or replaces one.")
        reason = verify_asset(gh, asset, expected[name])
        require(reason is None, f"asset {name!r} ({describe_asset(asset)}) differs from the manifest: {reason}",
                "Preserve the exposed asset and reconcile it: an upload retry never replaces different bytes, "
                "and changed content needs a new identity. An incomplete (starter) upload holds no bytes; "
                "after reading it back, remove it by hand before staging again.")
        present[name] = asset
    return present, sorted(set(expected) - set(present))


def verify_release_assets(gh, release_id, manifest):
    assets = gh.release_assets(release_id)
    present, missing = classify_assets(gh, assets, manifest)
    return present, missing


# --------------------------------------------------------------------------
# Receipts


class Run:
    """Collects the receipt for one operation."""

    def __init__(self, operation, kind, args):
        self.operation, self.kind = operation, kind
        self.digest = getattr(args, "manifest_sha256", None)
        self.revision = None
        self.observations = {"effects": []}
        self.identities = {}
        self.evidence = []
        self.prerequisites = []
        self.limitations = []
        self.invocation = {
            "operation": operation,
            "repository": getattr(args, "repository", None),
            "workflow": {key.lower(): os.environ[key] for key in
                         ("GITHUB_WORKFLOW_REF", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA", "GITHUB_REF")
                         if key in os.environ},
        }

    def effect(self, action, **details):
        self.observations["effects"].append({"action": action, **details})

    def receipt(self, status, next_action):
        return {
            "schema": RECEIPT_SCHEMA,
            "kind": self.kind,
            "status": status,
            "manifest_sha256": self.digest,
            "procedure_revision": self.revision or "unknown",
            "invocation": self.invocation,
            "observed_at": now(),
            "evidence": self.evidence,
            "prerequisite_receipts": self.prerequisites,
            "identities": self.identities,
            "observations": self.observations,
            "limitations": self.limitations,
            "next_action": next_action,
        }


def unit_directory(args, scratch):
    if args.unit_archive is not None:
        directory = Path(scratch) / "unit"
        directory.mkdir()
        extract_unit(args.unit_archive, directory)
        return directory
    return Path(args.unit)


def github_for(args):
    token = os.environ.get("GITHUB_TOKEN", "")
    require(token, "GITHUB_TOKEN must hold a token that can read draft releases")
    return GitHub(args.repository, token, args.api_url, args.uploads_url, args.download_base)


# --------------------------------------------------------------------------
# stage


def stage(args, record, builder, scratch):
    gh = github_for(args)
    unit = unit_directory(args, scratch)
    manifest, digest = load_unit(builder, unit, args.manifest_sha256, args.repository)
    receipts, record.prerequisites = load_receipts(args.receipt, "stage", digest)
    record.evidence.append({"name": MANIFEST_NAME, "sha256": digest})
    tag, candidate = tag_name(manifest), manifest["candidate_commit"]
    record.identities.update({"repository": args.repository, "tag_ref": f"refs/tags/{tag}", "source_commit": candidate,
                              "full_version": manifest["allocation"]["full_version"]})
    record.limitations += [
        "A draft receipt covers the draft's provider state and authenticated retrieval only; native, route, "
        "and public-download evidence remain separate.",
        "The release listing is read through the provider API, which may lag a concurrent write; the final "
        "readback repeats it.",
    ]

    require(gh.commit_exists(candidate), f"the candidate {candidate} is not in {args.repository}",
            "Push the reviewed candidate to the repository before staging.")
    check_tag(gh, manifest, record.observations)
    releases = gh.releases_for_tag(tag)
    record.observations["releases_before"] = [release.get("id") for release in releases]
    require(len(releases) <= 1, f"{len(releases)} releases name {tag}: competing writers or an unreconciled inventory",
            "Reconcile the releases that name this tag before staging.")
    expected_id = manifest["publication"]["release_id"]
    if releases:
        release = releases[0]
        require(expected_id is None or release.get("id") == expected_id,
                f"draft {release.get('id')} is not the manifest's release {expected_id}")
        check_release(release, manifest, draft=True)
        record.observations["draft"] = "reconciled"
    else:
        require(expected_id is None, f"the manifest binds release {expected_id}, which no longer exists",
                "Reconcile the missing release; the publisher does not recreate a bound release.")
        payload = {"tag_name": tag, "target_commitish": candidate, "name": tag, "draft": True, "prerelease": False,
                   "body": (f"computer-use-linux {manifest['allocation']['full_version']} (KDE Wayland x86_64).\n\n"
                            f"Release-unit manifest SHA-256: `{digest}`\nSource commit: `{candidate}`\n")}
        try:
            created = gh.create_release(payload)
            record.effect("create-draft", release_id=created.get("id"), outcome="applied")
        except UnknownOutcome as error:
            record.effect("create-draft", outcome="unknown", error=str(error))
            found = readback(lambda: gh.releases_for_tag(tag), lambda value: len(value) > 0)
            if not found:
                raise Stop("unknown", f"draft creation for {tag} has an unknown outcome, and no release is visible: "
                           f"{error}", "Read the releases for this tag back again before any further write; "
                           "stage again only once no release for the tag is visible.") from None
            created = found[0]
            record.effect("create-draft-readback", release_id=created.get("id"), outcome="applied")
        settled = readback(lambda: gh.releases_for_tag(tag), lambda value: len(value) >= 1)
        ids = [item.get("id") for item in settled]
        if ids != [created.get("id")]:
            raise Stop("fail", f"after creating draft {created.get('id')}, the releases naming {tag} are {ids}: a "
                       "competing writer created another", "Reconcile the competing releases; stage refuses until "
                       "exactly one draft names the tag.")
        release = settled[0]
        check_release(release, manifest, draft=True)
        record.observations["draft"] = "created"
    release_id = release["id"]
    record.identities["release_id"] = release_id

    present, missing = verify_release_assets(gh, release_id, manifest)
    record.observations["assets_before"] = sorted(present)
    expected = expected_assets(manifest)
    for name in missing:
        # Read the release again just before writing. It must still be a draft, and an asset of this name that a
        # competing writer uploaded meanwhile is left alone; the final readback judges its bytes.
        current = gh.release(release_id)
        require(current is not None, f"draft {release_id} disappeared during staging")
        check_release(current, manifest, draft=True)
        if any(asset.get("name") == name for asset in gh.release_assets(release_id)):
            record.effect("upload", name=name, outcome="present-before-write")
            continue
        data = (unit / name).read_bytes()
        try:
            gh.upload_asset(release_id, name, data, CONTENT_TYPES[expected[name]["role"]])
            record.effect("upload", name=name, outcome="applied")
        except UnknownOutcome as error:
            record.effect("upload", name=name, outcome="unknown", error=str(error))
            assets = readback(lambda: gh.release_assets(release_id),
                              lambda value: any(asset.get("name") == name for asset in value))
            if not any(asset.get("name") == name for asset in assets):
                raise Stop("unknown", f"the upload of {name} has an unknown outcome and the asset is not visible: "
                           f"{error}", "Read the draft's assets back again; stage again only once the asset's "
                           "absence is confirmed.") from None
            record.effect("upload-readback", name=name, outcome="visible")
        except ApiError as error:
            # A rejected upload (for example a name a competing writer took) wrote nothing; the readback decides.
            record.effect("upload", name=name, outcome="rejected", error=str(error))

    release = gh.release(release_id)
    require(release is not None, f"draft {release_id} disappeared during staging")
    check_release(release, manifest, draft=True)
    present, missing = verify_release_assets(gh, release_id, manifest)
    if missing:
        raise Stop("fail", f"after staging, draft {release_id} still lacks {missing}",
                   "Read the draft back and stage again.")
    ids = [item.get("id") for item in gh.releases_for_tag(tag)]
    if ids != [release_id]:
        raise Stop("fail", f"after staging, the releases naming {tag} are {ids}",
                   "Reconcile the competing releases.")
    record.identities["tag"] = check_tag(gh, manifest, record.observations)
    record.identities["assets"] = [describe_asset(present[name]) for name in sorted(present)]
    record.observations.update({"release_state": "draft", "authenticated_retrieval": "every asset's bytes match the "
                                "manifest", "construction_receipt": receipts[("construction", None)]["status"]})
    return "pass", "Qualify the draft assets (native and both routes) before publish."


# --------------------------------------------------------------------------
# publish


def published_release(gh, manifest, release_id, draft):
    tag = tag_name(manifest)
    releases = gh.releases_for_tag(tag)
    ids = [release.get("id") for release in releases]
    require(ids == [release_id], f"the releases naming {tag} are {ids}, not exactly the receipted {release_id}",
            "Reconcile the releases for this tag before continuing.")
    release = releases[0]
    check_release(release, manifest, draft=draft)
    present, missing = verify_release_assets(gh, release_id, manifest)
    require(not missing, f"release {release_id} lacks {missing}", "Stage the missing assets first.")
    return release, present


def publish(args, record, builder, scratch):
    gh = github_for(args)
    unit = unit_directory(args, scratch)
    manifest, digest = load_unit(builder, unit, args.manifest_sha256, args.repository)
    receipts, record.prerequisites = load_receipts(args.receipt, "publish", digest)
    record.evidence.append({"name": MANIFEST_NAME, "sha256": digest})
    tag, candidate = tag_name(manifest), manifest["candidate_commit"]
    release_id = receipts[("draft", None)]["identities"].get("release_id")
    require(type(release_id) is int and release_id > 0, "the draft receipt binds no release_id")
    record.identities.update({"repository": args.repository, "tag_ref": f"refs/tags/{tag}", "source_commit": candidate,
                              "release_id": release_id})
    record.limitations += [
        "Latest selection is observed through the provider's latest-release endpoint.",
        "Publication does not prove anonymous public download; a public-download receipt must follow.",
    ]
    check_tag(gh, manifest, record.observations)
    _, before = published_release(gh, manifest, release_id, draft=True)
    asset_ids = {name: asset["id"] for name, asset in before.items()}
    try:
        gh.update_release(release_id, {"draft": False, "make_latest": "false"})
        record.effect("publish", release_id=release_id, outcome="applied")
    except UnknownOutcome as error:
        record.effect("publish", release_id=release_id, outcome="unknown", error=str(error))
        observed = readback(lambda: gh.release(release_id), lambda value: value and value.get("draft") is False)
        if not observed or observed.get("draft") is not False:
            raise Stop("unknown", f"publishing release {release_id} has an unknown outcome and it still reads as a "
                       f"draft: {error}", "Read the release back again; publish again only once it is confirmed "
                       "to be an unchanged draft.") from None
    except ApiError as error:
        raise Stop("refused", f"the provider rejected publication: {error}",
                   "Read the release back and reconcile before publishing again.") from None
    readback(lambda: gh.release(release_id), lambda value: value and value.get("draft") is False)
    try:
        release, after = published_release(gh, manifest, release_id, draft=False)
    except Stop as stop:
        raise Stop("fail", f"after publication: {stop}", stop.next_action) from None
    if {name: asset["id"] for name, asset in after.items()} != asset_ids:
        raise Stop("fail", "the published release's assets are not the staged assets",
                   "Reconcile the exposed assets; publication must keep the draft's assets unchanged.")
    observed_tag = readback(lambda: gh.tag(tag), lambda value: value is not None)
    if observed_tag is None or observed_tag["commit"] != candidate:
        raise Stop("fail", f"after publication, tag {tag} reads as {observed_tag}, not the candidate {candidate}",
                   "Reconcile the tag; promotion is withheld.")
    latest = gh.latest_release_id()
    record.observations.update({"release_state": "published", "latest_release_id": latest,
                                "assets_unchanged": True, "draft_receipt_release_id": release_id})
    record.identities.update({"tag_object": observed_tag["tag_object"], "tag_object_type": observed_tag["tag_object_type"],
                              "assets": [describe_asset(after[name]) for name in sorted(after)]})
    if latest == release_id:
        raise Stop("fail", f"GitHub selects release {release_id} as latest while public-download checks are open",
                   "Clear latest selection for this release by hand, then record the public-download receipt.")
    return "pass", "Run the ordinary public downloads with fresh caches for both routes, then promote."


# --------------------------------------------------------------------------
# promote


def isolated_git_env(home, token=None):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0",
           "LC_ALL": "C", "TZ": "UTC"}
    if token:
        credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credential}"})
    return env


def git_command(command, env):
    """Run one Git command; a test may replace this indirection to interleave a competing writer."""
    return subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


GIT = git_command


def remote_ref(remote, env):
    result = GIT(["git", "ls-remote", "--refs", remote, STABLE_REF], env)
    if result.returncode != 0:
        raise ApiError("ls-remote", remote, result.returncode, result.stderr)
    lines = [line.split("\t") for line in result.stdout.decode().splitlines() if line]
    matches = [sha for sha, ref in lines if ref == STABLE_REF]
    require(len(matches) <= 1, f"{STABLE_REF} is listed more than once")
    return matches[0] if matches else None


def check_remote(remote, repository):
    if remote.startswith("https://"):
        require(remote == f"https://github.com/{repository}.git", f"the Git remote must be the repository: {remote}")
    else:
        require(Path(remote).is_absolute(), f"a non-HTTPS Git remote must be an absolute local path: {remote}")


def promote(args, record, builder, scratch):
    gh = github_for(args)
    unit = unit_directory(args, scratch)
    manifest, digest = load_unit(builder, unit, args.manifest_sha256, args.repository)
    receipts, record.prerequisites = load_receipts(args.receipt, "promote", digest)
    record.evidence.append({"name": MANIFEST_NAME, "sha256": digest})
    remote = args.git_remote or f"https://github.com/{args.repository}.git"
    check_remote(remote, args.repository)
    preimage = args.stable_preimage
    require(preimage == "absent" or HEX40.fullmatch(preimage or "") is not None,
            "--stable-preimage must be a full commit ID or 'absent'")
    expected_pre = None if preimage == "absent" else preimage
    tag, candidate = tag_name(manifest), manifest["candidate_commit"]
    catalog = manifest["catalog"]
    release_id = receipts[("publication", None)]["identities"].get("release_id")
    require(type(release_id) is int and release_id > 0, "the publication receipt binds no release_id")
    record.identities.update({"repository": args.repository, "ref": STABLE_REF, "authorized_preimage": expected_pre,
                              "catalog_commit": catalog["commit"], "catalog_tree": catalog["tree"],
                              "release_id": release_id})
    record.limitations += [
        "The anonymous asset check retrieves the release assets only; launcher and client behavior belong to "
        "the public-download and route receipts.",
    ]

    check_tag(gh, manifest, record.observations)
    require(record.observations["tag"] is not None, f"tag {tag} does not exist; publish first")
    _, present = published_release(gh, manifest, release_id, draft=False)
    record.observations["published_assets"] = [describe_asset(present[name]) for name in sorted(present)]
    expected = expected_assets(manifest)
    public = {}
    for name in sorted(expected):
        try:
            status, data = gh.public_bytes(tag, name)
        except ApiError as error:
            status, data = None, b""
            public[name] = f"error: {error}"
        else:
            public[name] = status
        require(status == 200 and sha256_bytes(data) == expected[name]["sha256"],
                f"anonymous download of {name} failed or differs (status {status})",
                "Promotion is withheld until ordinary public download works; record a failed public-download "
                "receipt and repair the release.")
    record.observations["anonymous_downloads"] = public
    record.observations["latest_release_id"] = gh.latest_release_id()

    work = Path(scratch) / "catalog.git"
    env = isolated_git_env(scratch, gh.token if remote.startswith("https://") else None)
    run(["git", "init", "--quiet", "--bare", str(work)], env=env)
    bundle = unit / f"computer-use-linux-{manifest['allocation']['full_version']}-catalog.bundle"
    run(["git", "-C", str(work), "fetch", "--quiet", str(bundle), "refs/heads/catalog:refs/heads/catalog"], env=env)
    commit = run(["git", "-C", str(work), "rev-parse", "refs/heads/catalog"], env=env).stdout.decode().strip()
    require(commit == catalog["commit"], f"the catalog bundle holds {commit}, not {catalog['commit']}")

    try:
        observed_pre = remote_ref(remote, env)
    except ApiError as error:
        refuse(f"cannot read {STABLE_REF}: {error}")
    record.observations["observed_preimage"] = observed_pre
    require(observed_pre == expected_pre,
            f"{STABLE_REF} is {observed_pre or 'absent'}, not the authorized preimage {expected_pre or 'absent'}: "
            "the ref is stale or a competing writer moved it", "Obtain authority for the observed preimage, "
            "then promote again.")
    lease = f"--force-with-lease={STABLE_REF}:{expected_pre or ''}"
    result = GIT(["git", "-C", str(work), "push", "--porcelain", "--no-verify", lease, remote,
                  f"{commit}:{STABLE_REF}"], env)
    pushed = result.returncode == 0
    record.effect("push", ref=STABLE_REF, commit=commit, lease=expected_pre,
                  outcome="applied" if pushed else "rejected-or-unknown",
                  diagnostics=result.stderr.decode("utf-8", "replace").strip()[-500:])
    try:
        final = remote_ref(remote, env)
    except ApiError as error:
        raise Stop("unknown", f"cannot read {STABLE_REF} back after the push: {error}",
                   f"Read {STABLE_REF} back before any further write.") from None
    record.observations["final_ref"] = final
    if final != commit:
        if final == expected_pre and not pushed:
            raise Stop("fail", f"the push to {STABLE_REF} was not applied; the ref still holds the preimage",
                       "Read the diagnostics; promote again once the cause is resolved.")
        raise Stop("fail", f"{STABLE_REF} reads {final or 'absent'} after the push, not {commit}: a competing writer",
                   "Reconcile the stable ref; promotion is withheld.")
    readback_repo = Path(scratch) / "readback.git"
    run(["git", "init", "--quiet", "--bare", str(readback_repo)], env=env)
    run(["git", "-C", str(readback_repo), "fetch", "--quiet", remote, f"{STABLE_REF}:refs/heads/readback"], env=env)
    tree = run(["git", "-C", str(readback_repo), "rev-parse", "refs/heads/readback^{tree}"], env=env).stdout.decode()
    fetched = run(["git", "-C", str(readback_repo), "rev-parse", "refs/heads/readback"], env=env).stdout.decode()
    if (fetched.strip(), tree.strip()) != (commit, catalog["tree"]):
        raise Stop("fail", f"{STABLE_REF} content reads back as {fetched.strip()} / {tree.strip()}",
                   "Reconcile the stable ref.")
    record.observations["catalog_readback"] = {"commit": commit, "tree": catalog["tree"]}
    return "pass", "Record the promotion receipt; the release unit is the stable catalog."


# --------------------------------------------------------------------------
# observe


def observe(args, record, builder, scratch):
    gh = github_for(args)
    require(args.repository == REPOSITORY, f"this publisher serves only {REPOSITORY}")
    try:
        version = builder.parse_version(args.full_version)
    except builder.Refusal as error:
        refuse(str(error))
    tag = "v" + version.group(0)
    releases = gh.releases_for_tag(tag)
    observed_tag = gh.tag(tag)
    state = {
        "repository": args.repository,
        "tag_ref": f"refs/tags/{tag}",
        "tag": observed_tag,
        "releases": [{"id": release.get("id"), "draft": release.get("draft"), "prerelease": release.get("prerelease"),
                      "target_commitish": release.get("target_commitish"),
                      "assets": [describe_asset(asset) for asset in gh.release_assets(release.get("id"))]}
                     for release in releases],
        "latest_release_id": gh.latest_release_id(),
    }
    if args.publication_state:
        require(len(releases) <= 1, f"{len(releases)} releases name {tag}; the publication state is ambiguous")
        output = {"schema": PUBLICATION_STATE_SCHEMA, "status": "pass", "repository": args.repository,
                  "tag_ref": f"refs/tags/{tag}",
                  "tag_object": observed_tag and observed_tag["tag_object"],
                  "tag_object_type": observed_tag and observed_tag["tag_object_type"],
                  "release_id": releases[0]["id"] if releases else None}
    else:
        output = {"observed_at": now(), **state}
    return output


# --------------------------------------------------------------------------
# CLI


def add_common(parser, unit=True):
    parser.add_argument("--repository", default=REPOSITORY)
    parser.add_argument("--api-url", default=os.environ.get("GITHUB_API_URL", DEFAULT_API))
    parser.add_argument("--uploads-url", default=DEFAULT_UPLOADS)
    parser.add_argument("--download-base", default=DEFAULT_DOWNLOADS)
    if unit:
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("--unit", help="constructed unit directory")
        source.add_argument("--unit-archive", help="tar of the unit directory's files")
        parser.add_argument("--manifest-sha256", required=True, help="manifest digest recorded at review")
        parser.add_argument("--receipt", action="append", default=[], help="prerequisite receipt (repeatable)")
        parser.add_argument("--receipt-out", help="write this run's receipt here")


OPERATIONS = {"stage": ("draft", stage), "publish": ("publication", publish), "promote": ("promotion", promote)}


def check(args, builder, scratch):
    """Validate a unit and an operation's receipts offline: no token, no network, no write."""
    unit = unit_directory(args, scratch)
    manifest, digest = load_unit(builder, unit, args.manifest_sha256, args.repository)
    _, evidence = load_receipts(args.receipt, args.operation, digest)
    return {"status": "valid", "operation": args.operation, "manifest_sha256": digest,
            "full_version": manifest["allocation"]["full_version"], "receipts": evidence}


def split_receipts():
    """Write the receipts of a workflow input, a JSON array of base64-encoded receipt files, byte for byte."""
    try:
        encoded = json.loads(os.environ["RECEIPTS"])
        directory = Path(os.environ["RECEIPT_DIR"])
    except (KeyError, ValueError) as error:
        refuse(f"RECEIPTS must be a JSON array and RECEIPT_DIR a directory: {error}")
    require(isinstance(encoded, list) and 0 < len(encoded) <= 8 and all(isinstance(item, str) for item in encoded),
            "RECEIPTS must be a JSON array of one to eight base64 strings")
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for index, item in enumerate(encoded):
        try:
            data = base64.b64decode(item, validate=True)
        except ValueError as error:
            refuse(f"receipt {index} is not base64: {error}")
        path = directory / f"receipt-{index:02d}.json"
        with open(path, "xb") as handle:
            handle.write(data)
        written.append({"path": str(path), "sha256": sha256_bytes(data)})
    return {"status": "written", "receipts": written}


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in OPERATIONS:
        sub = commands.add_parser(name)
        add_common(sub)
        if name == "promote":
            sub.add_argument("--stable-preimage", required=True, help="authorized preimage commit, or 'absent'")
            sub.add_argument("--git-remote", help="defaults to the repository on github.com")
    sub = commands.add_parser("check", help="validate a unit and an operation's receipts offline; writes nothing")
    add_common(sub)
    sub.add_argument("--operation", required=True, choices=sorted(OPERATIONS))
    commands.add_parser("split-receipts", help="write the base64 receipts in $RECEIPTS into $RECEIPT_DIR")
    sub = commands.add_parser("observe", help="read the release destination back; writes nothing")
    add_common(sub, unit=False)
    sub.add_argument("--full-version", required=True)
    sub.add_argument("--publication-state", action="store_true",
                     help="emit the builder's publication-state record instead of the full observation")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "split-receipts":
        try:
            output = split_receipts()
        except (Stop, OSError) as error:
            print(f"fork-release publish: refused: {error}", file=sys.stderr)
            return EXIT["refused"]
        print(json.dumps(output, indent=2, sort_keys=True))
        return 0
    builder = load_builder()
    if args.command in ("observe", "check"):
        with tempfile.TemporaryDirectory(prefix="cul-publish-") as scratch:
            try:
                if args.command == "observe":
                    output = observe(args, None, builder, scratch)
                else:
                    output = check(args, builder, scratch)
            except (Stop, ApiError) as error:
                print(f"fork-release publish: refused: {error}", file=sys.stderr)
                return EXIT["refused"]
        print(json.dumps(output, indent=2, sort_keys=True))
        return 0

    kind, operation = OPERATIONS[args.command]
    record = Run(args.command, kind, args)
    with tempfile.TemporaryDirectory(prefix="cul-publish-") as scratch:
        try:
            record.revision = publisher_identity()
            status, next_action = operation(args, record, builder, scratch)
            message = None
        except Stop as stop:
            status, next_action, message = stop.status, stop.next_action, str(stop)
        except UnknownOutcome as error:
            status, message = "unknown", str(error)
            next_action = "Read the destination back with `observe` before any further write."
        except ApiError as error:
            status, message = "refused", str(error)
            next_action = "Read the destination back with `observe`, then reconcile."
    if message:
        record.observations["result"] = message
        # A refusal after this run's first write is a failed operation, not a clean refusal.
        if status == "refused" and record.observations["effects"]:
            status = "fail"
    receipt = record.receipt(status, next_action)
    text = json.dumps(receipt, indent=2, sort_keys=True) + "\n"
    if args.receipt_out:
        Path(args.receipt_out).write_text(text, encoding="utf-8")
    print(text, end="")
    if message:
        print(f"fork-release publish: {status}: {message}", file=sys.stderr)
    return EXIT[status]


if __name__ == "__main__":
    sys.exit(main())
