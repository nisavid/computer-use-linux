#!/usr/bin/env python3
"""Preflight, build, verify, and receipt-produce a computer-use-linux fork release unit.

`preflight` checks dispatch inputs, candidate ancestry on main, workflow-tree
parity for staging, and digest-selected input records read from the
`release-records` ref (including post-draft refusal while any tag or release
exists). `build` constructs the release unit twice into separate empty
directories, checks byte-for-byte parity across all declared outputs, and packs
only the two build archives (`first-unit.tar` and `second-unit.tar`) for a clean
verification VM. `verify` re-checks the inputs and publication-state record on a
clean VM with no candidate code, extracts and compares both build archives,
validates both outputs with `build.py validate`, writes the public-safe
construction receipt, self-checks `release-unit.tar` and
`construction-receipt.json` with `publish.py check --operation stage`, and emits
the verified release unit only when every check passes.

docs/agents/release-unit.md defines the interfaces; docs/agents/release-preparation.md
defines the procedure. Nothing here allocates, tags, uploads, or publishes.
"""

import argparse
import datetime
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import typing
from pathlib import Path

CONSTRUCT_DIR = Path(__file__).resolve().parent
CONSTRUCT_FILES = ("build.py", "inputs.json", "launcher.sh", "publish.py", "construct.py", "construct-in-actions.sh")


def load_sibling(filename, module_name):
    path = CONSTRUCT_DIR / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None, f"{filename} must sit beside construct.py"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BUILDER = load_sibling("build.py", "fork_release_construct_build")
PUBLISH = load_sibling("publish.py", "fork_release_construct_publish")

REPOSITORY = BUILDER.REPOSITORY
RECEIPT_SCHEMA = BUILDER.RECEIPT_SCHEMA
PUBLICATION_IDENTITIES = BUILDER.PUBLICATION_IDENTITIES
RUNTIME_ASSET = BUILDER.RUNTIME_ASSET
HEX40 = BUILDER.HEX40
HEX64 = BUILDER.HEX64
sha256_bytes = BUILDER.sha256_bytes
MAX_RECEIPT_BYTES = PUBLISH.MAX_RECEIPT_BYTES
UNRECOGNIZED = PUBLISH.UNRECOGNIZED
RUN_NUMBER = PUBLISH.RUN_NUMBER
EXIT = {"pass": 0, "refused": 2, "fail": 3}

DEFAULT_RECORDS_REF = "refs/remotes/origin/release-records"
LOGICAL_RECORDS_REF = "refs/heads/release-records"
UPSTREAM_OBSERVATION_SCHEMA = "computer-use-linux/upstream-release-input/v1"
CONSTRUCT_WORKFLOW_PATH = ".github/workflows/fork-release-construct.yml"
CONSTRUCT_WORKFLOW_REF = f"{REPOSITORY}/{CONSTRUCT_WORKFLOW_PATH}@refs/heads/main"
BUILD_ARCHIVE_NAMES = ("first-unit.tar", "second-unit.tar")
UNIT_ARCHIVE_NAME = "release-unit.tar"
RECEIPT_FILE_NAME = "construction-receipt.json"

# Strict public-safe repository review reference (Decision 4).
SOURCE_REVIEW_REF = re.compile(
    r"(?:#[1-9][0-9]{0,9}|(?:pr|pull|issue)[/#-][1-9][0-9]{0,9}|commit/[0-9a-f]{40}|sha256:[0-9a-f]{64}|"
    r"https://github\.com/" + re.escape(REPOSITORY) + r"/(?:pull|issues)/[1-9][0-9]{0,9}|"
    r"https://github\.com/" + re.escape(REPOSITORY) + r"/commit/[0-9a-f]{40})",
    re.ASCII,
)

CONSTRUCT_WORKFLOW_ENVIRONMENT = {
    "GITHUB_WORKFLOW_REF": lambda value: value == CONSTRUCT_WORKFLOW_REF,
    "GITHUB_RUN_ID": lambda value: RUN_NUMBER.fullmatch(value) is not None,
    "GITHUB_RUN_ATTEMPT": lambda value: RUN_NUMBER.fullmatch(value) is not None,
    "GITHUB_SHA": lambda value: HEX40.fullmatch(value) is not None,
    "GITHUB_REF": lambda value: value == "refs/heads/main",
}

PASS_NEXT_ACTION = (
    "Review manifest_sha256 and construction-receipt.json, then dispatch "
    "fork-release-publish.yml with step=stage."
)
REFUSED_NEXT_ACTION = (
    "Correct the refused input, candidate, or destination state, then dispatch "
    "fork-release-construct.yml again."
)
FAILED_NEXT_ACTION = (
    "Inspect the construction verification failure, resolve the build or validation defect, "
    "and dispatch fork-release-construct.yml again."
)

CONSTRUCTION_LIMITATIONS = [
    "Trust boundary (#76 Option A, as the repository owner decided): build runs only on reviewed commits on "
    "main with no write GITHUB_TOKEN scope and without runner confinement; candidate code in the build job "
    "can read the runner's runtime tokens and use them to write caches scoped to main and upload artifacts "
    "into its own run, and can reach the network.",
    "verify runs no candidate code and does not confirm facts that the build job records, where candidate code "
    "could falsify them: that two builds ran (verify sees only whether the two archives it receives hold equal "
    "files), the runtime's origin, reported version, and library needs, and the toolchain and host tools. verify "
    "also does not compare the packaged files with candidate_commit.",
    "Publication state was verified against the supplied digest-checked record from release-records; live "
    "observe-state in Actions is deferred until draft-listing visibility is confirmed.",
    "No contained runtime start was run; contained starts are not maintained for supplied units.",
    "No desktop (native), installation route, or anonymous public-download qualification was run.",
    "Post-build manifest review of manifest_sha256 and this receipt is still required before dispatching "
    "fork-release-publish.yml with step=stage.",
]


class Refusal(Exception):
    """A construction precondition failed before build-output verification."""

    def __init__(self, message, stage="preflight", detail=None):
        super().__init__(message)
        self.stage = stage
        self.detail = detail


class BuildFailure(Exception):
    """Build execution or build-output verification failed."""

    def __init__(self, message, stage="verify", detail=None):
        super().__init__(message)
        self.stage = stage
        self.detail = detail


def refuse(message, stage="preflight", detail=None) -> typing.NoReturn:
    raise Refusal(message, stage=stage, detail=detail)


def fail(message, stage="verify", detail=None) -> typing.NoReturn:
    raise BuildFailure(message, stage=stage, detail=detail)


def require(condition, message, stage="preflight", detail=None):
    if not condition:
        refuse(message, stage=stage, detail=detail)


def require_build(condition, message, stage="verify", detail=None):
    if not condition:
        fail(message, stage=stage, detail=detail)


def in_actions():
    return os.environ.get("GITHUB_ACTIONS") == "true"


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def valid_real_version(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = BUILDER.parse_version(value)
    except BUILDER.Refusal:
        return False
    return parsed.group("synthetic") is None


def valid_review_ref(value):
    return (
        isinstance(value, str)
        and SOURCE_REVIEW_REF.fullmatch(value) is not None
        and PUBLISH.unsafe_reason(value) is None
    )


def workflow_invocation():
    """Validated Actions environment for fork-release-construct.yml."""
    return {
        key.lower(): os.environ[key] if valid(os.environ[key]) else UNRECOGNIZED
        for key, valid in CONSTRUCT_WORKFLOW_ENVIRONMENT.items()
        if key in os.environ
    }


def dispatch_invocation(args):
    """Public-safe summary of dispatch inputs; any malformed value becomes 'unrecognized'."""
    def checked(value, predicate):
        return value if predicate(value) else UNRECOGNIZED

    is_hex40 = lambda v: isinstance(v, str) and HEX40.fullmatch(v) is not None
    is_hex64 = lambda v: isinstance(v, str) and HEX64.fullmatch(v) is not None
    latest = getattr(args, "latest_observation_sha256", None)
    return {
        "candidate_commit": checked(getattr(args, "candidate", None), is_hex40),
        "full_version": checked(getattr(args, "full_version", None), valid_real_version),
        "records_ref": LOGICAL_RECORDS_REF,
        "records_commit": checked(getattr(args, "records_commit", None), is_hex40),
        "allocation_receipt_sha256": checked(getattr(args, "allocation_receipt_sha256", None), is_hex64),
        "baseline_sha256": checked(getattr(args, "baseline_sha256", None), is_hex64),
        "publication_state_sha256": checked(getattr(args, "publication_state_sha256", None), is_hex64),
        "latest_observation_sha256": None if not latest else checked(latest, is_hex64),
        "source_review_ref": checked(getattr(args, "source_review_ref", None), valid_review_ref),
    }


# --------------------------------------------------------------------------
# Checkout, candidate, and release-records validation


def git_run(repo, *git_args, env=None):
    return subprocess.run(
        ["git", "-C", str(repo), *git_args],
        env=env if env is not None else PUBLISH.checkout_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def construct_identity():
    """Return (top, revision, builder_id) after verifying committed procedure files."""
    env = PUBLISH.checkout_env()
    top_res = git_run(CONSTRUCT_DIR, "rev-parse", "--show-toplevel", env=env)
    require(top_res.returncode == 0, "cannot locate the construction checkout", stage="identity",
            detail=top_res.stderr.decode("utf-8", "replace").strip())
    top = Path(top_res.stdout.decode("utf-8", "replace").strip())
    rev_res = git_run(top, "rev-parse", "--verify", "HEAD^{commit}", env=env)
    require(rev_res.returncode == 0, "cannot read the checkout HEAD commit", stage="identity",
            detail=rev_res.stderr.decode("utf-8", "replace").strip())
    revision = rev_res.stdout.decode("utf-8", "replace").strip()
    require(HEX40.fullmatch(revision) is not None, "checkout HEAD is not a full commit ID", stage="identity")
    for name in CONSTRUCT_FILES:
        file_path = CONSTRUCT_DIR / name
        rel = file_path.relative_to(top).as_posix()
        blob = git_run(top, "cat-file", "blob", f"{revision}:{rel}", env=env)
        require(blob.returncode == 0 and file_path.is_file() and file_path.read_bytes() == blob.stdout,
                f"construction file {rel} differs from revision {revision}; run only committed, reviewed source",
                stage="identity")
    try:
        builder_id = BUILDER.builder_identity()
    except BUILDER.Refusal as error:
        refuse("builder identity check failed", stage="identity", detail=str(error))
    require(builder_id["revision"] == revision, "builder revision differs from checkout HEAD", stage="identity")
    return top, revision, builder_id


def check_candidate_on_main_and_workflows(source_repo, candidate, revision):
    """Refuse a candidate that is not an ancestor of main HEAD or whose workflows differ."""
    env = PUBLISH.checkout_env()
    head_res = git_run(source_repo, "rev-parse", "--verify", "HEAD^{commit}", env=env)
    require(head_res.returncode == 0, "cannot read HEAD in the source repository", stage="candidate")
    head = head_res.stdout.decode("utf-8", "replace").strip()
    require(HEX40.fullmatch(head) is not None, "source repository HEAD is not a full commit ID", stage="candidate")
    cand_res = git_run(source_repo, "rev-parse", "--verify", f"{candidate}^{{commit}}", env=env)
    require(cand_res.returncode == 0 and cand_res.stdout.decode("utf-8", "replace").strip() == candidate,
            f"candidate commit {candidate} is not present in the checkout", stage="candidate")
    anc_res = git_run(source_repo, "merge-base", "--is-ancestor", candidate, head, env=env)
    require(anc_res.returncode == 0,
            f"candidate commit {candidate} is not an ancestor of main HEAD {head}",
            stage="candidate")
    base = os.environ.get("GITHUB_SHA") or head
    require(HEX40.fullmatch(base) is not None, "GITHUB_SHA is not a full commit ID", stage="workflows")
    base_res = git_run(source_repo, "cat-file", "-e", f"{base}^{{commit}}", env=env)
    require(base_res.returncode == 0, f"dispatched revision {base} is not in this checkout", stage="workflows")

    def workflows_tree(commit):
        res = git_run(source_repo, "rev-parse", "--verify", "--quiet", f"{commit}:.github/workflows", env=env)
        tree = res.stdout.decode("utf-8", "replace").strip()
        if not tree:
            return None
        require(HEX40.fullmatch(tree) is not None, "cannot read .github/workflows tree", stage="workflows")
        return tree

    cand_tree = workflows_tree(candidate)
    base_tree = workflows_tree(base)
    require(cand_tree == base_tree,
            f"candidate {candidate} carries different .github/workflows files than {base}",
            stage="workflows")
    return {"dispatched_revision": base, "workflows_tree": cand_tree, "workflows_match": True}


def publicly_checked(role, record):
    """Return the part of an input record that must be public-safe: all of it, except the release notes that
    `.agents/upstream-release-input.py` retains verbatim in a latest observation. Construction uses only that
    record's digest, so the notes reach no output."""
    release = record.get("release")
    if (role == "latest_observation" and record.get("schema") == UPSTREAM_OBSERVATION_SCHEMA
            and isinstance(release, dict) and isinstance(release.get("body"), str)):
        return {**record, "release": {key: value for key, value in release.items() if key != "body"}}
    return record


def load_records_from_ref(source_repo, records_ref, records_commit, needed):
    """Load digest-selected JSON records, checked by `publicly_checked`, from `records_commit` under `records_ref`.

    `needed` maps logical role name -> expected 64-hex SHA-256 digest.
    Reads raw Git blobs only (no checkout, no filters, no symlinks).
    """
    env = PUBLISH.checkout_env()
    ref_res = git_run(source_repo, "rev-parse", "--verify", f"{records_ref}^{{commit}}", env=env)
    require(ref_res.returncode == 0,
            f"records ref {LOGICAL_RECORDS_REF} is not available in this checkout",
            stage="records")
    ref_tip = ref_res.stdout.decode("utf-8", "replace").strip()
    require(HEX40.fullmatch(ref_tip) is not None, "records ref does not resolve to a commit ID", stage="records")

    commit_res = git_run(source_repo, "rev-parse", "--verify", f"{records_commit}^{{commit}}", env=env)
    require(commit_res.returncode == 0 and commit_res.stdout.decode("utf-8", "replace").strip() == records_commit,
            f"records commit {records_commit} is not present in this checkout",
            stage="records")
    anc_res = git_run(source_repo, "merge-base", "--is-ancestor", records_commit, ref_tip, env=env)
    require(anc_res.returncode == 0,
            f"records commit {records_commit} is not an ancestor of {LOGICAL_RECORDS_REF}",
            stage="records")

    with tempfile.TemporaryDirectory(prefix="cul-records-git-") as git_home:
        iso_env = BUILDER.isolated_git_env(Path(git_home))
        try:
            entries = BUILDER.tree_listing(source_repo, records_commit, iso_env)
            json_entries = [
                (mode, oid, path) for mode, oid, path in entries
                if mode in ("100644", "100755") and path.endswith(".json")
            ]
            bodies = BUILDER.read_blobs(source_repo, [oid for _, oid, _ in json_entries], iso_env) if json_entries else {}
        except BUILDER.Refusal as error:
            refuse("cannot read records from release-records commit", stage="records", detail=str(error))

    pool = {}
    for _, oid, _ in json_entries:
        body = bodies[oid]
        if len(body) <= MAX_RECEIPT_BYTES:
            pool.setdefault(sha256_bytes(body), body)

    loaded = {}
    for role, digest in needed.items():
        require(digest in pool,
                f"no regular JSON record in records commit {records_commit} has the digest {digest} for {role}",
                stage="records")
        body = pool[digest]
        try:
            parsed = BUILDER.load_json_bytes(body, role)
        except BUILDER.Refusal as error:
            refuse(f"input record {role} is not valid UTF-8 JSON without repeated keys",
                   stage="records", detail=str(error))
        require(isinstance(parsed, dict), f"input record {role} must be a JSON object", stage="records")
        for where, reason in PUBLISH.public_findings(publicly_checked(role, parsed)):
            refuse(f"input record {role} is not public-safe: {reason}", stage="records", detail=where)
        loaded[role] = (body, parsed)
    return loaded


class Preconditions(typing.NamedTuple):
    top: Path
    source_repo: Path
    revision: str
    builder_id: dict
    candidate: str
    full_version: str
    records_commit: str
    source_review_ref: str
    digests: dict
    record_paths: dict
    source_record: dict
    allocation: dict
    workflows: dict


def check_preconditions(args, scratch):
    """Validate procedure cleanliness, dispatch inputs, records, candidate, and publication state."""
    top, revision, builder_id = construct_identity()
    source_repo = Path(args.source_repo).resolve() if args.source_repo else top
    require(source_repo.is_dir(), "source repository directory does not exist", stage="preflight")

    require(isinstance(args.candidate, str) and HEX40.fullmatch(args.candidate) is not None,
            "candidate must be a full 40-hex commit ID", stage="preflight")
    require(valid_real_version(args.full_version),
            "full_version must be a valid non-synthetic release version", stage="preflight")
    version = BUILDER.parse_version(args.full_version)
    full_version = version.group(0)
    require(isinstance(args.records_commit, str) and HEX40.fullmatch(args.records_commit) is not None,
            "records_commit must be a full 40-hex commit ID", stage="preflight")
    for name, value in (
        ("allocation_receipt_sha256", args.allocation_receipt_sha256),
        ("baseline_sha256", args.baseline_sha256),
        ("publication_state_sha256", args.publication_state_sha256),
    ):
        require(isinstance(value, str) and HEX64.fullmatch(value) is not None,
                f"{name} must be a 64-character lowercase SHA-256 digest", stage="preflight")
    latest_sha256 = args.latest_observation_sha256 or None
    if latest_sha256 is not None:
        require(isinstance(latest_sha256, str) and HEX64.fullmatch(latest_sha256) is not None,
                "latest_observation_sha256 must be a 64-character lowercase SHA-256 digest", stage="preflight")
    require(valid_review_ref(args.source_review_ref),
            "source_review_ref must be a public-safe review reference in this repository", stage="preflight")

    workflows = check_candidate_on_main_and_workflows(source_repo, args.candidate, revision)

    needed = {
        "allocation_receipt": args.allocation_receipt_sha256,
        "incorporated_baseline": args.baseline_sha256,
        "publication_state": args.publication_state_sha256,
    }
    if latest_sha256 is not None:
        needed["latest_observation"] = latest_sha256
    loaded = load_records_from_ref(source_repo, args.records_ref, args.records_commit, needed)

    records_dir = Path(scratch) / "records"
    records_dir.mkdir(parents=True, exist_ok=True)
    record_paths = {}
    for role, (body, _) in loaded.items():
        path = records_dir / f"{role}.json"
        path.write_bytes(body)
        record_paths[role] = path

    try:
        source_record = BUILDER.check_candidate(source_repo, args.candidate, full_version)
        checked_baseline = BUILDER.check_baseline(
            record_paths["incorporated_baseline"], args.candidate,
            source_record["divergence_record_sha256"], version)
        require(checked_baseline == args.baseline_sha256,
                "incorporated-baseline digest mismatch", stage="baseline")
        allocation = BUILDER.real_allocation(
            record_paths["allocation_receipt"], version, args.candidate, args.baseline_sha256)
        observed = BUILDER.publication_state(record_paths["publication_state"], full_version)
        require(all(value is None for value in observed.values()),
                f"{BUILDER.tag_for(full_version)} or a release of it already exists; "
                "construction refuses after a tag or draft exists until #69",
                stage="publication_state")
    except BUILDER.Refusal as error:
        refuse("builder preconditions refused the construction inputs", stage="builder_preconditions",
               detail=str(error))

    digests = {
        "allocation_receipt": args.allocation_receipt_sha256,
        "incorporated_baseline": args.baseline_sha256,
        "publication_state": args.publication_state_sha256,
        "latest_observation": latest_sha256,
    }
    return Preconditions(
        top=top,
        source_repo=source_repo,
        revision=revision,
        builder_id=builder_id,
        candidate=args.candidate,
        full_version=full_version,
        records_commit=args.records_commit,
        source_review_ref=args.source_review_ref,
        digests=digests,
        record_paths=record_paths,
        source_record=source_record,
        allocation=allocation,
        workflows=workflows,
    )


# --------------------------------------------------------------------------
# Packing, comparison, and builder/publisher runners


def pack_unit_tar(unit_dir, archive_path):
    """Write a canonical uncompressed tar of plain top-level files (runtime 0755, others 0644)."""
    unit_dir = Path(unit_dir)
    archive_path = Path(archive_path)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    entries = sorted(unit_dir.iterdir(), key=lambda entry: entry.name)
    require_build(bool(entries), "unit directory is empty", stage="pack")
    with tarfile.open(archive_path, "w:") as tar:
        for entry in entries:
            require_build(entry.is_file() and not entry.is_symlink(),
                          "unit directory contains a non-regular entry", stage="pack")
            data = entry.read_bytes()
            info = tarfile.TarInfo(entry.name)
            info.size = len(data)
            info.mode = 0o755 if entry.name == RUNTIME_ASSET else 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tar.addfile(info, io.BytesIO(data))


def compare_unit_dirs(first_dir, second_dir):
    """Verify two construction output directories are byte-for-byte identical with exact 0755/0644 modes."""
    first_dir, second_dir = Path(first_dir), Path(second_dir)
    first_entries = sorted(first_dir.iterdir(), key=lambda entry: entry.name)
    second_entries = sorted(second_dir.iterdir(), key=lambda entry: entry.name)
    for label, entries in (("first", first_entries), ("second", second_entries)):
        require_build(bool(entries), f"{label} build directory is empty", stage="reproduction")
        for entry in entries:
            require_build(entry.is_file() and not entry.is_symlink(),
                          f"{label} build directory contains a non-regular entry", stage="reproduction")
    first_names = [entry.name for entry in first_entries]
    second_names = [entry.name for entry in second_entries]
    require_build(first_names == second_names,
                  "first and second builds produced different file sets", stage="reproduction")

    outputs = {}
    for name in first_names:
        first_path, second_path = first_dir / name, second_dir / name
        expected_mode = 0o755 if name == RUNTIME_ASSET else 0o644
        first_mode = stat.S_IMODE(first_path.stat().st_mode)
        second_mode = stat.S_IMODE(second_path.stat().st_mode)
        require_build(first_mode == expected_mode and second_mode == expected_mode,
                      f"output {name} does not have the expected file mode {expected_mode:04o}",
                      stage="reproduction")
        first_bytes = first_path.read_bytes()
        second_bytes = second_path.read_bytes()
        require_build(first_bytes == second_bytes,
                      f"output {name} differs byte-for-byte between the two builds",
                      stage="reproduction")
        outputs[name] = (f"{expected_mode:04o}", len(first_bytes), sha256_bytes(first_bytes))
    return outputs


def run_build_construct(source_repo, candidate, full_version, baseline_path, allocation_path,
                        pub_state_path, latest_path, output_dir):
    """Invoke build.py construct in a subprocess, capturing stdout/stderr so host paths stay out of logs."""
    cmd = [
        sys.executable, str(CONSTRUCT_DIR / "build.py"), "construct",
        "--source-repo", str(source_repo),
        "--candidate", candidate,
        "--full-version", full_version,
        "--baseline", str(baseline_path),
        "--allocation-receipt", str(allocation_path),
        "--publication-state", str(pub_state_path),
        "--output", str(output_dir),
    ]
    if latest_path is not None:
        cmd += ["--latest-observation", str(latest_path)]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        fail(f"build.py construct failed (exit {result.returncode})", stage="build",
             detail=result.stderr.decode("utf-8", "replace").strip())


def run_builder_validate(manifest_path, output_dir, pub_state_path):
    """Invoke build.py validate --outputs --publication-state and return its parsed JSON report."""
    cmd = [
        sys.executable, str(CONSTRUCT_DIR / "build.py"), "validate",
        str(manifest_path),
        "--outputs", str(output_dir),
        "--publication-state", str(pub_state_path),
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        fail(f"build.py validate failed (exit {result.returncode})", stage="builder_validate",
             detail=result.stderr.decode("utf-8", "replace").strip())
    try:
        report = BUILDER.load_json_bytes(result.stdout, "build.py validate output")
    except BUILDER.Refusal as error:
        fail("build.py validate produced unreadable output", stage="builder_validate", detail=str(error))
    require_build(
        isinstance(report, dict)
        and report.get("status") == "valid"
        and report.get("outputs_verified") is True
        and report.get("publication_state_checked") is True,
        "build.py validate did not confirm valid outputs and publication state",
        stage="builder_validate",
    )
    return report


def run_publisher_check(unit_archive, manifest_sha256, receipt_path):
    """Invoke publish.py check --operation stage offline to self-check the unit tar and receipt."""
    cmd = [
        sys.executable, str(CONSTRUCT_DIR / "publish.py"), "check",
        "--operation", "stage",
        "--unit-archive", str(unit_archive),
        "--manifest-sha256", manifest_sha256,
        "--receipt", str(receipt_path),
    ]
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode != 0:
        fail(f"publish.py check --operation stage failed (exit {result.returncode})",
             stage="publisher_check",
             detail=result.stderr.decode("utf-8", "replace").strip())
    try:
        report = BUILDER.load_json_bytes(result.stdout, "publish.py check output")
    except BUILDER.Refusal as error:
        fail("publish.py check produced unreadable output", stage="publisher_check", detail=str(error))
    require_build(
        isinstance(report, dict)
        and report.get("status") == "valid"
        and report.get("operation") == "stage"
        and report.get("manifest_sha256") == manifest_sha256,
        "publish.py check did not confirm valid stage preconditions",
        stage="publisher_check",
    )
    return report


# Indirections for unit tests.
RUN_BUILD_CONSTRUCT = run_build_construct
RUN_PUBLISHER_CHECK = run_publisher_check


# --------------------------------------------------------------------------
# Subcommands: preflight, build, verify


def require_new_directory(path, option):
    """Refuse an output directory that holds anything: a stopped run would leave an earlier run's files there."""
    path = Path(path)
    require(not os.path.lexists(path) or (path.is_dir() and not any(path.iterdir())),
            f"{option} must name a new or empty directory", stage="output", detail=str(path))


def require_new_file(path, option):
    require(not os.path.lexists(Path(path)), f"{option} must name a new file", stage="output", detail=str(path))


def cmd_preflight(args):
    with tempfile.TemporaryDirectory(prefix="cul-construct-preflight-") as scratch:
        pre = check_preconditions(args, scratch)
    summary = {
        "status": "preflight-passed",
        "repository": REPOSITORY,
        "procedure_revision": pre.revision,
        "candidate_commit": pre.candidate,
        "full_version": pre.full_version,
        "routes": sorted(pre.allocation["routes"]),
        "records_commit": pre.records_commit,
        "source_review_ref": pre.source_review_ref,
        "workflows_match": pre.workflows["workflows_match"],
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def cmd_build(args):
    require_new_directory(args.output_dir, "--output-dir")
    out_dir = Path(args.output_dir).resolve()
    with tempfile.TemporaryDirectory(prefix="cul-construct-build-") as scratch:
        scratch_path = Path(scratch)
        pre = check_preconditions(args, scratch_path)
        first_dir = scratch_path / "first"
        second_dir = scratch_path / "second"
        first_dir.mkdir()
        second_dir.mkdir()
        latest_path = pre.record_paths.get("latest_observation")
        for target_dir in (first_dir, second_dir):
            RUN_BUILD_CONSTRUCT(
                pre.source_repo, pre.candidate, pre.full_version,
                pre.record_paths["incorporated_baseline"],
                pre.record_paths["allocation_receipt"],
                pre.record_paths["publication_state"],
                latest_path, target_dir,
            )
        outputs = compare_unit_dirs(first_dir, second_dir)
        manifest_bytes = (first_dir / "release-manifest.json").read_bytes()
        manifest_sha256 = sha256_bytes(manifest_bytes)
        manifest = BUILDER.load_json_bytes(manifest_bytes, "release manifest")
        staging_out = scratch_path / "packed"
        staging_out.mkdir()
        pack_unit_tar(first_dir, staging_out / BUILD_ARCHIVE_NAMES[0])
        pack_unit_tar(second_dir, staging_out / BUILD_ARCHIVE_NAMES[1])
        out_dir.mkdir(parents=True, exist_ok=True)
        for archive_name in BUILD_ARCHIVE_NAMES:
            shutil.copyfile(staging_out / archive_name, out_dir / archive_name)

    summary = {
        "status": "built",
        "repository": REPOSITORY,
        "procedure_revision": pre.revision,
        "candidate_commit": pre.candidate,
        "full_version": pre.full_version,
        "manifest_sha256": manifest_sha256,
        "runtime_sha256": manifest["runtime"]["sha256"],
        "catalog_commit": manifest["catalog"]["commit"],
        "runs": 2,
        "file_count": len(outputs),
        "byte_equal": True,
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def build_input_evidence(pre):
    entries = [
        {"role": "allocation_receipt", "source_commit": pre.records_commit,
         "sha256": pre.digests["allocation_receipt"]},
        {"role": "incorporated_baseline", "source_commit": pre.records_commit,
         "sha256": pre.digests["incorporated_baseline"]},
    ]
    if pre.digests["latest_observation"] is not None:
        entries.append({"role": "latest_observation", "source_commit": pre.records_commit,
                        "sha256": pre.digests["latest_observation"]})
    entries.append({"role": "publication_state", "source_commit": pre.records_commit,
                    "sha256": pre.digests["publication_state"]})
    return entries


def check_manifest_matches_preconditions(manifest, pre, first_dir, second_dir, outputs):
    """Cross-check the validated manifest against dispatch inputs and committed builder and source identities; see docs/agents/release-unit.md (Construction workflow and receipt)."""
    require_build(manifest["repository"] == REPOSITORY, "manifest names another repository", stage="manifest_binding")
    require_build(manifest["procedure_revision"] == pre.revision
                  and manifest["build"]["builder_revision"] == pre.revision,
                  "manifest builder or procedure revision differs from checkout revision", stage="manifest_binding")
    require_build(manifest["candidate_commit"] == pre.candidate,
                  "manifest binds another candidate commit", stage="manifest_binding")
    require_build(manifest["allocation"]["synthetic"] is False,
                  "manifest is synthetic", stage="manifest_binding")
    require_build(manifest["allocation"]["full_version"] == pre.full_version,
                  "manifest binds another full version", stage="manifest_binding")
    require_build(manifest["allocation"]["allocation_receipt_sha256"] == pre.digests["allocation_receipt"],
                  "manifest binds another allocation receipt", stage="manifest_binding")
    require_build(manifest["allocation"]["inventory_sha256"] == pre.allocation["inventory_sha256"],
                  "manifest binds another allocation inventory", stage="manifest_binding")
    require_build(manifest["allocation"]["routes"] == pre.allocation["routes"],
                  "manifest routes differ from the allocation receipt", stage="manifest_binding")
    require_build(manifest["incorporated_baseline_sha256"] == pre.digests["incorporated_baseline"],
                  "manifest binds another incorporated baseline", stage="manifest_binding")
    require_build(manifest["latest_observation_sha256"] == pre.digests["latest_observation"],
                  "manifest binds another latest observation", stage="manifest_binding")
    require_build(manifest["divergence_record_sha256"] == pre.source_record["divergence_record_sha256"],
                  "manifest divergence record differs from candidate", stage="manifest_binding")
    locked = manifest["build"]["locked_inputs"]
    require_build(locked["source_tree"] == pre.source_record["tree"],
                  "manifest source_tree differs from candidate", stage="manifest_binding")
    require_build(locked["cargo_lock_sha256"] == pre.source_record["cargo_lock_sha256"],
                  "manifest cargo_lock_sha256 differs from candidate", stage="manifest_binding")
    require_build(locked["construction_inputs_sha256"] == pre.builder_id["inputs_sha256"],
                  "manifest construction_inputs_sha256 differs from committed inputs.json", stage="manifest_binding")
    require_build(locked["launcher_template_sha256"] == pre.builder_id["launcher_template_sha256"],
                  "manifest launcher_template_sha256 differs from committed launcher.sh", stage="manifest_binding")
    require_build(all(manifest["publication"][key] is None for key in PUBLICATION_IDENTITIES),
                  "manifest binds non-null publication identities before staging", stage="manifest_binding")
    try:
        PUBLISH.declared_routes(manifest)
        PUBLISH.verify_unit_entries(manifest, first_dir)
        PUBLISH.verify_unit_entries(manifest, second_dir)
    except PUBLISH.Stop as stop:
        fail(f"publisher unit-entry check failed: {stop}", stage="manifest_binding", detail=stop.detail)
    expected_count = len(manifest["assets"]) + 3  # declared assets + catalog bundle + manifest + manifest.sha256
    require_build(len(outputs) == expected_count,
                  f"unit output count {len(outputs)} differs from declared count {expected_count}",
                  stage="manifest_binding")


def build_pass_observations(manifest, outputs, pre):
    """Build the public-safe observations object for a passing construction receipt.

    Omits raw manifest values that fail `public_findings` (elf_interpreter,
    CARGO_ENCODED_RUSTFLAGS, CARGO_HOME remap string, CATALOG_EMAIL, and host paths).
    """
    toolchain = manifest["build"]["toolchain"]
    host_tools = manifest["build"]["reproduction"]["host_tools"]
    runtime_inputs = manifest["build"]["runtime_inputs"]
    packages_obs = {}
    launcher_sha256 = None
    pin_sha256 = None
    for role, pkg in sorted(manifest["packages"].items()):
        launcher_sha256 = pkg["launcher_sha256"]
        pin_sha256 = pkg["pin_sha256"]
        packages_obs[role] = {
            "asset": pkg["asset"],
            "sha256": pkg["sha256"],
            "entry_count": len(pkg["inventory"]),
            "file_count": sum(1 for entry in pkg["inventory"] if entry["type"] == "file"),
            "directory_count": sum(1 for entry in pkg["inventory"] if entry["type"] == "directory"),
            "modes": sorted({entry["mode"] for entry in pkg["inventory"]}),
            "executables": list(pkg["executables"]),
            "launcher_sha256": pkg["launcher_sha256"],
            "pin_sha256": pkg["pin_sha256"],
        }
    return {
        "source_and_build": {
            "candidate_commit": manifest["candidate_commit"],
            "source_tree": manifest["build"]["locked_inputs"]["source_tree"],
            "cargo_lock_sha256": manifest["build"]["locked_inputs"]["cargo_lock_sha256"],
            "divergence_record_sha256": manifest["divergence_record_sha256"],
            "incorporated_baseline_sha256": manifest["incorporated_baseline_sha256"],
            "latest_observation_sha256": manifest["latest_observation_sha256"],
            "builder_revision": manifest["build"]["builder_revision"],
            "construction_inputs_sha256": manifest["build"]["locked_inputs"]["construction_inputs_sha256"],
            "launcher_template_sha256": manifest["build"]["locked_inputs"]["launcher_template_sha256"],
            "toolchain": {
                "channel": toolchain["channel"],
                "rustc": toolchain["rustc"],
                "rustc_commit": toolchain["rustc_commit"],
                "llvm": toolchain["llvm"],
                "cargo": toolchain["cargo"],
                "cargo_commit": toolchain["cargo_commit"],
                "host": toolchain["host"],
                "target": toolchain["target"],
            },
            "host_tools": {
                "cc": {"version": host_tools["cc"]["version"], "sha256": host_tools["cc"]["sha256"]},
                "ld": {"version": host_tools["ld"]["version"], "sha256": host_tools["ld"]["sha256"]},
            },
            "runtime_inputs": {
                "needed_libraries": list(runtime_inputs["needed_libraries"]),
                "minimum_glibc": runtime_inputs["minimum_glibc"],
            },
        },
        "reproduction": {
            "runs": 2,
            "file_count": len(outputs),
            "equal_file_sets": True,
            "byte_equal": True,
            "outputs": {
                name: {"mode": mode, "size": size, "sha256": digest}
                for name, (mode, size, digest) in sorted(outputs.items())
            },
        },
        "runtime": {
            "name": manifest["runtime"]["name"],
            "reported_version": manifest["runtime"]["reported_version"],
            "size": manifest["runtime"]["size"],
            "sha256": manifest["runtime"]["sha256"],
        },
        "packages": packages_obs,
        "pins": {
            "verified_by": "build.py validate --outputs",
            "launcher_sha256": launcher_sha256,
            "pin_sha256": pin_sha256,
            "runtime_sha256": manifest["runtime"]["sha256"],
        },
        "validation": {
            "builder_validate": "pass",
            "runs_validated": 2,
            "outputs_verified": True,
            "publication_state_checked": True,
            "publication_state_source": "supplied_record",
            "manifest_sha256_file_matched": True,
            "publisher_offline_check": "pass",
        },
        "review": {
            "source_review_ref": pre.source_review_ref,
            "post_build_manifest_review": "pending_before_stage",
        },
    }


def make_receipt(*, status, manifest_sha256, procedure_revision, args, evidence,
                 prerequisite_receipts, identities, observations, next_action, redact_values=False):
    record = {
        "schema": RECEIPT_SCHEMA,
        "kind": "construction",
        "status": status,
        "manifest_sha256": manifest_sha256,
        "procedure_revision": procedure_revision or "unknown",
        "invocation": {
            "operation": "construct",
            "repository": REPOSITORY,
            "workflow": workflow_invocation(),
            "dispatch": dispatch_invocation(args),
        },
        "observed_at": now(),
        "evidence": evidence,
        "prerequisite_receipts": prerequisite_receipts,
        "identities": identities,
        "observations": observations,
        "limitations": list(CONSTRUCTION_LIMITATIONS),
        "next_action": next_action,
    }
    return PUBLISH.redact(record) if redact_values else record


def write_receipt_file(path, raw_bytes):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw_bytes)


def cmd_verify(args):
    procedure_revision = "unknown"
    manifest_sha256 = None
    evidence = []
    prerequisite_receipts = []
    identities = {"repository": REPOSITORY}
    status = "fail"
    next_action = FAILED_NEXT_ACTION
    message = None
    detail = None
    stage = "verify"
    final_receipt = None
    final_receipt_bytes = None

    with tempfile.TemporaryDirectory(prefix="cul-construct-verify-") as scratch:
        scratch_path = Path(scratch)
        try:
            if args.artifact_dir:
                require_new_directory(args.artifact_dir, "--artifact-dir")
            if args.unit_out:
                require_new_file(args.unit_out, "--unit-out")
            pre = check_preconditions(args, scratch_path)
            procedure_revision = pre.revision
            evidence = build_input_evidence(pre)
            prerequisite_receipts = [{
                "kind": "allocation",
                "status": "pass",
                "sha256": pre.digests["allocation_receipt"],
                "full_version": pre.full_version,
                "candidate_commit": pre.candidate,
                "inventory_sha256": pre.allocation["inventory_sha256"],
            }]
            identities = {
                "repository": REPOSITORY,
                "full_version": pre.full_version,
                "candidate_commit": pre.candidate,
                "tag_ref": f"refs/tags/{BUILDER.tag_for(pre.full_version)}",
                "routes": sorted(pre.allocation["routes"]),
            }

            build_dir = Path(args.build_dir).resolve()
            require_build(build_dir.is_dir(), "build artifact directory does not exist", stage="build_artifact")
            found_entries = sorted(build_dir.iterdir(), key=lambda entry: entry.name)
            require_build(
                [entry.name for entry in found_entries] == list(BUILD_ARCHIVE_NAMES)
                and all(entry.is_file() and not entry.is_symlink() for entry in found_entries),
                "build artifact must hold exactly first-unit.tar and second-unit.tar as regular files",
                stage="build_artifact",
            )

            first_dir = scratch_path / "first"
            second_dir = scratch_path / "second"
            first_dir.mkdir()
            second_dir.mkdir()
            try:
                PUBLISH.extract_unit(build_dir / BUILD_ARCHIVE_NAMES[0], first_dir)
                PUBLISH.extract_unit(build_dir / BUILD_ARCHIVE_NAMES[1], second_dir)
            except PUBLISH.Stop as stop:
                fail(f"build archive extraction refused: {stop}", stage="extract", detail=stop.detail)

            outputs = compare_unit_dirs(first_dir, second_dir)
            require_build("release-manifest.json" in outputs and "release-manifest.json.sha256" in outputs,
                          "build outputs lack release-manifest.json or release-manifest.json.sha256",
                          stage="manifest")

            manifest_bytes = (first_dir / "release-manifest.json").read_bytes()
            manifest_sha256 = outputs["release-manifest.json"][2]

            sha_file_text = (first_dir / "release-manifest.json.sha256").read_bytes()
            expected_sha_line = f"{manifest_sha256}  release-manifest.json\n".encode("utf-8")
            require_build(sha_file_text == expected_sha_line,
                          "release-manifest.json.sha256 disagrees with release-manifest.json",
                          stage="manifest")

            try:
                manifest = BUILDER.load_json_bytes(manifest_bytes, "release manifest")
            except BUILDER.Refusal as error:
                fail("release manifest is not valid UTF-8 JSON", stage="manifest", detail=str(error))

            pub_state_file = pre.record_paths["publication_state"]
            for target_dir in (first_dir, second_dir):
                report = run_builder_validate(target_dir / "release-manifest.json", target_dir, pub_state_file)
                require_build(report.get("manifest_sha256") == manifest_sha256,
                              "build.py validate reported another manifest_sha256", stage="builder_validate")

            check_manifest_matches_preconditions(manifest, pre, first_dir, second_dir, outputs)

            bundle_name = BUILDER.catalog_bundle_name(pre.full_version)
            require_build(bundle_name in outputs, "missing catalog bundle output", stage="manifest_binding")
            evidence.extend([
                {"role": "build_manifest", "name": "release-manifest.json", "sha256": manifest_sha256},
                {"role": "catalog_bundle", "name": bundle_name, "sha256": outputs[bundle_name][2]},
            ])
            identities = {
                "repository": manifest["repository"],
                "full_version": manifest["allocation"]["full_version"],
                "candidate_commit": manifest["candidate_commit"],
                "runtime_sha256": manifest["runtime"]["sha256"],
                "catalog_commit": manifest["catalog"]["commit"],
                "tag_ref": manifest["publication"]["tag_ref"],
                "routes": sorted(manifest["allocation"]["routes"]),
                "assets": [
                    {"name": a["name"], "role": a["role"], "size": a["size"], "sha256": a["sha256"]}
                    for a in manifest["assets"]
                ],
            }

            candidate_tar = scratch_path / UNIT_ARCHIVE_NAME
            pack_unit_tar(first_dir, candidate_tar)

            observations = build_pass_observations(manifest, outputs, pre)
            candidate_receipt = make_receipt(
                status="pass",
                manifest_sha256=manifest_sha256,
                procedure_revision=procedure_revision,
                args=args,
                evidence=evidence,
                prerequisite_receipts=prerequisite_receipts,
                identities=identities,
                observations=observations,
                next_action=PASS_NEXT_ACTION,
                redact_values=False,
            )
            findings = list(PUBLISH.public_findings(candidate_receipt))
            if findings:
                where, reason = findings[0]
                fail(f"produced construction receipt failed public-safety check: {reason}",
                     stage="public_safety", detail=where)
            candidate_bytes = canonical_json_bytes(candidate_receipt)
            require_build(len(candidate_bytes) <= MAX_RECEIPT_BYTES,
                          f"construction receipt exceeds {MAX_RECEIPT_BYTES} bytes",
                          stage="receipt_size")

            candidate_receipt_path = scratch_path / RECEIPT_FILE_NAME
            candidate_receipt_path.write_bytes(candidate_bytes)
            RUN_PUBLISHER_CHECK(candidate_tar, manifest_sha256, candidate_receipt_path)

            if args.unit_out:
                unit_out = Path(args.unit_out)
                unit_out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(candidate_tar, unit_out)
            if args.receipt_out:
                write_receipt_file(args.receipt_out, candidate_bytes)
            if args.artifact_dir:
                artifact_dir = Path(args.artifact_dir)
                artifact_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(candidate_tar, artifact_dir / UNIT_ARCHIVE_NAME)
                (artifact_dir / RECEIPT_FILE_NAME).write_bytes(candidate_bytes)

            status = "pass"
            final_receipt = candidate_receipt
            final_receipt_bytes = candidate_bytes
        except Refusal as error:
            status = "refused"
            stage = error.stage
            message = str(error)
            detail = error.detail
            next_action = REFUSED_NEXT_ACTION
        except BuildFailure as error:
            status = "fail"
            stage = error.stage
            message = str(error)
            detail = error.detail
            next_action = FAILED_NEXT_ACTION
        except Exception as error:
            status = "fail"
            stage = "unexpected"
            message = f"construction verification stopped on an unexpected {type(error).__name__}"
            detail = str(error)
            next_action = FAILED_NEXT_ACTION

    if status != "pass":
        final_receipt = make_receipt(
            status=status,
            manifest_sha256=manifest_sha256,
            procedure_revision=procedure_revision,
            args=args,
            evidence=evidence,
            prerequisite_receipts=prerequisite_receipts,
            identities=identities,
            observations={"stage": stage, "result": message or status},
            next_action=next_action,
            redact_values=True,
        )
        final_receipt_bytes = canonical_json_bytes(final_receipt)
        if args.receipt_out:
            write_receipt_file(args.receipt_out, final_receipt_bytes)

    assert final_receipt is not None and final_receipt_bytes is not None
    summary = {
        "status": final_receipt["status"],
        "kind": final_receipt["kind"],
        "manifest_sha256": final_receipt["manifest_sha256"],
        "receipt_sha256": sha256_bytes(final_receipt_bytes),
        "procedure_revision": final_receipt["procedure_revision"],
        "identities": final_receipt["identities"],
        "next_action": final_receipt["next_action"],
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    if status != "pass":
        result_text = final_receipt["observations"].get("result", status)
        print(f"fork-release construct: {status}: {result_text}", file=sys.stderr)
        if detail and not in_actions():
            print(detail, file=sys.stderr)
    return EXIT[status]


# --------------------------------------------------------------------------
# CLI


def add_dispatch_arguments(parser):
    parser.add_argument("--source-repo", help="repository checkout (defaults to this checkout)")
    parser.add_argument("--candidate", required=True, help="full 40-hex candidate commit on main")
    parser.add_argument("--full-version", required=True, help="allocated non-synthetic full version")
    parser.add_argument("--records-ref", default=DEFAULT_RECORDS_REF,
                        help=f"Git ref holding release-records (default: {DEFAULT_RECORDS_REF})")
    parser.add_argument("--records-commit", required=True,
                        help="full 40-hex commit on release-records holding the input records")
    parser.add_argument("--allocation-receipt-sha256", required=True,
                        help="SHA-256 digest of the passing allocation receipt in records-commit")
    parser.add_argument("--baseline-sha256", required=True,
                        help="SHA-256 digest of the incorporated-baseline record in records-commit")
    parser.add_argument("--publication-state-sha256", required=True,
                        help="SHA-256 digest of the passing publication-state record in records-commit")
    parser.add_argument("--latest-observation-sha256",
                        help="optional SHA-256 digest of a retained latest-observation record in records-commit")
    parser.add_argument("--source-review-ref", required=True,
                        help="public-safe pre-build source review reference in this repository")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    pre = commands.add_parser("preflight", help="validate dispatch inputs, candidate, and release-records inputs")
    add_dispatch_arguments(pre)

    bld = commands.add_parser("build", help="construct twice, check byte parity, and pack build archives")
    add_dispatch_arguments(bld)
    bld.add_argument("--output-dir", required=True, help="new or empty directory to receive first-unit.tar and second-unit.tar")

    ver = commands.add_parser("verify", help="verify build archives on a clean VM and emit receipt and release-unit.tar")
    add_dispatch_arguments(ver)
    ver.add_argument("--build-dir", required=True, help="directory holding first-unit.tar and second-unit.tar")
    ver.add_argument("--unit-out", help="new path to write verified uncompressed release-unit.tar (pass only)")
    ver.add_argument("--receipt-out", help="path to write construction-receipt.json (pass, fail, or refused); replaces an earlier one")
    ver.add_argument("--artifact-dir", help="new or empty directory to receive release-unit.tar and construction-receipt.json (pass only)")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "verify":
        return cmd_verify(args)
    try:
        return cmd_preflight(args) if args.command == "preflight" else cmd_build(args)
    except Refusal as error:
        print(f"fork-release construct: refused: {error}", file=sys.stderr)
        if error.detail and not in_actions():
            print(error.detail, file=sys.stderr)
        return EXIT["refused"]
    except BuildFailure as error:
        print(f"fork-release construct: fail: {error}", file=sys.stderr)
        if error.detail and not in_actions():
            print(error.detail, file=sys.stderr)
        return EXIT["fail"]
    except Exception as error:
        print(f"fork-release construct: fail: an unexpected {type(error).__name__}", file=sys.stderr)
        if not in_actions():
            print(str(error), file=sys.stderr)
        return EXIT["fail"]


if __name__ == "__main__":
    sys.exit(main())
