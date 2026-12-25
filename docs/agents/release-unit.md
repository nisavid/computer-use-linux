# Release-unit interfaces

Use this reference with `release-preparation.md` when a builder, publisher, or
qualification consumer exchanges a release unit. These v1 interfaces bind the
selected KDE Wayland x86_64 profile. Builders, validators, and publishers must
enforce the relevant fields and observations before effects.

## Records and validation

Retain UTF-8 JSON bytes and their external lowercase SHA-256 digests. Use
schema identifiers `computer-use-linux/incorporated-baseline/v1`,
`computer-use-linux/release-manifest/v1`, and
`computer-use-linux/release-receipt/v1` respectively. Reject missing fields,
wrong types, unsupported schemas, unresolved identities, duplicate JSON keys,
duplicate asset names or normalized inventory paths, unsafe paths, and
contradictory bindings before an effect. Retain full immutable Git object IDs;
never substitute an unverified branch name. Cross-check every version, source,
runtime digest, asset, destination, and prerequisite receipt.

The known-baseline verifier produces:

- `upstream_repository`, `version`, and `release`: positive numeric `id`,
  stable `tag`, `draft: false`, `prerelease: false`, `published_at`, and
  `body_sha256`.
- `source`: `tag_ref`, `tag_object`, `tag_object_type`, peeled `commit`,
  `cargo_version`, and `cargo_sha256`.
- `verification`: `verifier_revision`, observation/evidence references and
  SHA-256 digests, commands and statuses, and the matching first/second
  release/ref observations.
- `incorporation`: `candidate_commit`, accepted `integration_commit`,
  ancestry evidence, `divergence_record_sha256`, and separately identified
  selected later upstream patches. Missing stable release/tag verification
  yields a refusal, never a completed baseline record.

The release manifest contains these required fields:

- `schema`, `repository: "nisavid/computer-use-linux"`,
  `procedure_revision`, `candidate_commit`, and
  `divergence_record_sha256`.
- `incorporated_baseline_sha256`; `latest_observation_sha256` is a digest or
  explicit null and has comparison-only meaning.
- `allocation`: `numeric_version`, `full_version`,
  `inventory_sha256`, `allocation_receipt_sha256`, and per-route effective
  identity rules/results in `routes` (declaring either `{"catalog"}` or
  `{"account_zip", "catalog"}`). A synthetic manifest uses an explicit
  `synthetic: true` and null allocation receipt, and is ineligible for publishing.
  A real manifest uses `synthetic: false` and a verified allocation receipt.
- `build`: `builder_revision`, `toolchain`, `locked_inputs` with immutable
  identities/digests, `runtime_inputs`, and reproduction inputs.
- `profile`: `architecture: "x86_64"`, `session: "wayland"`,
  `compositor: "KDE KWin"`, and supported claims/limits.
- `runtime`: binary name, actual reported full version, size, SHA-256, and
  immutable fork release-asset repository/tag/name/download identity.
- `assets`: complete expected published asset list with unique names, roles,
  sizes, and SHA-256 digests. Roles cover `runtime` and each route declared in
  `allocation.routes` (`catalog`, and `account_zip` when declared). The manifest
  itself is bound by its external digest and is excluded from its own hashed
  asset list.
- `packages`: one entry per route declared in `allocation.routes` (`catalog`,
  and `account_zip` when declared), each with package SHA-256,
  full version, launcher SHA-256, shared runtime SHA-256, bundled pin SHA-256,
  and complete inventory entries (`path`, `type`, `mode`, `size`,
  `sha256`). For directories, size and digest are explicit null. Declare archive
  roots, ordering, timestamps, permissions, and allowed entry types as construction
  inputs; define any link target and its treatment explicitly and reject unlisted
  entries and escaping paths/links. Inventory modes distinguish executable launchers.
- `catalog`: repository, immutable commit, catalog path/tree identity, and
  `stable_ref: "refs/heads/latest-stable"`.
- `publication`: `tag_ref: "refs/tags/v<full_version>"` expanded with the
  allocated full version, expected source commit, exact
  tag object/type when it exists, expected release ID or explicit null before
  creation, and destination repository. Bind creation results and each
  operation's observed preimages in receipts; do not rewrite the manifest
  after exposure. Promotion retains its observed stable-ref preimage or
  explicit null when absent in the operation record.

Keep the manifest outside the archives/catalog content it hashes; no object
contains its own digest or its containing Git commit's ID. Bind the final
catalog commit in the external manifest after construction. Exposed manifest
changes require reconciliation under the same changed-content rule as other
exposed bytes.

A receipt contains `schema`, `kind`, `status` (pass, fail, refused, or
unknown), `manifest_sha256`, `procedure_revision`, `invocation`,
`observed_at`, `evidence` references/digests, `prerequisite_receipts`,
`identities`, `observations`, `limitations`, and `next_action`.
An allocation receipt precedes the manifest: it instead binds candidate,
baseline/inventory digests, numeric/full version, destinations, and reservation
result; its `manifest_sha256` is null. It gains no retroactive authority from
a later manifest. Evidence location and access controls must let the relevant
consumer verify it. Keep private account identifiers and observations in
restricted receipts, outside public manifests/packages; include no credentials.
A receipt that a workflow reads or writes is public and must be public-safe
(see Publisher, Public-safe records); a restricted receipt needs a channel
other than workflow inputs, logs, and artifacts.

## Required receipt observations

| Kind | Required observations |
| --- | --- |
| allocation | Complete inventory and preimage, chosen identity/reason, serialization, recheck, reservation or allocation result, unchanged-retry binding. |
| construction | Source/build identities, equivalent frozen-input reproduction, runtime reported version and digest, declared package inventories/permissions, independently bundled pins, review and validation evidence. |
| native | Runtime digest (`observations.runtime_sha256`, equal to the manifest's `runtime.sha256`), claimed behavior matrix, actual compositor/portal/toolkit/layout/targets/backend, isolated target/decoy and independent effect observations, retained failures and cleanup. |
| draft | Release ID and draft state, exact tag/source and complete asset provider identities/digests, authenticated retrieval, construction prerequisite. |
| route | Route/client and stored full version, package/materialized inventory, launcher/downloaded runtime digest, discovery, actual execution, changed-version update and prior version, draft overrides/limits, immutable remote transport where applicable. |
| publication | Existing release ID, public state, unchanged tag/assets/manifest, GitHub latest disabled, draft/native/route prerequisites and observed result. |
| public-download | Ordinary launcher path with fresh caches and no override, anonymous public asset retrieval/digest, executed runtime, each declared route's relevant results. |
| promotion | Required passing receipts, authorized and observed stable-ref preimage, the promotion commit (the catalog tree on that preimage), fast-forward result and final ref, tree, and parent readback. |
| recovery | Original operation and uncertain/partial result, observed provider/ref/account identities, intended-versus-observed classification, remaining missing steps, current authority. |

Of the receipts that other producers supply, `.agents/fork-release/construct.py`
produces the construction receipt (see Construction workflow and receipt below),
and the native receipt sets its runtime digest (`observations.runtime_sha256`).
The field names for the native, route, and public-download receipts' other
observations remain with their producers (#106). The publisher's own draft,
publication, and promotion receipts use the fields documented under Publisher.
The publisher's shared offline check refuses a construction, native, route, or
public-download receipt whose `observations` object is empty, and a native
receipt whose `observations.runtime_sha256` is missing, is not 64 lowercase hex
characters, or differs from the manifest's `runtime.sha256`. Its messages are
fixed and never repeat the receipt's values.

Keep construction, reproduction, review, and qualification receipt digests outside
this immutable manifest. Receipts reference the manifest, so the manifest cannot
also hash those receipts. Allocation is the pre-manifest exception defined above.

A stage passes only when all required observations exist for the same frozen
release unit and relevant dependencies. A changed source, asset, input, or
procedure invalidates affected evidence. A constructed service, local copied
client state, authenticated draft download, and anonymous remote install each
establish their observed scope; none substitutes for another.

## Builder

`.agents/fork-release/build.py` constructs and validates release units for this
profile. `inputs.json` pins the Rust toolchain, target, and profile claims;
`launcher.sh` is the package launcher template. The builder needs Python 3.11 or
newer with `os.path.ALLOW_MISSING` (3.11.13, 3.12.11, 3.13.4, 3.14, or a
distribution backport), Git, rustup with the pinned toolchain, a C toolchain,
and `readelf`. `construct` builds candidate code and runs the runtime it builds
with the invoking account's authority, so run it only on reviewed source. It
refuses a candidate link that resolves outside the exported tree, so the build
cannot read a host file through one; that check is not confinement. See
Construction workflow and receipt below for the hosted construction trust
boundary (#76). `construct` exports the candidate under its temporary directory
(`TMPDIR`, or else Python's default temporary directory), so keep that on a
filesystem or directory that neither folds case nor normalizes names. The
builder does not detect one that does. On it, distinct candidate directories can
merge into one, and a hostile candidate can make the export create files,
directories, and links through one of the candidate's own links, possibly
outside the export, before `construct` refuses.

```sh
python3 .agents/fork-release/build.py construct --candidate <commit> \
  --full-version <full-version> --baseline <incorporated-baseline.json> \
  --synthetic --output <empty-directory>
python3 .agents/fork-release/build.py validate <directory>/release-manifest.json \
  --outputs <directory>
```

A real construction passes `--allocation-receipt <receipt.json>` and
`--publication-state <record.json>` instead of `--synthetic`;
`--latest-observation <record.json>` adds the comparison-only digest of that
file, which `construct` reads but does not parse.
`construct` builds from the committed builder only. It refuses with exit status
2 before writing a manifest when an input record cannot be read (or, for the
baseline, allocation receipt, and publication-state record, parsed), the
builder files differ from its revision, `Cargo.toml`, `Cargo.lock`, or
`package.json` disagrees with the full version, the candidate's plugin source,
`LICENSE`, `THIRD_PARTY_LICENSES/atspi-MIT.txt`, or marketplace is not a regular
file or breaks the package-content policy below, the candidate holds or cites a
third-party notice that the packages do not carry, the candidate tree lists
two files or links at one path, places an entry beneath another entry or
a link, or holds an entry the export cannot write, a candidate link has
an empty or NUL-bearing target, cannot be resolved (for example a loop,
a file used as a directory, or a name too long to examine), or resolves
outside the exported tree, the baseline binds another candidate, divergence
digest, or version line, a real allocation receipt does not match the
construction or its destinations, a real construction's publication-state
record does not show that neither the version's tag nor any release of
it exists, or the runtime does not answer MCP `initialize` (request ID 1)
with a result reporting the full version. Every refusal in that list
except the last comes before the build. Python 3.11 and 3.12 do not check that
a regular file in a link's target is a directory; they fail on one only when
they look up a name beneath it. So on those versions, a link that uses a regular
file as a directory without naming anything beneath it (such as `LICENSE/..`,
`LICENSE/.`, or `LICENSE/`) is not refused as a file used as a directory. Unless
it resolves outside the exported tree or cannot be resolved for another reason,
it exports as a broken link, as a dangling link does, and nothing can be read
through it. `construct` validates the manifest and every output, then writes
`release-manifest.json` and its `.sha256` file.

`git fsck` rejects a tree that holds more than one directory entry with the same
name, but `construct` does not refuse a tree for that reason. If `construct`
exports such a tree, the export merges those entries into one directory that
holds the contents of all of them. The builder does not support such trees: on
one, the checks and the export can read different entries of the same name, and
a lookup by path can fail and refuse. `construct` still packages only candidate
bytes that the package-content policy checked before the build.

`construct` (on the candidate, before it builds, and on its outputs) and
`validate --outputs` enforce one closed package-content policy, so a package can
start nothing but its bundled launcher. Paths are relative to the plugin root:
the account ZIP's root and the catalog's `plugins/computer-use-linux/`.

- **Files.** Only `.claude-plugin/plugin.json`, `.codex-plugin/plugin.json`,
  `codex-mcp.json`, `bin/computer-use-linux`, `release-sha256.txt`, `LICENSE`,
  `THIRD_PARTY_LICENSES/atspi-MIT.txt`, `skills/computer-use-linux/SKILL.md`,
  and `skills/computer-use-linux/references/<name>.md`, where `<name>` starts
  with a letter or digit and holds only letters, digits, `.`, `_`, and `-`.
  Directories appear only as parents of these files. Besides its plugin root,
  the catalog holds only `.claude-plugin/marketplace.json`. Any other path is
  refused, among them `.mcp.json`, `.lsp.json`, `hooks/`, `commands/`,
  `agents/`, `monitors/`, `output-styles/`, another `bin/` file, and any
  non-Markdown file under `skills/`. Both notices, `LICENSE` and
  `THIRD_PARTY_LICENSES/atspi-MIT.txt`, are required. The builder renders the
  launcher and pin and adds the notices, so the candidate's plugin source must
  hold the launcher and pin and must hold neither notice.
- **Plugin manifests.** Both name `computer-use-linux` at the full version.
  `.claude-plugin/plugin.json` has no keys besides `author`, `description`,
  `homepage`, `keywords`, `license`, `mcpServers`, `name`, `repository`, and
  `version`, and its `mcpServers` starts only the bundled launcher.
  `.codex-plugin/plugin.json` may add only `interface` and `skills`; `skills`
  is `./skills/`, `mcpServers` is `./codex-mcp.json`, and `interface` has no
  keys besides `capabilities`, `category`, `defaultPrompt`, `developerName`,
  `displayName`, `longDescription`, `shortDescription`, and `websiteURL`.
  `codex-mcp.json` has only `mcpServers`, one server that runs
  `./bin/computer-use-linux mcp` from `.` and names host variables to pass
  through, with no fixed values.
- **Marketplace.** No top-level keys besides `metadata` (holding only
  `description`), `name` (`computer-use-linux`), `owner`, and `plugins`.
  `plugins` is one entry with exactly `category`, `description`, `name`
  (`computer-use-linux`), `source` (`./plugins/computer-use-linux`), and
  `version` (the full version).
- **Skills.** Every file under `skills/` holds only printable ASCII (bytes
  0x20 to 0x7E) and newlines (0x0A), and no `!` anywhere. That refuses carriage
  returns, tabs, other control characters, and all non-ASCII text, including
  U+FEFF and the Unicode line separators, so no line break or whitespace reads
  differently to a host. With no `!`, no shell-command directive can appear:
  not `` !`cmd` `` and not ```` ```! ````. Skill files also hold no host
  substitution site: no `$ARGUMENTS`, no `$` before a digit (even in prose,
  such as `$5`), and no `${`. Named placeholders need an `arguments` front
  matter key, which the allowlist excludes. So no invocation input and no host
  value is spliced inside package text; the `${CLAUDE_*}` values include the
  skill directory, whose path contains the marketplace name. Claude Code
  appends invocation input after all skill text as an `ARGUMENTS:` line, and a
  directive in that line is host input outside the policy. These rules follow
  the host's documented substitutions (Claude Code skills documentation,
  "Available string substitutions", code.claude.com/docs/en/skills), with the
  substitution and directive syntax observed in Claude Code 2.1.336. The
  guarantee is relative to that syntax; a new host transform is outside what
  the builder can check. A skill file that opens with a `---` front matter
  block has no front matter keys besides `name`, `description`, `author`,
  `license`, `platforms`, and `compatibility`. The block is read without YAML:
  top-level keys are unindented `key:` lines up to the closing `---`, indented
  lines continue the key above, and a block that cannot be read that way is
  refused.

A new component location or manifest key is refused until the builder's
allowlists add it. Skill directives and placeholders are excluded by the skill
character and placeholder rules.

`validate` exits 2 on any refusal, unreadable or malformed input included; an
unexpected error is reported as a refusal that names its exception. With
`--outputs` it checks each output against the manifest: asset digests,
canonical archives with no encrypted entries, the pin, the package-content
policy for each declared package, both notices included, the launcher, and that
the unit directory holds no unexpected or non-regular entries (such as a stray
account ZIP in a catalog-only unit). With
`--publication-state <record.json>` it also refuses a manifest whose
`tag_object`, `tag_object_type`, or `release_id` differs from what a passing
publication-state record (below) reports. That comparison is for the
construction-time record, observed before the unit's own tag and draft exist.
Once a publisher creates them from the manifest, their identities belong in
its receipts, not the manifest, so validating against a record observed later
refuses by design; comparing one is reconciliation (#69, for #56). With its
one `version=` line and one `runtime_url=` line restored to their
placeholders, the launcher must hash to
`build.locked_inputs.launcher_template_sha256`. `validate` proves only that
the manifest is internally consistent and that the outputs agree with the
manifest it is given. Before relying on its verdict, a consumer must compare
the printed `manifest_sha256` with a digest held apart from the directory being
validated: a copy of the digest retained from construction, kept outside that
directory, or the digest recorded in review. The `release-manifest.json.sha256`
file inside the directory under validation is not an independent anchor:
whoever could change the manifest there could change it too.

The builder encodes choices this interface leaves open:

- **Identities.** A synthetic full version carries a `-synthetic.<label>`
  prerelease ahead of any `+from.` suffix, and only `--synthetic` accepts one.
  A synthetic manifest also has a null `inventory_sha256`; every declared route
  result is `synthetic-unallocated` (`construct --synthetic` declares both
  routes). A real construction consumes a passing
  `allocation` receipt with a null `manifest_sha256`. Its `identities` must
  bind `candidate_commit`, `incorporated_baseline_sha256`, `numeric_version`,
  `full_version`, `inventory_sha256`, `routes` for either exactly `catalog` or
  exactly `account_zip` and `catalog`, and `destinations`. Missing, null,
  empty, repeated, unknown, or `catalog`-less `routes` are refused before any
  build. Each declared route is an object with exactly `rule`,
  `identity`, and `result`, all non-empty strings; `identity` is
  `computer-use-linux@<full-version>`, and `result` is not
  `synthetic-unallocated`. `construct` checks the routes before it builds and
  copies them into the manifest unchanged. `destinations` must equal exactly
  every destination the manifest binds, the release (tag and assets) and the
  catalog's stable ref; a missing, extra, or different destination is refused
  before the build:

  ```json
  {"release": {"repository": "nisavid/computer-use-linux",
               "tag_ref": "refs/tags/v<full-version>"},
   "catalog": {"repository": "nisavid/computer-use-linux",
               "stable_ref": "refs/heads/latest-stable"}}
  ```

  A `+from.` suffix requires a numeric version above the suffix version,
  synthetic versions included.
- **Publication state.** A real construction also needs a builder-defined
  publication-state record of the version's release destination:
  exactly `schema` (`computer-use-linux/publication-state/v1`), `status`,
  `repository`, `tag_ref`, `tag_object`, `tag_object_type`, and `release_id`,
  the last three spelled as in the manifest's `publication` and each null when
  that tag or release does not exist. `construct` refuses before it builds
  unless `status` is `pass`, the record names `nisavid/computer-use-linux` and
  `refs/tags/v<full-version>`, and all three identities are null: the
  manifest's null identities are true only while neither the tag nor any
  release of the version, draft or published, exists. Renewed construction
  after a tag or draft exists is refused until reconciliation can bind their
  identities (#69, for #56). A synthetic construction takes no such record.
  The builder observes nothing itself: it trusts the record and does not bind
  its digest, so the refusal is only as true and fresh as the record. Observe
  it immediately before `construct`, with access that lists draft releases;
  without that access the state is unknown, no passing record can be written,
  and `construct` refuses. Until #69, the record's truth and freshness are the
  supplier's responsibility.
- **Publication identities.** `tag_object_type` is `tag`, `commit`, or null,
  and null exactly when `tag_object` is. A `commit` tag object is the source
  commit itself (a lightweight tag); a `tag` tag object is an annotated tag
  object, never the source commit.
- **Bindings.** `divergence_record_sha256` digests `docs/agents/fork-stewardship.md`
  at the candidate. `procedure_revision` and `build.builder_revision` both name
  the builder's commit.
- **Assets.** The runtime keeps upstream's name,
  `computer-use-linux-x86_64-unknown-linux-gnu`; tag `v<full-version>`
  distinguishes it, with `+` percent-encoded in the download URL. The catalog
  package is `computer-use-linux-<full-version>-catalog.zip`; when
  `account_zip` is declared in `allocation.routes`, the account package is
  `computer-use-linux-<full-version>-account.zip`. When `allocation.routes`
  declares only `catalog`, the builder writes no account ZIP and omits
  `account_zip` from `manifest.assets` and `manifest.packages`.
- **Archives.** Entries are stored uncompressed in bytewise path order, with
  explicit directory entries, 1980-01-01 timestamps, and Unix modes: 0755 for
  directories and the launcher, 0644 otherwise. Links are rejected. When
  declared, the account ZIP's root is the plugin root. The catalog ZIP's root
  holds `.claude-plugin/marketplace.json` and `plugins/computer-use-linux/`.
  Each constructed package adds the repository `LICENSE` and
  `THIRD_PARTY_LICENSES/atspi-MIT.txt` at those paths under the plugin root.
- **Notices.** `THIRD_PARTY_LICENSES/atspi-MIT.txt` is the notice of the
  vendored AT-SPI code that the runtime contains. The candidate may hold no
  other file under `THIRD_PARTY_LICENSES/`, and no file in its tree may cite
  `THIRD_PARTY_LICENSES/<name>` for any other name; either is refused before
  the build until the builder packages that notice too. A file cites
  `THIRD_PARTY_LICENSES/<name>` when `<name>` is spelled in ASCII letters,
  digits, `-`, and `_`, with dots between them. The builder reads the longest
  such spelling and does not detect a citation spelled otherwise. Notices of
  the Rust crates that the runtime links statically are not packaged yet (#78).
- **Package sources.** Every packaged file except the rendered launcher and pin
  comes from the candidate's raw Git blobs: the files under
  `plugins/computer-use-linux/`, `LICENSE`, `THIRD_PARTY_LICENSES/atspi-MIT.txt`,
  and `.claude-plugin/marketplace.json`. Each must be a regular file in the
  candidate tree (mode 100644 or 100755); a link or any other entry type is
  refused before the build. `construct` packages exactly the bytes the
  package-content policy checked before the build, and never reads them from
  the tree the build used.
- **Catalog commit.** The catalog tree is committed without a parent, by a fixed
  builder identity at the candidate's commit time. Its message names the
  candidate and runtime digest. `computer-use-linux-<full-version>-catalog.bundle`
  carries that commit as `refs/heads/catalog` for a later publication step; it
  is a construction output, not a release asset. Promotion moves
  `latest-stable` to this commit's tree on top of the ref's preimage (see
  Publisher).
- **Reproduction.** Each build writes the candidate tree from raw Git blobs, so
  no attributes, filters, or line-ending settings apply. It uses a fresh Cargo
  home, `cargo fetch --locked`, then `cargo build --frozen --release`, with
  remapped source and Cargo paths (passed through `CARGO_ENCODED_RUSTFLAGS`, so
  a path holding a space stays one argument) and `SOURCE_DATE_EPOCH` set to the
  candidate's commit time. Equal outputs require the same candidate, builder
  revision, toolchain, and host `cc` and `ld`, whose digests the manifest
  records.

To show that a unit's frozen inputs reproduce it, construct it twice on one
host with the same arguments, each time into its own new empty directory, then
compare the two directories and validate each:

```sh
python3 .agents/fork-release/build.py construct <arguments> --output <first>
python3 .agents/fork-release/build.py construct <arguments> --output <second>
diff -r <first> <second>
python3 .agents/fork-release/build.py validate <first>/release-manifest.json \
  --outputs <first>
python3 .agents/fork-release/build.py validate <second>/release-manifest.json \
  --outputs <second>
```

`<arguments>` are the candidate, full version, baseline, and either
`--synthetic` or the same allocation receipt, plus the same
`--latest-observation` if one is used. A real unit also passes
`--publication-state` with a passing record observed immediately before each
construction, as **Publication state** above requires. `diff -r` compares the runtime, the declared package ZIPs, the manifest and
its `.sha256` file, and the catalog bundle byte for byte, and reports any file
present in only one directory;
reproduction holds only when it prints nothing and exits 0.

Contained starts are maintained only by the real-build test below, which builds
and starts its own synthetic fixture. Contained starts of a supplied unit, real
or synthetic, are not yet a maintained command.

The packaged launcher accepts one pin record,
`<full-version> <sha256> computer-use-linux-x86_64-unknown-linux-gnu`, and
checks it before a download, on cache reuse, and before every execution. It
downloads over HTTPS only, including redirects, and requires curl. Its cache is
`${XDG_CACHE_HOME:-$HOME/.cache}/computer-use-linux/plugin/sha256-<digest>/`;
pruning removes only digests unused for 30 days and abandoned staging
directories. Two overrides change what a run proves:

- `COMPUTER_USE_LINUX_DOWNLOAD_BASE` replaces the download base URL, as
  `<base>/<asset>`; the bundled pin still decides. Use it for draft
  qualification and record it, because it proves nothing about public download.
  Draft assets cannot be fetched anonymously at `<base>/<asset>`, so draft
  qualification serves the retrieved draft bytes from a re-serving HTTPS mirror
  whose identity and CA are recorded.
- `COMPUTER_USE_LINUX_BIN` executes a local build and skips the pin, download,
  and cache. Evidence observed through it qualifies neither the launcher nor
  the released runtime.

`python3 scripts/fork_release_test.py` is the builder's regression test, not a
procedure for a supplied unit. It makes its own fixture repository and
synthetic candidates, and runs the builder, manifest, output, and launcher
tests with a stub runtime and a private HTTPS mirror. With
`FORK_RELEASE_REAL_BUILD=1` it also builds the real runtime twice from its own
synthetic candidate, compares every output byte for byte, validates both
constructions, and starts both packages in a bubblewrap container, failing
without `bwrap`; `FORK_RELEASE_EVIDENCE_DIR=<directory>` keeps those outputs and
`evidence.json`.

### Construction workflow and receipt

`.github/workflows/fork-release-construct.yml` runs the maintained construction
route and produces the `fork-release-unit` artifact consumed by
`fork-release-publish.yml`. It runs only on `workflow_dispatch` from `main` in
`nisavid/computer-use-linux`, declares `permissions: {}` at top level, grants
no write `GITHUB_TOKEN` scope anywhere, uses no secrets beyond runner defaults,
pins every action by 40-hex commit SHA, and checks out full history with
`persist-credentials: false`. It runs three jobs in order:

1. `preflight` (`ubuntu-24.04`, `contents: read`): passes every dispatch input
   through the environment to `.agents/fork-release/construct-in-actions.sh
   preflight`, which validates each input shape in the C locale, fetches
   `refs/heads/release-records`, and runs `.agents/fork-release/construct.py
   preflight`. `preflight` checks committed procedure files, verifies that
   `candidate_commit` is an ancestor of `main` with matching `.github/workflows`
   files, loads the digest-selected regular `.json` records (at most 256 KiB
   each) from `records_commit` under `refs/heads/release-records`, checks the
   input records with `publish.py`'s `public_findings` filter (see **Input
   records** below for its one exception), and runs the builder's candidate,
   baseline, allocation, and publication-state checks (refusing post-draft
   construction while any tag or release exists, until #69).
2. `build` (`ubuntu-24.04`, `needs: preflight`, `contents: read`): installs the
   Rust toolchain and target pinned in `.agents/fork-release/inputs.json` via
   `rustup` (without OS upgrades or cache actions) and runs
   `construct-in-actions.sh build`. `construct.py build` re-checks preconditions,
   runs `build.py construct` twice into two fresh empty directories with
   identical inputs, verifies byte-for-byte parity and file modes (`0755` for
   the runtime, `0644` for every other declared output), and packs only
   `first-unit.tar` and `second-unit.tar` (uncompressed tars of plain top-level
   files) into the short-lived artifact
   `fork-release-build-<run-id>-<attempt>`. Only `build` runs candidate code.
3. `verify` (`ubuntu-24.04`, `needs: build`, `contents: read`, `actions: read`):
   runs on a clean VM with no candidate code. It downloads
   `fork-release-build-<run-id>-<attempt>` and runs
   `construct-in-actions.sh verify`, which re-fetches `release-records` and
   runs `construct.py verify`. `verify` re-checks all preconditions including
   the supplied publication-state record, verifies the build artifact holds
   only `first-unit.tar` and `second-unit.tar`, extracts both with `publish.py`'s
   uncompressed plain-file extractor, independently verifies file sets and
   byte-for-byte parity across every declared output (five for catalog-only,
   six for two-route), checks that only the runtime is owner-executable (the
   extractor normalizes every mode to `0755` or `0644` by that bit alone, so
   other mode differences between the archives are not detected), validates both
   outputs with `build.py validate --outputs --publication-state`, cross-checks
   the manifest against `release-manifest.json.sha256` and every dispatch input
   it binds (`candidate_commit`, `full_version`, `allocation_receipt_sha256`,
   `baseline_sha256`, and optional `latest_observation_sha256`;
   `records_commit`, `publication_state_sha256`, and `source_review_ref` have
   no manifest field), packs the extracted files again as canonical uncompressed
   `release-unit.tar` (`0755` for the runtime, `0644` for the rest), writes
   public-safe `construction-receipt.json` (at most 256 KiB, checked by
   `publish.py`'s `public_findings` filter), and runs
   `publish.py check --operation stage` against `release-unit.tar` and
   `construction-receipt.json`. On `pass`, `verify` uploads `fork-release-unit`
   holding `release-unit.tar` and `construction-receipt.json`. On `refused`
   (exit 2) or `fail` (exit 3), `verify` uploads no `fork-release-unit`, and its
   failure or refusal `construction-receipt.json` is preserved in
   `fork-release-construction-receipt-<run-id>-<attempt>`.

A failed `verify` job must be retried by "Re-run all jobs" or a new dispatch;
"Re-run failed jobs" cannot find the build artifact because
`fork-release-build-<run-id>-<attempt>` carries the run attempt, so it fails
closed.

Current prerequisites, trust boundary, and unverified assumptions:

- `refs/heads/release-records` does not exist yet and this workflow does not
  create it; creating it needs the repository owner's ruling on its protection
  and its shape (the recommended shape for that ruling is an orphan branch, not
  one cut from `main`: otherwise every `main` commit passes the `records_commit`
  ancestry check).
- The repository owner has not decided whether verbatim upstream release notes
  may be committed to the public `release-records` branch. That `construct.py`
  accepts a record holding them (see **Input records** below) does not decide
  it. `latest_observation_sha256` is optional, so construction does not depend
  on the decision.
- An in-workflow `observe-state` job is deferred until the live draft-listing
  check (#108) confirms whether listing draft releases needs `contents: write`.
  Today the operator obtains the publication-state record locally by running
  `publish.py observe --full-version <full-version> --publication-state` (under
  Publisher below) with a `GITHUB_TOKEN` that lists draft releases, immediately
  before construction; once `release-records` exists, the operator supplies the
  record from there.
- For the hosted construction trust boundary (#76), the repository owner
  decided on Option A: build only reviewed commits on `main`, dispatched by
  hand, with no write `GITHUB_TOKEN` scope and no builder change for runner
  confinement. The accepted risk is that candidate code in the `build` job can
  read the runner's runtime tokens and use them to write caches scoped to
  `main` and upload artifacts into its own run, and can reach the network. Such
  an artifact can also be named `fork-release-unit`, so the name does not show
  that `verify` made it. Before dispatching `stage`, confirm that the
  construction run succeeded, and take `manifest_sha256` and `receipt_sha256`
  from the JSON summary in its `verify` job's log, never from a downloaded
  artifact. The publisher refuses files that do not match those digests; it does
  not check the run itself (#117).
- Candidate code in the `build` job could also falsify what that job records.
  `verify` does not confirm that two builds ran (it sees only whether the two
  archives it receives hold equal files), the runtime's origin, reported version,
  and library needs, or the toolchain and host tools, and it does not compare the
  packaged files with `candidate_commit`. The receipt's limitations say so.
- The workflow has not been dispatched yet, and its runner assumptions (`rustup`
  on `ubuntu-24.04`, `cc` and `ld` unchanged between the two builds within one
  job, the 45-minute build limit, and anonymous fetch of `release-records`) are
  unverified until the first run.

**Input records.** A record committed to `release-records` is public, and the
filter reads it only afterwards: it can refuse to use an unsafe record, not
prevent its disclosure. It checks every key and value of each record, with one
exception. In the `latest_observation` record, when `schema` is
`computer-use-linux/upstream-release-input/v1`, it skips `release.body` if that
is a string: `docs/testing/upstream-release-input.md` retains the exact upstream
notes there, and ordinary notes hold line breaks, URLs, and other text that the
filter refuses. Construction binds only the digest of that record's original
bytes; the notes reach no manifest, receipt, or log. Write the
incorporated-baseline record and the allocation receipt public-safe, and keep
raw commands and diagnostics elsewhere: the filter checks both records in full.

Every construction workflow input is public-safe:

| Input | Value |
| --- | --- |
| `candidate_commit` | Full 40-hex commit ID on `main` to build. |
| `full_version` | Allocated non-synthetic full version. |
| `records_commit` | Full 40-hex commit ID on `release-records` holding the JSON input records. |
| `allocation_receipt_sha256` | SHA-256 digest of the passing allocation receipt in `records_commit`. |
| `baseline_sha256` | SHA-256 digest of the incorporated-baseline record in `records_commit`. |
| `publication_state_sha256` | SHA-256 digest of the passing publication-state record in `records_commit`. |
| `latest_observation_sha256` | Optional SHA-256 digest of a retained latest-observation record in `records_commit`. |
| `source_review_ref` | Public-safe review reference: this repository's pull, issue, or commit, or a `sha256` digest (for example `pull/105`, `commit/<sha>`, `sha256:<digest>`, or a repository pull/issue/commit URL without query, fragment, or `@`). |

`.agents/fork-release/construct.py` produces `construction-receipt.json` with
the exact 13 top-level receipt keys, `kind: "construction"`, and status `pass`,
`refused`, or `fail`. It omits raw manifest values that `public_findings`
refuses (`elf_interpreter`, `CARGO_ENCODED_RUSTFLAGS`, `CARGO_HOME` remap text,
`CATALOG_EMAIL`, and host output paths). Its `evidence` records the supplied
input-record digests (including one `publication_state` entry for the supplied
record, not re-observed), the build manifest, and the catalog bundle. Its
`observations` record `source_and_build` (builder revision, Rust/Cargo/LLVM
versions, `cc`/`ld` version lines and digests, `needed_libraries`, and
`minimum_glibc`), `reproduction` (`runs: 2`, equal file sets, and byte-for-byte
parity for every declared output), `runtime` (reported version and
digest), `packages` (counts, modes, executables, ZIP/launcher/pin digests for
each declared route), `pins`, `validation` (`build.py validate` and
`publish.py check --operation stage`), and `review` (`source_review_ref` and
pending post-build manifest review).

Give each local run of the commands below fresh destinations. `build` refuses
(exit 2) an `--output-dir` that exists and is not an empty directory, and
`verify` refuses an `--artifact-dir` like that or an existing `--unit-out`. Both
refuse before any other work and leave the earlier files as they are, because a
run that stops would otherwise leave an earlier run's passing files looking like
its own. `--receipt-out` is the exception: every completed `verify` run replaces
it, including with a `refused` receipt.

```sh
python3 .agents/fork-release/construct.py preflight \
  --candidate <candidate-commit> --full-version <full-version> \
  --records-commit <records-commit> \
  --allocation-receipt-sha256 <allocation-digest> \
  --baseline-sha256 <baseline-digest> \
  --publication-state-sha256 <publication-state-digest> \
  --source-review-ref pull/105
python3 .agents/fork-release/construct.py build \
  --candidate <candidate-commit> --full-version <full-version> \
  --records-commit <records-commit> \
  --allocation-receipt-sha256 <allocation-digest> \
  --baseline-sha256 <baseline-digest> \
  --publication-state-sha256 <publication-state-digest> \
  --source-review-ref pull/105 --output-dir <build-output-dir>
python3 .agents/fork-release/construct.py verify \
  --candidate <candidate-commit> --full-version <full-version> \
  --records-commit <records-commit> \
  --allocation-receipt-sha256 <allocation-digest> \
  --baseline-sha256 <baseline-digest> \
  --publication-state-sha256 <publication-state-digest> \
  --source-review-ref pull/105 --build-dir <build-output-dir> \
  --artifact-dir <unit-artifact-dir> --receipt-out <construction-receipt.json>
gh workflow run fork-release-construct.yml --repo nisavid/computer-use-linux --ref main \
  -f candidate_commit=<candidate-commit> -f full_version=<full-version> \
  -f records_commit=<records-commit> \
  -f allocation_receipt_sha256=<allocation-digest> \
  -f baseline_sha256=<baseline-digest> \
  -f publication_state_sha256=<publication-state-digest> \
  -f source_review_ref=pull/105
```

## Publisher

`.agents/fork-release/publish.py` stages, publishes, and promotes one real
release unit, and reads the release destination back. It loads the builder
beside it for validation and takes the builder's names, schemas, and helpers
from it. Every command (`check` and `observe` included) refuses to run when
either file differs from the checked-out revision, which receipts record as
`procedure_revision`. The write operations and `observe` need a
`GITHUB_TOKEN` that can read draft releases; `check` needs no token and sends
no request. The publisher serves only `nisavid/computer-use-linux`; no
operation publishes a crate or an npm package, sets GitHub latest selection on,
changes a protection rule, or moves, deletes, or replaces a tag, release, or
asset.

The publisher's threat model is stated here once. Its checks and read-backs
exist to make sure that each operation did what it intended, and to show that
it did. They cover lost responses, listings that lag, stale reads, and
competing runs or ordinary concurrent edits. They do not defend against someone
with write access who acts maliciously: that person can change releases and
refs directly, without the publisher. On that basis, the repository owner has
accepted five windows: the asset window before publication, the window after
promotion, the gap between the read before a revert and the revert, publish's
last pass before its update, and stage's read of the draft before each upload.
The last two of those are accepted on a condition the owner set: every lost race
in the window is caught, and the run never ends `pass` on a state different from
what this run would have written. The owner accepted four more by a recorded
decision on 2026-12-25: the gap between GitHub's answer to a revert and the
readback after it, the gap between stage's reads before it creates the draft and
the creation, promote's last pass before its push, and the window after stage's
or publish's final pass. Residual windows, below, lists the windows known to
remain, whether the owner has accepted each, and cases that end `pass`. It also
lists a tenth accepted window, outside the publisher and also accepted by the
owner's recorded decision: the manual delete of a duplicate draft in Recover,
step 3.

Each write is checked by one verification pass: it reads the release's assets,
verified by their bytes (with, for `promote`, their anonymous downloads); then
the release at its own endpoint and in the releases listing, each checked in
full; then the tag. For `publish` and `promote`, that pass, run as the last
read before the write, decides whether the write is sent. Every pass, before or
after a write, reports a fact that one of its reads confirmed to be wrong
before a read of the same pass that failed, and names the failed read beside
it; with no such fact, a failed read ends the run `refused` before a write and
`unknown` after one. A listing (the releases, or a release's assets) is read
100 items a page until a page holds fewer; a page whose IDs are the previous
page's, or a listing that needs more than 100 page reads, is a failed read: its pages
do not make one listing. One ID on two pages is not: an item added between two
page reads shifts the list. `stage` decides its writes on narrower reads: before it
creates the draft it reads the tag and the releases listing, and before each
upload it reads the draft at its own endpoint and the names of its assets.
After the writes, the pass runs once more as the run's final verification pass;
for `promote` it follows the readback of the ref's commit, tree, and parents,
and `refs/heads/latest-stable` is read once more, last (a run that finds the
ref already promoted ends with that readback). A receipt claims only that each
fact that binds the write's result was observed in the run's final verification
pass: the release, tag, and asset identities it records, the release state,
`stage`'s and `publish`'s `tag`, and `promote`'s `assets_after_push` and
`final_ref`. Other fields record the earlier read they are named for: each
receipt's `workflows` comparison, `stage`'s `releases_before` and
`assets_before`, and `promote`'s `observed_preimage`, `tag`,
`published_assets`, and `anonymous_downloads`, read before the push;
`latest_release_id` is read, for `publish`, after the final pass; for
`promote`, before the push. Two kinds of gap remain: the window between the
last read before a write and the write itself, since GitHub offers no
conditional publication, and the window after the final pass, which the
receipt's `observed_at` dates. Residual windows lists each one.

One readback rule holds for every poll, and one function runs them all: a poll
reads until a read settles what it waits for, or shows a fact that the run's
checks of that read refuse, or the attempts run out, and the run's checks judge
the read it stopped at. A later read that shows this run's release again never
erases the contradiction an earlier read showed. A read that shows no record
(the release reads as absent) neither settles a poll nor stops it. After a
draft creation or an upload whose outcome is unknown, a read that the judge
refuses fails the run before anything tests what the poll waited for, so a
duplicate is not reported as an asset or a release not yet visible. Each poll
passes the judge of the read it returns, as follows. A poll after publication
also stops at a value that settles nothing but that the final pass refuses, so
that no later read replaces it: a record in no known state (a `draft` that is
not JSON true or false). Absence, at the endpoint or in the listing, neither
settles nor stops a poll after publication: the final pass refuses it if the
last read still shows it.

- The release's own endpoint and the releases listing after publication stop
  at the first record that no longer reads as this run's release (the release
  ID this run recorded, the manifest's tag, and the candidate as its target),
  that fails another fact the final pass judges (a prerelease, for instance),
  that is in no known state, or whose asset list disagrees with the draft
  receipt, and the listing at one that names the release more than once.
- The release's own endpoint after a revert stops at a record that no longer
  reads as this run's release; it judges identity alone.
- The listing after stage creates its draft stops at the first listing that
  shows a release, and at one that shows a record other than the draft; after a
  creation whose answer was lost, at one that shows more than one release
  naming the tag, and the release it shows is judged by the draft checks before
  stage takes it as its draft.
- A tag poll waits for the tag to exist and stops at one that does not peel to
  the candidate.
- The asset listing after an upload whose answer was lost stops at a listing
  that shows that asset complete, an asset under a name the manifest does not
  approve, or an approved name more than once. An unapproved name ends the run
  `fail` even when the uploaded name is not visible, since a confirmed fact
  outranks an unsettled one: this run's own upload landing under another name
  fails at once. A listing that shows the asset incomplete (`starter`) does not
  settle the poll; the asset that ends up under the name is verified by its
  bytes.
- When GitHub's answer to the publication update lists assets other than the
  draft receipt's, the asset listing is read until it shows the answer's list,
  and stops at the first read that shows neither the answer's list nor the
  draft receipt's. The reads then disagree three ways, so no one read decides,
  and the revert is withheld (the containment exception below).

One asset agreement rule holds for every run that can end `pass`: it may end
`pass` only when every read that carries the release's assets agrees with the
receipt. Those reads are GitHub's answer to the publication update, when there
is one, each read of the release by its ID, the asset listing, and each record
of the release in the releases listing, all of which carry the asset list that
GitHub's published schema requires. The receipt is the draft receipt for
`publish`, verify-only reruns included. `stage`, which writes the draft
receipt, and `promote`, whose recovery restores a lost asset by hand under a
new ID, compare the release's records with their own read of the asset listing,
which must hold exactly the approved assets with the manifest's bytes. A read
that disagrees, or that lacks the list or carries a malformed one, decides
nothing alone: after a write (for `stage`, an upload; for `promote`, the push),
no revert is sent and the run ends `unknown`; a run that wrote nothing refuses.
Reads that `stage` takes before its own uploads finish are not judged against
the final state; its final pass, after them, is. `publish`'s first read of the
records is judged with the final pass on a verify-only rerun; before a write,
the pass just before it judges them, and a disagreement there refuses with no
write. The publication polls also stop at the first record of the release whose
asset list disagrees, and at one that fails any other fact the final pass
judges.

One exception holds for containment, which the rule does not govern: the rule
decides between `pass` and `unknown`, not whether to revert. `publish` may
return the release to draft when the run's asset listing shows the same
change on two reads (as defined for the readback below), even when GitHub's
answer or the release's
records show the draft receipt's list, or the answer shows no list. The
identity check comes first: every record the decision uses must still read as
this run's release, and one that does not withholds the revert. A run that
reverts never ends `pass`; after the revert the readback rule decides between
`fail` and `unknown`, and the run says the release is a draft again only when a
readback shows it. A revert of this run's own release can be undone and ends
the exposure sooner, while an unapproved asset left public waits on a person.
Two limits bound the exception. A read in the wait for GitHub's answer's asset
list that shows neither that list nor the draft receipt's withholds the revert,
since the run's reads of the assets then disagree three ways
(`test_a_contradiction_in_the_wait_for_the_answers_asset_list_withholds_the_revert`);
the run ends `unknown`. And the revert can reach a release that a person
repaired between the second read of the assets and the fresh read of the
release just before the revert: that read checks identity only, since checking
the assets again would only move the window to the next read. The run then
ends `fail` with the release a draft again. If the draft receipt recorded the
tag, publishing again on the same receipts restores it, but only while
`main`'s workflow files still match the candidate's: that publish is a pending
write, which refuses a difference. Otherwise the publication created the tag,
which the draft receipt does not record, so a retry on the same receipts
refuses: run `stage` again and requalify, as Recover describes
(`test_a_returned_tagless_draft_refuses_the_same_receipts`). In either case,
once `main`'s workflow files differ, the next action is a new candidate cut
from `main` and requalified: a new version, while the returned release's
downloads stay withdrawn. Restoring them otherwise needs a recorded maintainer
decision.

Identity, not authorship, decides what this run's release is: the release ID it
staged, with the manifest's tag and the candidate as its target. When GitHub's
answer to the publish request is lost, the run cannot know who published the
release, so it contains any publication of that release whose asset listing
shows the same change on two reads, after the identity check, and the revert
may return another writer's publication of this run's release to draft. The run
then ends `fail`, so it never ends `pass` on a state other than the one it
would have written, and its next action says that another writer may have
published the release, that it is now a draft, and that it is published again
only once its assets are reconciled with the manifest
(`test_a_lost_answer_returns_another_writers_publication_of_this_release_to_draft`).
The read-backs exist for the integrity of the operation (see the threat model),
not against other writers with write access, and the revert can be undone,
while withholding it would leave a release this run staged serving an asset no
receipt qualified. Another writer's publication with the receipted assets is
the state this run would have written, so it passes with no revert, and a
verify-only rerun never reverts
(`test_another_writers_unchanged_publication_passes_and_a_verify_only_rerun_never_reverts`).

`stage`, `publish`, and `promote` run only in the dispatched
`fork-release-publish.yml` workflow on `main`. Outside it they refuse unless
every API, upload, and download URL is a loopback test stub, and, for
`promote`, `--git-remote` is an absolute local path. Locally, run `check`,
`observe`, and the regression test.

Each operation, and `check`, takes the unit as its construction directory
(`--unit`) or as a tar of that directory's files (`--unit-archive`, plain
top-level files only), the manifest digest recorded at review
(`--manifest-sha256`), held apart from the unit, and its prerequisite receipts.
A receipt is a file (`--receipt`) or a digest (`--receipt-sha256`) that selects
the file with that digest from the `--receipt-dir` directories; other files
there are ignored. One shared prologue runs before any request or write. It
refuses unless the publisher is committed, the manifest hashes to the reviewed
digest, the builder's `validate_manifest` and `verify_outputs` pass, the
publisher's own check of `allocation.routes` (either `{"catalog"}` or
`{"account_zip", "catalog"}`, matching `assets`, `packages`, and unit entries)
passes, the unit is not synthetic, and every repository it names is this one. It compares the
candidate's `.github/workflows` tree with that of the dispatched revision
(`GITHUB_SHA`, or the checkout's `HEAD` locally), because the workflow token
cannot create or update a release or tag whose commit changes a workflow file.
`stage` (and its `check`) refuses a difference. `publish` refuses it only just
before its publication write; a rerun that reads back an earlier publication records the
comparison and passes or refuses on what it reads. `check --operation publish`
sends no request, so it cannot tell a pending write from a readback; it records
the comparison. `promote` never touches the release, the tag, or the candidate,
so it records the comparison in its receipt instead. A `publish` rerun that
finds the release already published, and `promote`, are therefore not blocked
by a later workflow change on `main`. Every `stage` run, even one that would
write nothing, and a `publish` write that is still pending refuse a difference,
and every such refusal's next action is to cut a new candidate from `main` and
requalify it, whether or not the candidate carries
`.github/workflows/fork-release-publish.yml`. No refusal says to restore,
delete, or roll back workflow files: `main`'s hold the workflow that runs the
publisher. The prologue also refuses unless
each receipt has exactly the receipt fields with the right types and passes
the shape check (see Public-safe records), and the operation's required
receipts are present,
`pass`, and bound to the same manifest digest. A draft or publication receipt
must also bind a release ID, and a draft receipt must bind each approved asset
once, by name, as an object, with each field that `publish` compares with the
release as staging verified it: a valid ID, the manifest's size, and the
`uploaded` state. These checks run as the receipts load, before any
request, so `check` refuses such a receipt too; a draft receipt's refusal says
to run `stage` again and publish with the draft receipt it writes. The
operation still compares those identities with what it reads. A route receipt
names its route in `identities.route`, which must match a route
declared in `allocation.routes` (`catalog`, and `account_zip` only when
declared); an undeclared route receipt is refused without echoing the route
name. A route receipt whose status is `fail`, `refused`, or `unknown`, such as
one recording an account partial write on a two-route release, withholds the
operation like a missing one. Every operation
then refuses unless any existing tag `v<full-version>` peels to the candidate
and the tag identity the manifest binds matches what it observes. `stage` also
checks the candidate commit through the API and checks a release ID that the
manifest binds. `publish` and `promote` take the release from their receipts;
in the workflow, the full-history checkout shows that the candidate is present.
They also refuse a tag whose object or type differs from the one the draft
receipt (for `publish`) or the publication receipt (for `promote`) records;
`publish` checks this again after its write, so a tag replaced at the same
candidate during publication fails the run and is not recorded as passing.
`promote` reads the tag again as its last read before the push, beside the
assets, and refuses (nothing written) if it differs from its first read in any
way: replaced, moved, or deleted. It reads the tag once more after the push; a
tag that differs there, or no longer peels to a commit, ends the run `fail`
with `refs/heads/latest-stable` already naming the release, and Recover gives
the repair.
When the draft receipt records no tag, the `publish` write creates it, and
`publish` refuses to write if a tag has appeared since staging: reconcile the
tag, then run `stage` again so that a new draft receipt records it. After it
reads the draft and its assets, `publish` reads the tag once more, as its last
read before the write, and refuses if it differs from its first read, so a tag
that appears or moves during those reads stops the write. A short window
remains between that read and the write, since GitHub offers no conditional
publication: a tag that changes there is seen only by the readback after the
write, which fails the run for a recorded tag that moved, or for a tag that no
longer peels to the candidate or to any commit. When the draft receipt records
no tag, the write creates a lightweight tag at the candidate. A lightweight tag
that another writer creates at the candidate in that window cannot be told from
it, and is recorded as the publication's tag; an annotated tag created there is
not one the write creates, so the readback fails the run and records no tag. A
verify-only `publish` rerun cannot tell its own earlier creation from such a
lightweight tag, so it records the lightweight tag it reads, and it refuses an
annotated one.
Binding a manifest release ID in `publish` and `promote` waits for the builder
to bind existing identities (#69).

| Operation | Requires | Emits | Effect |
| --- | --- | --- | --- |
| `stage` | construction | draft | Create one draft for `v<full-version>` at the candidate, or reconcile the existing one, and upload only the missing approved assets. |
| `publish` | draft, native, route (each declared route) | publication | Publish the receipted draft unchanged with `make_latest: "false"`, or verify an earlier run's publication without writing. On a confirmed change to the assets during publication, set the release back to draft. |
| `promote` | publication, public-download, route (each declared route) | promotion | Fast-forward `refs/heads/latest-stable` from the authorized preimage to the promotion commit with a leased push, or verify an earlier run's promotion without writing. |

`stage` refuses a published release, a prerelease, a draft for another source,
two releases for the tag, an unapproved asset, an incomplete (`starter`)
upload, and any asset whose provider digest, size, or retrieved bytes differ
from the manifest. A provider value of another JSON type that Python compares
equal is not a match: a size must be an integer, so 36049.0 differs from 36049
(`test_an_asset_size_that_is_not_an_integer_fails_staging`); a release's
`draft` must be `true` or `false`, and 1, 0, null, or a missing `draft` shows
no known state. Before a write, such a record is refused with no write. After
publication, the outcome depends on which record shows it, on GitHub's answer,
and on the assets. When the release's own endpoint shows it after a
publication GitHub acknowledged, and the assets match the draft receipt, the
readback fails, naming the state, with the next action to read the release back
and publish again only once it is confirmed to be an unchanged draft
(`test_a_draft_flag_that_is_not_a_json_boolean_is_in_no_known_state`); when
the assets changed, the release is returned to draft and the run fails. When
the endpoint shows it after a publication whose outcome is unknown, the
containment step's fourth exit, below, ends the run `unknown` with no revert,
whether or not the assets changed. When only the releases listing shows it,
while the endpoint shows the release published (the update applied, whether or
not GitHub acknowledged it), and the assets are unchanged, the listing
disagrees with the endpoint, and the run fails on that disagreement, named as
such, with its next action; with changed assets, the asset difference decides
first, and the release is returned to draft and the run fails. A readback after
the revert that shows no known state ends `unknown` with the make-it-a-draft
instruction, naming that state
(`test_a_revert_readback_in_no_known_state_is_named_by_its_state`). And a
release record's ID must be an integer
(`test_a_release_record_whose_id_is_another_json_type_is_another_release`).
Before each upload it reads the draft's assets again,
leaving alone an asset a competing writer uploaded meanwhile for the final pass
to judge, and then reads the draft itself, as the last read before the upload.
There is no conditional upload, so a release published or otherwise changed
after that read can still receive the asset. When a release this run uploaded
to reads as published, at the read before a later upload or in a final pass
that confirms a contradiction, the run fails; staging cannot repair it, and the
publisher never unpublishes a release it did not publish. While every published
record still shows the release ID this run recorded, the manifest's tag, and
the candidate as its target, the next action is to make the release a draft by
hand and reconcile its assets; a record that no longer does may now serve
another release, so the next action is to leave its visibility alone and
escalate for a recorded maintainer decision. A confirmed contradiction is
reported before a failed read of the same pass, which it names; when a read in
the final pass fails and no fact contradicts the draft, the run ends `unknown`
with the usual readback next action. An upload counts as applied only when
GitHub's answer names a complete (`uploaded`) asset with the uploaded name; any
other answer leaves its outcome unknown for a readback, as a lost answer does,
and the upload is not resent. No upload is sent while the release lists an
asset under a name the manifest does not approve, or an approved name more
than once: once an upload's outcome is unknown, which of its listings it wrote
is unknown, and either fact is one the final pass refuses. The upload gate
checks the readback of every upload whose outcome is unknown, before that
upload's own asset is judged visible or not, and the asset listing read before
every upload, so that no later read replaces one that showed such an asset.
The run then stops with the next action to reconcile the asset by hand:
`refused` before any write of this run, `fail` after one, the draft's creation
included. The gate names a publication shown in the same read only after an
upload of this run, as the read before an upload does
(`test_no_upload_follows_an_uncertain_upload_whose_asset_is_listed_twice`,
`test_an_asset_listed_once_by_the_upload_gate_or_poll_is_judged_then`,
`test_the_upload_gate_names_a_publication_only_after_an_upload_of_this_run`).
The final pass reads the assets before both
release records, so a draft published while its bytes are verified is not
recorded as staged: the run refuses, or fails after an upload it made. A rerun
of a complete stage writes nothing. After a `stage` run whose outcome is
unknown, read the draft and its assets back with `observe`, run locally, which
writes nothing and is not blocked by a workflow change on `main`. Run `stage`
again when `observe` shows the draft with assets missing, or the complete
draft, which still needs the passing draft receipt that only `stage` issues;
the rerun verifies the assets that already match without uploading them. When
`observe` shows no release for the tag and the receipt records no
draft-creation write, run `stage` again: it creates the draft. Either rerun
refuses while `main`'s workflow files differ from the candidate's, and its next
action is then to cut a new candidate from `main` and requalify it. A
draft-creation write without a release ID (`sent` or `unknown`) may
have applied while the listing lags, so one empty `observe` does not prove that
no draft exists. A run that left no receipt at all (SIGKILL) may have sent that
write too, so treat it the same way. Recover gives the wait, the second read,
and the way out when a second draft names the tag. When the receipt reports a
created draft (with a release ID) that the listing did not show, wait until
`observe` shows that draft before staging again: staging while it is invisible
creates a second draft. `observe` lists by tag, so a draft that another writer
retagged never shows there: read the recorded release ID back by its own
endpoint, and when that release no longer names the manifest's tag, do not
change its visibility and escalate rather than wait. Run `stage` again only
after that read, made with a credential that has push access to the
repository, returns 404, and returns it again on a second read. Until then, do
not run `stage` again.

`publish` requires that exactly the receipted release names the tag. It reads
the release at its own endpoint and in the releases listing to decide whether
an earlier run published it. Each record that this first pass reads must
first show the receipted release ID, the manifest's tag, and the candidate as
its target: one that does not refuses the run before any write and before any
other check of the pass, with the escalation below, and the pass's failed
reads named beside it. Both records must also show no prerelease, and when one
read fails, a contradiction that the other shows is reported first, with the
failed read beside it. In a pass that read no record of the release, a failed
or absent endpoint read settles nothing, so the listing cannot stand in for it:
when one read fails (the endpoint read fails and the listing does not name the
release, or the endpoint reads as absent and the listing read fails), the run
refuses with the escalation below and no claim about the release. A release
absent at its endpoint and missing from a listing that was read is refused with
the way out for the releases naming the tag. When both reads fail, the run
refuses on the first failed read, with no claim about the release and the usual
readback next action; this is an accepted limit, since neither read shows
anything to escalate. Three other cases keep a failed read beside their result:
when one read fails and the other shows this run's release unmoved, the run
refuses on the failed read with no claim and the readback next action, as when
both fail; when the other read shows the release ID, tag, or target moved, the
run escalates as above, naming what moved, with the failed read beside it; and
when a record that passed the identity check is a prerelease, the run refuses
with "release N is a prerelease", the failed read beside it, and the usual next
action to correct the state and run the operation again, which is safe because
the rerun reads everything again before any write. When
the listing names the release in another
state than its endpoint (as when one of them lags), `publish` refuses before
any check that only a write needs, and its next action is to dispatch again
once `observe` shows the same state at both. When the release is still a draft,
`publish` checks the workflow files, then reads its assets, the draft at both
places (each record checked in full: its tag name, that it is no prerelease,
and its target), then the tag, and sends the publication update only when they
are exactly the draft receipt's. GitHub's answer to the update is checked the
same way: one that names another release, shows a prerelease, or shows another
tag name fails the run, even when the read of the release's own endpoint
fails, since the answer is GitHub's own record of this write; so does one
that shows a draft once the release's
own endpoint shows it published; while the endpoint still shows a draft, the
run ends `unknown`, as below. When the answer, or a record that the readback
reads, no longer shows the release ID this run recorded, the manifest's tag,
and the candidate as its target, the record may now serve another release: the
run sends no revert, and its next action is to leave that record's visibility
alone and escalate for a recorded maintainer decision, never to reconcile it by
hand. `observe` lists only the releases that name the manifest's tag, so such a
record, or one missing from that listing, is read by the release ID this run
recorded, with a read-only authenticated lookup
(`gh api repos/nisavid/computer-use-linux/releases/<release-id>`), while
`observe` stays the way to read a release that still names the tag. Such a run
ends `fail` after an acknowledged update; it ends `unknown`
when the update's outcome is unknown (for a record in the readback), or when
its assets changed too and the revert is withheld. A verify-only rerun has no
answer to check: it refuses such a record at its first read or in the readback.
When an earlier run already published it,
`publish` writes nothing and verifies it instead; a published release that
differs from the draft receipt refuses. Either way it reads back that the
release is published with the receipted assets, at both records, that the tag
peels to the candidate, and that GitHub's latest release is not this one. The
release's own endpoint decides whether it is published: when it still shows a
draft after every readback, the run that published ends
`unknown` (a stale read of the draft and a real return to draft look the same),
and a verify-only rerun refuses; neither passes, whatever the releases listing
shows. When it reads as absent there instead, or its read fails, the release is
not shown to be this run's publication: the run ends the same way, and its next
action is to read the release back, leave its visibility alone, and escalate
for a recorded maintainer decision, with no claim about its state. That check
follows the asset check, so a changed release that reads as absent is still
returned to draft first. A failed endpoint read sends no revert even when the
assets changed, since the release's state is unread: the run escalates, and
the changed assets may still be public. The listing is then read back, as the endpoint is,
until it shows the release in the endpoint's state; one that still disagrees
after every readback stops the run, named as such. When both reads lag together
and show a draft as published, no read can tell; the public-download receipt
and `promote`'s anonymous downloads still fail for a draft.

An asset window remains, and the repository owner has accepted it on the basis
of the threat model above. GitHub offers no conditional publication, so an
asset added, replaced, or removed after the last read of the assets and before
the update is published with the release. Anyone who can edit the repository's
releases can do this: the owner, a collaborator with push access, or a token or
app with contents write. GitHub's answer to the update lists the release's
assets: when their IDs and names differ from the draft receipt's, the run reads
the asset listing back until it shows them too, or until a read shows neither
list. An answer that names no valid release ID does not acknowledge the write,
so the update's outcome is unknown, but it answers the request sent to this
release's own URL, so every other fact of it is judged as a read of this
release is: one with no asset list, another tag or target, a prerelease or a
draft, or an asset list that differs ends the run `unknown`, never `pass`
(`test_an_answer_with_no_release_id_that_contradicts_a_fact_ends_unknown`),
unless the asset listing shows the same change on two reads, which returns the
release to draft and ends the run `fail` (the containment exception above).
One with the draft receipt's list and no other contradiction passes on the
readback, and a lost answer is still contained as described below. The answer
to a revert is judged the same way. The answers to a draft creation and to an
upload are not: those requests name no release, so an answer with no ID is a
lost answer, and the readback replaces it. GitHub's published OpenAPI
description (`github/rest-api-description`, `api.github.com`) marks `assets`
as required in the release that "Update a release" returns, and each asset's
`id`, `name`, `size`, `digest`, and `state` as required. So an answer with no
asset list, or with one that is not a list of objects each with a valid ID and
a name, fails closed: the asset listing alone is never taken to show that no
asset changed. When the run's own read of the assets agrees with the draft
receipt but the answer does not (its assets differ, or it shows no complete
list), one of the two was stale or faulty, so the run sends no revert, records
a `revert-to-draft` effect `withheld`, and ends `unknown`, with the next action
given below for a second read that agrees with the draft receipt. An answer
that carries another release ID, tag, or target, acknowledged or not, is not
compared this way: whatever assets it shows, it gets the identity escalation,
ends `fail` (`unknown` when it names no release ID), and no revert is sent
(`test_a_publication_answer_naming_another_release_escalates_whatever_assets_it_shows`).
The same change on two reads of the asset listing is returned to draft, as
below, and ends `fail` (the containment exception above).
When GitHub's answer is lost, or on a verify-only rerun, there is no answer, and
the release's own records still carry its assets, so the asset agreement rule
above keeps the asset listing from deciding alone. The readback after the
update detects the rest. It reads the
assets by release ID, then the release's own endpoint, and decides on
containment before it reads the releases listing or the tag, so neither a
listing that lags or shows another release nor a lagging tag read delays or
hides it; it checks every asset's state, size, digest, and bytes against the
manifest and compares the assets with the draft receipt. When the read of the
release's own endpoint fails, it sends no revert and, unless the assets already
differ, still reads the listing
and the tag, so a contradiction they confirm (a tag that moved, for instance)
is reported before the failed read, and the release is never taken for a draft.
When the assets already differ, the run ends at once, naming them and the
failed read, with the escalation for a release that was not read. The
exception is GitHub's answer to the update when a field it carries shows
another release ID, tag, or target: identity comes first, so the run still
ends at once, names what the answer shows beside the changed assets and the
failed read, and takes the identity escalation for an answer, `fail` (`unknown`
when it names no release ID), as above. An answer that only omits its tag or
target shows no other release, so that answer, a lost answer, and a
verify-only rerun take the escalation for a release that was not read
(`test_an_answer_that_shows_another_release_is_judged_first_beside_changed_assets_and_an_unread_release`).
A run that sent the publish request and reads the release as published,
whether GitHub's answer came back or was lost,
then reads the assets once more, judged the same way, bytes included, since the
first read may have found the change only in the bytes, and only on a confirmed
change (the same change that the second read shows too) sets the release back
to draft at once and ends `fail`, so promotion stays withheld. A change is the
set of assets that are unapproved, listed twice, missing, or differ, each by
its asset ID, name, and kind of difference, and those four kinds are the only
ones. A listing of an approved name differs when it differs from the manifest
or when the draft receipt does not record it with the same ID, name, size, and
state. A read finds all of them even when it refuses: no asset it finds stops
it from judging the others, and it reads the bytes of every listing of an
approved name. Its refusal names the first unapproved asset, else the first
listed twice, else the first that differs, and every read of bytes that failed,
also one after the asset it names
(`test_a_refused_asset_read_names_every_read_that_failed_whichever_asset_it_names`).
A digest is judged against the manifest alone, and an asset is
verified by its downloaded bytes whatever its digest: a non-null digest that
differs from the manifest's is wrong bytes, and a digest that is null at
staging and the manifest's later, the manifest's at staging and null later, or
null at both is no change. Nothing else a read shows is part of a change: not
an asset's state, digest, or size, the listing's order, the message, or a
failed read of another asset's bytes. So an upload that completes between the
two reads, unapproved or a re-upload under a new ID, an approved asset whose
wrong bytes change again, whatever their size, or a name listed twice whose
listings swap places is the same change, and an asset that differs only on the
second read, such as one re-uploaded again under another ID, is another,
beside whatever both reads show
(`test_the_same_change_returns_the_release_to_draft_whatever_else_moves_between_the_reads`,
`test_a_revert_needs_the_same_change_on_both_reads_of_the_asset_listing`, and
`test_a_provider_digest_is_judged_against_the_manifest_alone`). A read whose
assets differ always has a change that is not empty, since `publish` requires
the draft receipt to bind each approved asset once
(`test_an_asset_change_is_empty_only_for_a_read_that_shows_no_difference` and
`test_a_draft_receipt_must_bind_each_approved_asset_once_as_an_object`), and a
refusal that carries no change confirms none
(`test_a_refusal_that_carries_no_change_confirms_none`).
When the second
read agrees with the draft receipt, or shows another change, one of the two
reads was stale or faulty, or the assets are still changing, and which is
unknown: the run sends no revert, records a `revert-to-draft` effect
`withheld`, ends `unknown`, and its next action is to read the release back and
compare its assets with the draft receipt, then dispatch `publish` again to
verify it when they match. When the second read fails or is interrupted, the
revert is withheld the same way. The revert goes only to a record that still
reads as this run's publication: a read of the release just before the revert
must show the receipted release ID, the manifest's tag, and the candidate as
its target, and so must every record of it the run already read, GitHub's
answer to the update and the pass's read of the release's own endpoint, which
are not read again for this. A record whose tag or target changed in any of
these, or that reads as absent or
whose read fails or is interrupted just before the revert, gets no revert; the
run records a `revert-to-draft` effect `withheld`, ends `unknown`, and its next
action is to read the release back, leave its visibility alone, and escalate
for a recorded maintainer decision: a record that moved may now serve another
release, and one that was not read is not shown to be this run's. Every
instruction to make a release a draft by hand carries the condition that the
release still shows that release ID, tag, and target. The
revert sends only `draft: true`, recorded as its own `revert-to-draft` effect
and read back; it deletes nothing and sends no change to a tag or asset. The
changed asset is public until the revert lands. Only a revert that GitHub
acknowledged with an answer naming this release as a draft, then read back as
this release's draft, ends `fail`; an answer that names no release or a
published one leaves
the revert's outcome unknown, and the revert is not resent. An answer that no
longer shows the release ID this run recorded, the manifest's tag, and the
candidate as its target leaves it unknown too, and ends the run `unknown` at
once: the record may now serve another release, so the next action is to leave
its visibility alone and escalate for a recorded maintainer decision. A
readback after the revert that no longer shows them, or that reads as absent,
fails, or is interrupted, ends the run `unknown` the
same way, draft or not, and the revert is not resent. If GitHub
rejects the revert, its outcome is unknown (even when a read then shows a
draft, since the release was a draft before publication too and a stale read
looks the same), or the run is interrupted while
sending it, the run ends `unknown`, and its next action says
to make the release a draft by hand if it still shows the release ID this run
recorded, the manifest's tag, and the candidate as its target, then reconcile.
The revert is marked due once the second read of the assets confirms the change
and the read just before the revert shows this run's release. A signal from then
until the revert's write is recorded, including a first signal whose exception
was swallowed earlier and which the write's check raises again, sends no
revert: the run records a `revert-to-draft` effect `withheld`, ends `unknown`,
and its next action says that the release may be serving an unapproved change,
and to make it a draft by hand if it still shows the release ID this run
recorded, the manifest's tag, and the candidate as its target, then reconcile
its assets with the manifest
(`test_a_due_revert_stopped_by_a_signal_is_withheld`). This is the only place
that next action applies. An interruption during the second read of the
assets, or during the read just before the revert, keeps the outcomes above.
Two narrow windows fall outside both, and no revert is sent in either: a signal
delivered at the identity check after that read, or on the line that marks the
revert due; and one delivered after the revert is recorded `sent` but before the
publisher starts the update, where the receipt keeps the revert `sent`. Each
ends `unknown` with the generic readback next action, not the manual draft, and
neither lets the run pass.
Four exits make no revert, or lose its next action: an interruption between the
update and the read of the release just before the revert, outside the two
reads that withhold it, and a failed read of the release or its assets in the
readback pass, each end `unknown` without a revert; an interruption while the
publisher removes its scratch files, even after a revert, ends `unknown`. A
failed read of the release names the escalation for a release that was not
read. Each interruption, and a failed read of the assets, names the usual
readback next action: read the release, tag, and assets back with `observe`,
before any further write after an interruption, and then reconcile after a
failed read. The exception is a failed read of the assets after
an update whose outcome is unknown while the release still reads as a draft,
or in no known state: it takes the fourth exit's next action for matching assets, below, with the
failed read named beside it. All of these hold unless the readback pass
confirmed a contradiction: that is reported first, with the failed read named
beside it (a run whose update GitHub acknowledged then ends `fail`), and when
the read of the release failed while the assets differ from the draft receipt,
the run names them with that escalation. The fourth is an update whose outcome
is unknown (its answer lost, or naming no release ID) while the
release's own endpoint shows a draft, or no known state, after every
readback: it ends `unknown` and sends no revert, since neither read shows the
update applied. A read that shows a draft cannot tell a stale read from an
update never applied; a `draft` that is not `true` or `false` shows neither a
draft nor a publication
(`test_a_draft_flag_that_is_not_a_json_boolean_after_an_unacknowledged_publication_is_unknown`).
Its message names the state the read shows. It still checks the assets against the draft receipt.
When they match, or their read fails (named beside it), its next action is to
read the release back and publish again only once it is confirmed to be an
unchanged draft. When they differ, its next
action says that the release may be public with changed assets: read it back
now, and make it a draft by hand if it is published and still shows that
release ID, tag, and target, then reconcile its assets with the draft receipt.
Both hold only while that read shows this run's release: one that no longer
does, or that reads as absent, ends with the escalation instead, and makes no
claim that the release still reads as a draft. So does an answer that shows
another tag or target by a field it carries: it gets the identity escalation
for an answer, still `unknown`, never the advice to publish again; when the
assets also differ, the containment step gives it and records the revert as
withheld (`test_an_unacknowledged_answer_that_shows_another_release_escalates`).
A verify-only rerun that then finds the assets differing writes nothing and
refuses with the make-it-a-draft instruction. `promote` refuses a release that
is a draft or whose assets are incomplete or differ from the manifest; for a
published release its next action is to reconcile the assets by hand, never to
stage. The revert relies on two things: GitHub's update-release endpoint
accepting `draft: true` for a published release, which its API reference
implies (`true` makes the release a draft) but does not state, and immutable
releases staying off for this repository, since an immutable release's
documented editable fields do not include its draft state. If GitHub refuses
the revert, the run ends `unknown` and the operator restores the draft state by
hand under the same condition, unless the release is immutable (Recover gives
that branch).

`promote` refuses unless the receipted release is published with exactly the
manifest's assets and each asset downloads anonymously at its public URL with
the manifest's digest. `--stable-preimage` names the authorized preimage of
`refs/heads/latest-stable`: a commit ID, or `absent`. The promotion commit has
the unit's catalog tree. With a preimage, its only parent is the preimage, and
its identity, dates, and message are fixed by the catalog commit and the
preimage, so every run derives the same commit. With `absent`, it is the
parentless catalog commit itself. `promote` refuses a catalog tree that holds
`.github/workflows`, the one case in which the workflow token's restriction
could reach it. It pushes the promotion commit, which is a fast-forward from
the observed preimage, with a lease on that preimage: `git push
--force-with-lease=refs/heads/latest-stable:<observed-preimage> <remote>
<promotion-commit>:refs/heads/latest-stable`. For an absent ref the lease is
empty (`--force-with-lease=refs/heads/latest-stable:`), so the ref must still
be absent. The update is still a fast-forward, so a branch rule that forbids
non-fast-forward updates does not block it. The lease makes the remote refuse
the push if the ref moved, was rewound to an ancestor of the preimage, was
deleted, or appeared after the observation. `promote` reads the ref back after
the push, records it, and never sends the push again. One rule records what the
push did, from what Git reports alone. Git's porcelain line for the ref decides
first. The flag `=` means the remote already held the promotion commit (another
writer delivered the same commit first), so the push is recorded as the
no-write `already-promoted`; a fast-forward, forced, or new-ref flag records
`applied`; `!` with the summary `[rejected]` or `[remote rejected]` records a
refusal. Without such a line, a zero exit records `applied`, and a non-zero
exit records `unknown`. A refused push ends `fail` when the ref then reads as
anything but the promotion commit. When it reads as the promotion commit,
another writer delivered that commit, and the run goes on to the readback as
after an up-to-date push, with nothing written. When the ref reads as anything
but the observed preimage, the result is "ref moved". When it still holds the
preimage, as when a branch rule or a hook refused the update, the result says
that the push was not applied, and `promote` may be dispatched again once the
cause is resolved. A push recorded `unknown` (with another `!` summary, such as
`[remote failure]`, which means the remote did not report the update, or with
no line) ends `unknown` while the ref reads as anything but the promotion
commit: its answer may have been lost after the remote applied the update. When
the ref reads as the promotion commit, the run goes on to the readback with the
push still recorded `unknown` and a `push-readback` effect recording the commit
as `visible`, since another writer may have delivered it. A push that Git
reports as applied or up to date ends `fail` when the ref then reads as another
commit, because a competing writer moved it; one that Git acknowledged is still
recorded as `applied`. When a read of the ref back fails (its listing after the
push, or the fetch that reads back its commit, tree, and parents), the
porcelain line still decides the recorded effect: after a push that Git reports
as up to date or refused, or with the ref already promoted, nothing was written
and the run refuses; after any other, it ends `unknown`. This is the
publisher's only lease, and it never forces an unleased update. When the ref
already is the promotion commit derived from the authorized preimage, `promote`
writes nothing. It reads back the ref, its tree, and its parents, and the
receipt binds `promotion_commit` with the authorized and observed preimages.

The lease covers only the ref, not the release's assets or its tag, and anyone
who can edit the repository's releases can delete or replace an asset at any
time. So `promote` checks the release at its own endpoint and in the listing,
the assets and their anonymous downloads, and the tag three times when it
pushes: first, again as the last read before the push, and once more after the
ref reads back. It then reads the ref once more, last; one that a competing
writer moved during those checks ends the run `fail`, and a failed read of it
ends `unknown` after a push this run applied, `refused` otherwise. An asset
lost or a tag changed before the push withholds it (`refused`, nothing
written). An asset that is missing or differs, or a tag that differs, after the
push ends the run `fail`, never `pass`, with `refs/heads/latest-stable` already
naming the release, and names the repair in Recover. A download that gets a 404
counts as a missing asset. A failed read there (no answer, or an HTTP 408, 429,
or 5xx) ends it `unknown` after a push this run applied, and `refused` after
one that Git reported up to date, since nothing was written. Another
contradiction found after the push, such as a second release naming the tag,
also ends `fail`, with its own next action. None of these sends another write.
A run that finds the ref already promoted checks the assets once, before its
verification. A window remains after the last check, and the repository owner
has accepted it on the basis of the threat model above: an asset deleted later
breaks fresh installs through the stable catalog, and nothing in the publisher
sees it until a `promote` rerun for this release or an ordinary download fails,
or an `observe` shows it. Recover gives the repair.

Promote does not judge a published release's target, by design. It pushes
`refs/heads/latest-stable` to a commit derived from the verified catalog bundle
(the catalog commit itself, or, with a preimage, a commit that holds the
catalog commit's tree with the preimage as its parent), never to the release's
target. It checks the tag against the publication receipt and that it peels to
the candidate, and it verifies every asset by its bytes and its anonymous
download. Once the tag exists, the release's target is metadata that decides
nothing the release serves. Publish's identity check already judges the target,
in GitHub's answer to the update and in the readback after it, so a check at
promote would cover only the time from that readback to promotion, and it would
add a dependency on GitHub leaving that field unchanged after publication.
No observation of that behavior is on record: nothing on record shows GitHub's
value of a published release's target later than publish's own readback. So a
release retargeted after publish's readback does not stop promotion, and what
it serves is unaffected.

Only a 4xx answer other than 408 or 429 shows a write rejected
(`test_only_a_client_error_shows_a_write_rejected`). A write whose
result is unknown (a transport error, a timeout, any other answer than the
expected status that is not such a 4xx, a redirect to a location that cannot be parsed, a 2xx
response with an unreadable body, or a draft creation or
publication update whose answer names no valid release ID) is never sent again
in the same run. The publisher reads the destination back: when the effect is
visible it continues; otherwise, or when the readback itself fails, it stops
with status `unknown`. A failed or unreadable read after a write also ends
`unknown`; `fail` is kept for a readback that contradicts the intent. Any other
unexpected error still ends with a receipt (`unknown` once a write has been
sent, `refused` before) and a message that names only the error's type. SIGTERM
(an Actions cancellation or timeout) and an interrupt also stop the run with a
receipt, even when one arrives while the run records its outcome: `unknown`
once a write has been sent, `refused` before. Once the outcome is recorded, the
run ignores both signals until its receipt is written and reported, so a signal
then changes nothing it records. One handler, the run's signal boundary, raises
at most once per run and never after the outcome is decided, so a second signal
while the run records an interruption cannot keep the receipt from being
written
(`test_a_second_signal_while_the_outcome_is_recorded_still_writes_the_receipt`).
The first signal stays recorded whether or not the exception raised for it
reaches a handler, since a finalizer or a library callback can swallow it: the
run sends no write after it, and a run that would pass ends interrupted instead
(`test_a_swallowed_signal_ends_the_run_interrupted_and_sends_no_further_write`).
The check is the last step before a write's request is handed to the HTTP
client, or the push to Git; a signal after that counts as in flight: the write
may have applied, and the run ends `unknown` (the in-flight case of
`test_a_swallowed_signal_ends_the_run_interrupted_and_sends_no_further_write`).
A signal swallowed before that check stops the write: no request or push is
sent, and the write stays `sent`
(`test_a_swallowed_signal_after_the_push_is_recorded_sends_no_push`).
Every poll checks for that signal before each wait, so a cancelled run does not
read on until it is killed before its receipt: the run ends as an interruption
at that point does
(`test_a_swallowed_signal_stops_a_poll_before_its_next_wait`).
An interruption that a handler records keeps that handler's outcome
(`test_an_interrupted_revert_ends_unknown_and_names_the_manual_draft`).
A receipt that cannot be written (a full disk,
for example) is named by the error's type. A run that would pass then exits 3,
as a failed run does, since its record is missing; any other run exits with its
status. In the workflow, the upload of a missing receipt fails the job. SIGKILL
leaves no receipt; the destination itself is then the only record. `observe`
reads the release, tag, and assets; it does not read
`refs/heads/latest-stable`.

Each run writes one receipt of kind `draft`, `publication`, or `promotion` to
`--receipt-out`. `observations.effects` lists every write and its outcome
(`sent`, `applied`, `unknown`, `visible`, `rejected`, or the no-write
`already-published`, `already-promoted`, `present-before-write`, and
`withheld`; `already-promoted` also records a push that Git reports up to
date). `pass`, `refused` (nothing written), `fail` (written, or the readback
contradicts the intent), and `unknown` exit 0, 2, 3, and 4. The draft receipt
binds the release ID, the tag if one exists, and each asset's provider ID,
size, state, and digest; `publish` requires it to bind each approved asset
once, compares each asset with it by ID, name, size, and state, and judges the
digest against the manifest alone. The
publication receipt adds the tag object and type, which belong in receipts
rather than the manifest.

### Residual windows

This register lists the windows known to remain in the publisher and in its
manual recovery. Each is a gap between a read and a write, or after a run's last
read, that no read can close, since GitHub offers no conditional release update,
upload, or delete. The publisher
guarantees nothing inside a window beyond what the last column says. The second
column says whether the repository owner has accepted the window. Two windows
are accepted on the owner's condition that every lost race in them is caught,
and that the run never ends `pass` on a state different from what this run would
have written; their rows name the committed tests that drive those races, and
what each of them shows. The cases below, of another writer's work, end `pass`;
the list is not exhaustive. Each is a write this run did not make, and each is
accepted as a stated pass case:

- The same-bytes upload: another writer uploads an asset of the same name with
  the manifest's exact bytes, in `stage` or in `promote`. `stage` verifies it
  and records it as the draft's asset. `promote` judges each asset by its bytes
  and its anonymous download, never by a receipted ID, so the documented repair
  that restores a lost asset by hand under a new ID passes. The adopted upload
  keeps whatever content type its uploader sent: the publisher verifies the
  bytes, not the type. `publish` binds the draft receipt's asset IDs, so the
  same upload between `stage` and the end of `publish` is a change from the
  draft receipt, and `stage` runs again
  (`test_an_asset_reuploaded_with_the_same_bytes_is_not_the_receipted_asset`).
- The lightweight tag: in publish, when the draft receipt records no tag,
  another writer creates a lightweight tag at the candidate. It cannot be told
  from the tag the update creates, and it is recorded as the publication's
  tag.
- Display metadata: someone edits display metadata, meaning any field of the
  release or of its assets that decides nothing served and that no receipt
  binds. Known members are the release's name, its description (the body), the
  assets' labels, and a discussion linked to the release; these examples do
  not close the set. The publisher never judges display metadata, at any time
  and with or without a race: an edit ends `pass` and keeps the edited text.
  The description that stage writes carries the manifest SHA-256 and the
  source commit, which an edit can alter, while the served assets themselves
  stay verified against the manifest.
- The latest mark: after publish's check, someone else marking this release
  latest does not stop `promote`, which records GitHub's latest release before
  the push as `latest_release_id` without judging it. `promote` requires the
  public-download receipt and, before it pushes, downloads every approved
  asset anonymously again and checks its bytes against the manifest, so a
  promotion that passes has verified the bytes that a latest mark points at.
  Nothing in this repository reads the fork's `/releases/latest` except the
  publisher's own check; whether a launcher outside it does is unobserved.
- The edited target: between `promote`'s last pass and its push, someone edits
  the release's target field. `promote` never judges that field, so the same
  edit made earlier, after `publish`'s readback, passes too, as stated above.
  Neither edit changes what the release serves.

A competing publication of the same draft ends `pass` only when it leaves the
state this run writes; one that also marks the release latest, or that first
creates an annotated tag, fails the run.

| Window | Owner acceptance | What can change in it | What sees it |
| --- | --- | --- | --- |
| `publish`: the last read of the assets before the publication update, to the update | Accepted | An asset added, replaced, or removed is published with the release. | GitHub's answer to the update, whose asset IDs and names are compared with the draft receipt's (the asset listing is read back until it shows them); while the run's own read of the assets agrees with the draft receipt, an answer that differs, or that shows no complete asset list, gets no revert and ends the run `unknown` (`test_assets_in_the_publication_answer_are_judged_against_the_draft_receipt`, `test_an_answer_without_a_complete_asset_list_fails_closed`). With GitHub's answer lost there is no answer, and the release's own records must still agree with the draft receipt (the asset agreement rule; `test_a_lost_answer_does_not_let_the_asset_listing_decide_alone`, `test_a_pass_needs_every_read_of_the_assets_to_agree`). Then the readback after the update, which returns a release that is still this publication to draft on a confirmed change (a second read of the assets shows the same change) and ends `fail`; when the second read agrees with the draft receipt, it sends no revert and ends `unknown`. |
| `publish`: the last pass's reads of the tag, the release, and the listing before the publication update, to the update | Accepted, on the owner's condition above | A tag created, moved, or replaced; the release's tag name or target edited; the release marked prerelease or deleted; or a second release naming the tag. | The readback after the update, which fails the run for a recorded tag that moved or a tag that no longer peels to the candidate, also when the read of the release's own endpoint fails. When the draft receipt records none, a lightweight tag created at the candidate is recorded as the publication's tag, and an annotated tag fails the run and is not recorded. A record retagged or retargeted, in GitHub's answer to the update or in the readback, gets no revert, and the run's next action escalates; a second release never passes. Committed tests drive these cases: `test_a_publication_that_no_longer_shows_this_release_escalates` (a retag or retarget acknowledged by the update: `fail`, escalating), `test_a_draft_retagged_while_its_publication_has_an_unknown_outcome_escalates` (a retag with the update's outcome unknown: `unknown`, escalating), `test_a_draft_retargeted_while_its_publication_answer_is_lost_escalates` (a retarget with GitHub's answer lost: `unknown`, escalating), `test_a_tag_replaced_during_publication_fails_the_publication` (`fail`), `test_an_annotated_tag_created_during_a_tagless_publication_is_not_adopted` (an annotated tag: `fail`, not recorded; a lightweight tag at the candidate: `pass`, recorded), `test_a_tag_created_at_another_commit_during_a_tagless_publication_fails_it` (`fail`), `test_a_draft_marked_prerelease_during_its_publication_fails_it` (`fail`), `test_a_draft_deleted_during_its_publication_never_passes` (deleted before the update applies: GitHub answers 404, and the run is `refused` with nothing written; deleted while the update is in flight: `unknown`, escalating), `test_a_second_release_created_during_publication_fails_it` (a second release: `fail`), and `test_a_second_release_after_publication_does_not_skip_the_revert` (a second release with a changed asset: `fail`, returned to draft). |
| `publish`: the read of the release just before a revert, to the revert | Accepted | The record is retargeted to another tag or commit. | GitHub's answer to the revert, when it shows the change: the run ends `unknown` and escalates. Otherwise nothing in the run: the revert may reach a record that is no longer this publication. |
| `publish`: GitHub's answer to a revert, to the readback after it | Accepted on 2026-12-25 | The record is retargeted to another tag or commit. | The readback, which ends the run `unknown` and escalates when the record no longer shows the release ID this run recorded, the manifest's tag, and the candidate as its target, even when a later read of the poll shows a draft that does (the readback rule); the revert is not resent (`test_a_revert_readback_keeps_the_first_read_that_no_longer_shows_this_publication`). |
| `stage`: the reads of the tag and the listing before the draft is created, to the creation | Accepted on 2026-12-25 | Another release naming the tag, or the tag itself, appears. | The listing read after the creation, which fails the run when it shows another release naming the tag; when the creation's answer was lost, a listing that shows one release takes it as this run's draft only when that release, as that listing shows it, passes the draft checks; a release that fails them fails the run (`test_an_unknown_create_judges_the_release_it_takes_from_the_first_listing`). The final pass checks the tag; one created at the candidate passes and is recorded. |
| `stage`: the read of the draft just before an upload, to the upload | Accepted, on the owner's condition above | The draft is published, retagged, retargeted, marked prerelease, or deleted, or a competing writer uploads an asset of the same name. | The read before the next upload, or the final pass. When the release reads as published there, or in a final pass that confirms it, the run fails; its next action is to make the release a draft by hand and reconcile its assets while it still shows the release ID this run recorded, the manifest's tag, and the candidate as its target, and otherwise to leave its visibility alone and escalate. Any other difference from the manifest stops the run, `fail` after an upload of this run and `refused` before one, and a confirmed difference is reported before a failed read. When a read in the final pass fails and no fact contradicts the draft, the run ends `unknown` with the usual readback next action. Committed tests drive these cases: `test_a_draft_published_while_staging_uploads_names_the_manual_repair` (published: `fail`), `test_a_staged_record_retargeted_and_published_is_not_named_for_a_manual_draft` (retagged and published: `fail`, escalating), `test_a_final_pass_contradiction_is_reported_before_a_failed_read` (marked prerelease: `fail`), `test_a_draft_retagged_or_retargeted_while_staging_uploads_fails` (retagged or retargeted, still a draft: `fail`), `test_an_uncertain_upload_on_a_draft_published_meanwhile_names_the_publication` (published while an upload's outcome is uncertain: the upload's own exit reads the release once by its ID and names the publication, `fail` or `unknown`), `test_a_draft_deleted_while_staging_uploads_never_passes` (deleted before the upload applies: GitHub answers 404, and the run fails with the releases to reconcile; deleted while the upload is in flight, with its answer lost: `unknown`), `test_a_competing_upload_of_other_bytes_fails_and_is_preserved` (`fail`), and `test_a_competing_upload_of_the_same_bytes_is_reconciled` (the manifest's bytes: `pass`, recorded). |
| `promote`: the last pass before the push, to the push | Accepted on 2026-12-25, including the case that passes when the release's target field is edited, which does not change what is served (the edited target, above) | An asset or the tag changes, or a second release names the tag (a same-name upload with the manifest's exact bytes is the same-bytes upload above and passes, `test_a_same_bytes_upload_passes_promotion`); the lease covers only the ref. | The pass after the push, which ends the run `fail` with the stable ref already naming the release, or `unknown` when the release's reads of its assets disagree (the asset agreement rule; `refused` before the push or after a push that wrote nothing, `test_an_asset_disagreement_after_the_push_leaves_the_promotion_unknown`, `test_an_asset_disagreement_after_a_push_that_wrote_nothing_refuses`). A confirmed change is reported first, naming any read of the pass that failed; with no confirmed change, a failed read ends the run `unknown`, or `refused` after a push that wrote nothing: the ref's readback, the fetch back, the last pass, or the final ref read (`test_a_failed_tag_read_after_an_up_to_date_push_refuses`). A release retargeted after publish's readback, in this gap or before promote starts, does not stop promotion, and what it serves is unaffected: promote does not judge a published release's target, for the reasons given above, and publish's identity check judges it through publish's readback. |
| `stage` and `publish`: after the final pass | Accepted on 2026-12-25 | Any fact the receipt binds. | The next step's own checks; the receipt's `observed_at` dates the pass. |
| `promote`: after the final pass | Accepted | An asset deleted or replaced breaks fresh installs through the stable catalog. | A `promote` rerun for this release, an ordinary download, or `observe`. |
| Recover step 3, by hand: the fresh read of the other draft by its release ID, to its delete, done right after that read by someone with push access, with no conditional delete available | Accepted, by the owner's recorded decision | The release is published, retagged, or retargeted, or gains an asset that a receipt names, and the delete removes it anyway. | Nothing: GitHub applies the delete without a condition, and the `observe` run of step 4 shows only what remains, not what the deleted release had become. |

### Public-safe records

The repository is public, so its workflow inputs, run logs, and artifacts are
public. The publisher builds every string of a receipt it writes only from
fixed text, values it produces itself (timestamps, computed digests, and
counts), and values it has validated: versions, digests, commit and object IDs,
numeric release and asset IDs, the manifest's asset names and sizes, statuses,
workflow run numbers, the expected repository and refs, and its own request
paths. Its
messages add HTTP status codes, exit codes, and exception type names.
Unvalidated text from outside the publisher never reaches a receipt. That
covers a provider's response body, reason phrase, and redirect location; a
provider field it has not validated, such as an unapproved asset's name, a
release's target, or an asset's state; an exception's text, a command's output
or standard error, and the builder's diagnostics; an input receipt's keys and
any kind or route the operation does not take; and an argument or workflow
environment value that fails its check, which the receipt records as
`unrecognized` (a malformed `--manifest-sha256` as null). The checks are of
shape for digests, run numbers, and commit IDs, and of equality for the
repository, the workflow ref, and the branch ref. In Actions an operation
prints only a summary of its receipt (status, kind, digests, identities,
effects, procedure revision, and next action) and its message, and `check`
prints only its result or its refusal message; the local detail of a stop is
printed only outside Actions. `observe` is local-only: its full observation
holds provider fields that it has not validated, so in Actions it refuses and
prints only its refusal, on standard error, apart from `--publication-state`, which prints only validated
identifiers (`test_the_full_observation_is_refused_in_actions`). Argument parsing is the one exception: it
rejects an argument it cannot parse by echoing it before any receipt exists,
so the workflow passes only arguments its wrapper has validated.

A shape check is the second line of defence. It applies to every input
receipt the publisher reads and to every receipt it writes, and it matches
only the shapes it lists. Every string must be printable ASCII without a
backslash, at most 1,000 characters long (an object key at most 100). None
may hold an absolute or home-relative path (`/` or `~/` followed by a letter,
digit, `.`, `_`, or `-`, at the start of the string or after whitespace, a
quote, `(`, `[`, `{`, `=`, `,`, `;`, or `:`), a `scheme://` URL other than
one of this repository, an email address, or a listed credential shape: a
GitHub token prefix (`ghp_`, `gho_`, `ghu_`, `ghs_`, or `ghr_` followed by at
least eight letters or digits, or `github_pat_`), `bearer` followed by
whitespace, `%20`, or `+`, `authorization:`, `x-access-token`, or `-----begin`,
in any case. A relative path such as `notes/private` or `../secret.txt`, a
path inside a word, and a credential of another shape, such as `token=...` or
`password: ...`, pass it; the guarantee above does not rest on it. No receipt
the publisher writes holds a URL, so a URL of this repository may carry a path
only: a `?`, `#`, or `@` anywhere in it after the repository name is refused,
and so is userinfo in any URL. A bare repository URL may end in `.git`, and it
may be followed by the end of the string, whitespace, or sentence punctuation
(`.`, `,`, `)`, `"`, `'`, `;`, `:`) before either; a longer repository name is
a URL outside this repository. The publisher refuses an input receipt that
fails, and in its own receipts it replaces any such string with `withheld: not
public-safe` and any such key with `withheld-<n>`. An input receipt is
already public when a workflow reads it, so whoever writes one keeps
credentials out of it; the publisher copies from it only values it validates.
Account identifiers and other private observations need a restricted record
outside workflow artifacts, which the public receipt names by digest; no such
channel exists yet.

```sh
python3 .agents/fork-release/publish.py check --operation stage \
  --unit <unit-directory> --manifest-sha256 <reviewed-digest> \
  --receipt <construction-receipt.json>
python3 .agents/fork-release/publish.py check --operation publish \
  --unit-archive <release-unit.tar> --manifest-sha256 <reviewed-digest> \
  --receipt-dir <receipt-directory> --receipt-sha256 <draft-digest> \
  --receipt-sha256 <native-digest> --receipt-sha256 <account-route-digest> \
  --receipt-sha256 <catalog-route-digest>
python3 .agents/fork-release/publish.py stage --unit <unit-directory> \
  --manifest-sha256 <reviewed-digest> --receipt <construction-receipt.json> \
  --receipt-out <draft-receipt.json> --api-url http://127.0.0.1:<port> \
  --uploads-url http://127.0.0.1:<port> --download-base http://127.0.0.1:<port>
python3 .agents/fork-release/publish.py publish --unit <unit-directory> \
  --manifest-sha256 <reviewed-digest> --receipt <draft-receipt.json> \
  --receipt <native-receipt.json> --receipt <account-route-receipt.json> \
  --receipt <catalog-route-receipt.json> \
  --receipt-out <publication-receipt.json> --api-url http://127.0.0.1:<port> \
  --uploads-url http://127.0.0.1:<port> --download-base http://127.0.0.1:<port>
python3 .agents/fork-release/publish.py promote --unit <unit-directory> \
  --manifest-sha256 <reviewed-digest> --stable-preimage <commit-or-absent> \
  --receipt <publication-receipt.json> --receipt <public-download-receipt.json> \
  --receipt <account-route-receipt.json> --receipt <catalog-route-receipt.json> \
  --receipt-out <promotion-receipt.json> --api-url http://127.0.0.1:<port> \
  --uploads-url http://127.0.0.1:<port> \
  --download-base http://127.0.0.1:<port> \
  --git-remote /path/to/<local-bare-repository>
python3 .agents/fork-release/publish.py observe --full-version <full-version>
python3 .agents/fork-release/publish.py observe --full-version <full-version> \
  --publication-state
```

The `publish` and `promote` examples above show a two-route release; for a
catalog-only release (`allocation.routes` declaring only `catalog`), omit
`<account-route-digest>` and `<account-route-receipt.json>`, because supplying
an undeclared route receipt is refused.

The `stage`, `publish`, and `promote` lines are direct runs against a loopback
test stub: the publisher runs a write operation outside the dispatched workflow
only when the API, upload, and download URLs are all loopback addresses, and,
for `promote`, `--git-remote` is an absolute local path. A stub run needs no
real token, and sends none: in its API and upload requests, the publisher
sends the value of `GITHUB_TOKEN` only over HTTPS to GitHub's own API and upload
hosts (`api.github.com` and `uploads.github.com`), and a fixed placeholder token
to every other host, a loopback stub among them, whatever `GITHUB_TOKEN` holds.
A public download, and a request redirected to another host, carry none, and
`promote`'s push gives the token to Git only for an `https://github.com/`
remote. A plain-HTTP request goes straight to the stub, never through a proxy.
A run pointed at another HTTPS host sends it only the placeholder. The
workflow's runner (`run-in-actions.sh`) passes the unit as `--unit-archive` and its receipts by
digest, with `--receipt-dir` and `--receipt-sha256`, instead. `check` validates
the unit and an operation's receipts offline and writes nothing. Every receipt
identity an operation reads (a release ID, the draft's assets with their IDs,
and a recorded tag's object and type) is validated as the receipt loads, so
`check` refuses whatever the operation would
(`test_check_refuses_every_receipt_identity_that_a_write_path_refuses`).
`observe`
lists every release of the version's tag (drafts included) with its assets and,
as `endpoint`, the same release read at its own endpoint (`null` when it reads
as absent there), the tag, and GitHub's latest release, and writes nothing.
With `--publication-state` it prints the builder's publication-state record,
and refuses when more than one release names the tag. That record is what a
real `construct` and `fork-release-construct.yml` consume (see Construction
workflow and receipt above). After `stage` creates a draft, the record shows
its release ID, so a renewed construction refuses until the builder can bind
existing identities (#69).

### Workflow

`.github/workflows/fork-release-publish.yml` runs one operation, chosen by its
`step` input (`stage`, `publish`, or `promote`). It runs only on
`workflow_dispatch` from `main` in this repository. Its default permissions are
none. A `validate` job with `contents: read` runs `check`; only the `effect`
job that follows it has `contents: write`. Both have `actions: read` to
download artifacts, check out full history without persisting credentials,
and pass every input through the environment to
`.agents/fork-release/run-in-actions.sh`, which checks every input's shape
before its first download, in both jobs, so a malformed input stops the
read-only `validate` job before the write-capable job starts. Every operation shares the `fork-release-publication` concurrency
group, which never cancels a running publication. GitHub keeps one pending run
per group: a third dispatch queued behind a running one and a pending one
cancels the pending one, which has written nothing. The publisher's own state
checks still refuse a competing writer that the group does not cover.

Every input is public-safe: a step name, run and artifact identifiers of this
repository, digests, and a commit ID.

| Input | Value |
| --- | --- |
| `step` | `stage`, `publish`, or `promote`. |
| `unit_run_id` | The run in this repository whose artifact holds the unit. |
| `unit_artifact` | That artifact's name, by default `fork-release-unit`. |
| `manifest_sha256` | The reviewed manifest digest. |
| `receipt_sha256` | The step's prerequisite receipt digests, separated by spaces. |
| `receipt_runs` | Earlier `fork-release-publish` runs whose receipt artifacts hold named receipts, separated by spaces, each named once. |
| `stable_preimage` | `promote` only: the authorized preimage, or `absent`. Other steps ignore it, but refuse a value of another shape. |

The unit artifact holds `release-unit.tar`, a tar of the construction
directory's files (an artifact does not keep file modes), and may hold the
unit's receipts as top-level `.json` files. Every `fork-release-publish` run
that reaches the publisher uploads its receipt, even when it fails, as the
artifact
`fork-release-receipt-<run-id>-<attempt>`. The script downloads the unit
artifact and, for each run in `receipt_runs` that is a completed
`fork-release-publish` run on `main` (its workflow path bare or suffixed
`@main`, never another ref), its receipt artifacts. It refuses a receipt list
that holds a line break or a tab. The publisher then
reads exactly the receipts whose digests the dispatch names and verifies each
on read. Nothing else carries receipt content: a receipt that no artifact
holds cannot be named. `.github/workflows/fork-release-construct.yml` produces
the `fork-release-unit` artifact (`release-unit.tar` plus
`construction-receipt.json`) for `stage` (see Construction workflow and receipt
above); producers for the native, route, and public-download receipts and the
restricted receipt channel remain outside this change (#106).
`scripts/fork_release_publish_test.py` pins both workflows, their wrapper
scripts, the construction receipt producer, and the publisher's artifact and
receipt interfaces.

An artifact expires after 90 days, and construction cannot replace an expired
unit once the version's tag or draft exists: it refuses to construct a version
that has either. So retain the exact `release-unit.tar` and every receipt a
later step names outside workflow artifacts while the stable catalog names the
release, that is, until a later promotion supersedes it, not only until
promotion passes: repairing a promoted release that loses an asset (Recover)
restores it with the retained unit's bytes, and the `promote` rerun after that
repair takes the same receipts. When the
unit artifact or a receipt artifact has expired, upload the retained files
unchanged as a unit artifact from a run in this repository, with the receipts
as top-level `.json` files, and dispatch with that run's ID and the original
manifest and receipt digests; the publisher accepts only files that match
those digests. Leave out of `receipt_runs` every run whose receipt artifacts
have expired, since downloading them fails the dispatch and the new unit
artifact carries those receipts; when none remains, omit `receipt_runs`. If
the retained files are lost, reconcile the release with its inventory:
construction cannot resume the same release. The examples below are ordinary
dispatches, whose `receipt_runs` name runs with live receipt artifacts.

Before each `publish` dispatch, confirm that immutable releases are off for the
repository, whether set on it or enforced by its owner, with
`gh api repos/nisavid/computer-use-linux/immutable-releases` and a credential
that has admin read access to the repository (for a fine-grained token, the
Administration permission, read). Only a `200` answer with `"enabled": false`
shows them off; `"enabled": true` shows them on. A `404` or `403` does not
show them off. GitHub's reference documents `404` for "not enabled", but
observed answers differ: with the owner's credential this repository answered
`200` with `"enabled": false`, and a credential with read access alone got
`404` from another repository, so a `404` cannot tell "off" from a caller
without admin read. Treat a `404` or `403` as unread, and confirm with such a
credential, or in the repository's settings, before dispatching. A published
immutable release cannot be returned to draft, and
its assets cannot be changed or deleted, so neither the publisher's revert nor
the repairs by hand under Recover can work. While they are on, do not dispatch
`publish`: escalate for a recorded maintainer decision.

```sh
gh workflow run fork-release-publish.yml --repo nisavid/computer-use-linux --ref main \
  -f step=stage -f unit_run_id=<run-id> -f manifest_sha256=<reviewed-digest> \
  -f receipt_sha256=<construction-digest>
gh workflow run fork-release-publish.yml --repo nisavid/computer-use-linux --ref main \
  -f step=promote -f unit_run_id=<run-id> -f manifest_sha256=<reviewed-digest> \
  -f receipt_sha256="<publication-digest> <public-download-digest> <account-route-digest> <catalog-route-digest>" \
  -f receipt_runs=<publish-run-id> -f stable_preimage=<commit-or-absent>
gh workflow run fork-release-publish.yml --repo nisavid/computer-use-linux --ref main \
  -f step=promote -f unit_run_id=<run-id> -f manifest_sha256=<reviewed-digest> \
  -f receipt_sha256="<publication-digest> <public-download-digest> <catalog-route-digest>" \
  -f receipt_runs=<publish-run-id> -f stable_preimage=<commit-or-absent>
```

The first `promote` dispatch above is for a two-route release; the second is for
a catalog-only release, which takes only the declared `catalog` route receipt.

These limits hold until a live run observes otherwise:

- A tag that publication creates with the workflow token starts no workflow,
  and `ci.yml`'s release jobs keep their upstream repository guard.
- A protection rule on `latest-stable` that the workflow token cannot satisfy
  makes `promote` fail; the publisher does not change it.
- Whether GitHub treats a release published with `make_latest: "false"` as
  latest when no other release is latest is unobserved. `publish` then fails
  closed, after its publication write. When another release exists, mark it latest,
  then dispatch `publish` again, which verifies the published release without
  writing and records the publication receipt. That rerun reads back and does
  not wait on `main`'s workflow files, so workflow changes may land on `main`
  meanwhile. When no other release exists,
  as for the fork's first release, the selection cannot be cleared that way:
  `publish` stays failed and promotion is withheld until a recorded maintainer
  decision. The publisher prescribes no remedy for that case.
- The effect step runs the script with `exec`, and the script `exec`s the
  publisher, so the publisher is the step's process and receives the runner's
  cancellation or timeout signal. Whether the runner sends a signal the
  publisher can catch, and waits long enough for it to write its `unknown`
  receipt, is unobserved.
- Stage sends a content type for each asset, by its role, and no check reads
  it back. Whether GitHub serves an asset's downloads with the content type it
  stores for the asset, and whether that content type can change after upload,
  is unobserved.
- Whether GitHub's live answer to the publication update carries the
  release's complete asset list is unobserved; its OpenAPI description marks
  the list required, and the stub's answer carries it. If live GitHub omits
  it, every publication ends `unknown` with no revert unless the asset listing
  shows the same change on two reads, which is still returned to draft, and the
  first live run shows that.
- Whether an asset's digest can read as null right after its upload, and
  later as the asset's SHA-256, is unobserved. The publisher reads the bytes of
  an asset with a null digest, and judges a digest against the manifest alone,
  never against the draft receipt's copy, so either reading of a correct asset
  passes.
- Whether GitHub's reads of a release's assets converge within the poll
  window. The asset agreement rule compares every read that carries them, but
  if every read GitHub returns leaves out an asset, no client can see it. The
  publisher assumes the reads converge within the poll window, and the first
  live run checks that.
- A published release's target as GitHub reports it after publish's readback
  is unobserved: `promote` does not judge it.
- Whether a launcher outside this repository reads the fork's
  `/releases/latest` is unobserved; nothing in this repository does, apart
  from the publisher's own check.
- The run fields that select receipt artifacts (`path`, `head_branch`, and
  `status` of a workflow run), and the stub's fidelity to the release and asset
  endpoints, are checked against live GitHub on the first live run.

### Recover

After a `fail` or `unknown` receipt, or an interrupted run, read the
destination back and compare it with the manifest and the last receipt before
any further write. `observe` reads the release, tag, and assets. For each
release it shows the asset listing, and the asset IDs and names that the
releases listing's record (`listing_assets`) and the release's own record
(`endpoint.assets`) list: `null` when a record lists none, and `"malformed"`
when its list does not hold assets with an ID and a name. So it shows every
read the asset agreement rule judges apart from GitHub's answer to an update,
and a next action that names `observe` to compare asset lists names only what
it shows
(`test_observation_shows_the_asset_list_of_every_read_publish_compares`). It
does not read `refs/heads/latest-stable`: read that ref back with
`git ls-remote` and compare it with the authorized preimage and the promotion
commit that the run's receipt records (`identities.promotion_commit`, bound
before any push).
Dispatching `promote` again with the same preimage is a retry, not a read: it
verifies a ref already at the promotion commit without a write, and pushes a
ref still at the preimage. With no receipt (SIGKILL), or one that records no
promotion commit, that retry is the route: nothing else derives the commit
without a write.
After an unknown `stage` result, read the draft and its assets back with
`observe`, run locally; a workflow change on `main` does not block it.
When it shows the draft with assets missing, or the complete draft, which
still needs the passing draft receipt that only `stage` issues, run `stage`
again: it resumes a partial upload by uploading only what is missing, and it
verifies a complete draft without a write and records the draft receipt. When
it shows no release for the tag and the receipt records no draft-creation
write, run `stage` again: it creates the draft. Every `stage` run refuses while
`main`'s workflow files differ from the candidate's, and its next action is
then to cut a new candidate from `main` and requalify it. After a
draft-creation write without a release ID
(`sent` or `unknown`), or a `stage` run that left no receipt at all (SIGKILL,
so whether it sent the write is unknown), wait at least a minute, and stage
again only if a second `observe` still shows no release: the write may have
applied while the listing lags. If a second draft names the tag later, use
the way out below. When the receipt reports a created draft (with a release ID)
that the listing did not show, wait until `observe` shows that draft before
staging again: staging while it is invisible creates a second draft. If it
never shows there, read that release ID back by its own endpoint: a release
that no longer names the manifest's tag (another writer retagged it) gets the
escalation, with its visibility unchanged. Run `stage` again only after that
read, made with a credential that has push access to the repository, returns
404, and returns it again on a second read. Until then, do not run `stage`
again. A
`starter` asset holds no bytes; after reading it back, remove it by hand, then
stage again. An asset with different bytes stays exposed and needs
reconciliation and a new identity, never a replacement.

A draft-creation write that applied but was not recorded can still surface
after the second read, as a second draft for the tag. The extra draft is
never published: while the listing shows two releases naming the tag, `stage`,
`publish`, and `promote` each refuse, and a `publish` whose write has already
been sent
fails. The way out is by hand:

1. Run `observe`: it lists every release that names the tag, with its
   release ID and whether it is a draft.
2. Keep the receipted release: the one the latest passing draft receipt
   names. When no passing draft receipt names either draft, either may be
   kept; the other is usually empty.
3. Have the repository owner, or someone with push access, delete the other
   draft by its release ID, outside the publisher. Immediately before the
   delete, read that ID again
   (`gh api repos/nisavid/computer-use-linux/releases/<id>`), and delete it
   (for example with
   `gh api -X DELETE repos/nisavid/computer-use-linux/releases/<id>`) only
   while it is still a draft, names the manifest's tag, targets the candidate,
   and holds no asset that a receipt names. Otherwise leave it and escalate for
   a recorded maintainer decision. GitHub offers no conditional delete, so an
   edit between that read and the delete is not seen. The repository owner has
   accepted that window, from the fresh read by release ID to the delete, done
   by hand right after that read by someone with push access; Residual windows
   records it. The publisher never deletes a release.
4. Run `observe` again and confirm that only the kept release names the tag.
5. Dispatch again the step that refused or failed:
   - While the kept release is still a draft, run `stage` again. It
     reconciles the kept draft, verifies its assets before writing anything,
     uploads only what is missing, and issues the draft receipt that
     `publish` then takes.
   - Once the kept release is published (`publish` failed after its write
     because a second release named the tag, or `publish` or `promote`
     refused after publication), dispatch that `publish` or `promote` again:
     a `publish` rerun verifies the published release without a write, and
     `promote` proceeds. `stage` refuses a published release, since it
     changes only a draft. A `publish` that failed because the tag was
     replaced or no longer peels to the candidate needs the tag reconciled
     first, as the next paragraph describes.

After an unknown or failed `publish` result, dispatch `publish` again: a
release that reads as published with the receipted assets is verified without a
write, whatever workflow changes `main` has taken meanwhile. A release that
still reads as a draft needs the write, which refuses while `main`'s workflow
files differ from the candidate's; its next action is then a new candidate cut
from `main` and requalified. The exception is a `publish` that failed because
the tag was replaced during publication or no longer peels to the candidate
(its receipt says to reconcile the tag, and that promotion is withheld):
dispatching it again cannot recover it, since a rerun refuses such a tag, or a
missing one, and cannot pass. Reconcile the tag first, by hand: have the
repository owner, or someone with push access, restore it outside the
publisher, which never moves a tag. When the draft receipt records a tag,
restore that tag object. When it records none, publication created the tag at
the candidate and no receipt names the object it made: recreate the tag at the
candidate commit. Then dispatch `publish` again; it verifies the release
without a write, and its receipt records the tag it reads. When the replacement
must stand, the published release no longer matches its receipts: promotion
stays withheld, and the release needs a recorded maintainer decision. A
`publish` that returned the release to draft (`fail`, with `revert-to-draft`
applied) leaves a draft whose assets differ from the draft receipt: reconcile
them by hand. `publish` refuses that draft while its assets differ from the
draft receipt. Once they are exactly the receipted assets again, and the draft
receipt recorded the tag, dispatch `publish` again with the same receipts,
which works only while `main`'s workflow files still match the candidate's;
otherwise, including a draft receipt that recorded no tag (the first
publication created it), run `stage` again and requalify. Once `main`'s
workflow files differ, either rerun refuses, and its next action is a new
candidate cut from `main` and requalified: a new version, while the returned
release's downloads stay withdrawn. Restoring them otherwise needs a recorded
maintainer decision. When GitHub did not
acknowledge the publication, that `fail` says another writer may have published
the release: it is reconciled with the manifest the same way before it is
published again. A `publish` whose next action is to read the assets back and
compare them with the draft receipt (its revert withheld because no read, or no
two reads, confirmed a change: a second read that agreed with the draft
receipt, showed another change, failed, or was interrupted, among others) needs
the assets read back first, and is not made a draft before that: when they
match the draft receipt and the release reads as published at both its own
endpoint and the releases listing, dispatch `publish` again to verify the
publication without a write; when they match and it reads as a draft, it was
returned to draft, and the rule for a returned draft below decides: the same
receipts only when the draft receipt recorded the tag, and otherwise `stage`
again and requalification; when they differ, treat it as below.
Any other `publish` that ended `unknown` around the revert, unless its next
action escalates, or a rerun that
found the published assets differing, needs the release made a draft by hand
first, while it still shows the release ID this run recorded, the manifest's
tag, and the candidate as its target; a record that does not may now serve
another release: leave its visibility alone and escalate for a recorded
maintainer decision. Every route back to a draft ends at the same receipt rule:
a revert that GitHub acknowledged, a revert whose answer was lost, and a draft
made by hand. Once the draft's assets are exactly the receipted ones again,
dispatch `publish` again with the same receipts only when the draft receipt
recorded the tag. When it recorded none, the first publication created the tag,
so run `stage` again and requalify: `publish` on that receipt refuses with no
write and says so. An approved asset deleted and uploaded again is not the
receipted one even with the same bytes, since its ID is new: that draft also
needs `stage` again and requalification, and `publish` refuses it with no
write. A release that still reads as published with the receipted
assets needs none of this: dispatch `publish` again to verify it without a
write, as above. When the release reads as immutable, or a revert was
refused while immutable releases were on, neither the draft state nor the
assets can be repaired: keep promotion withheld and escalate for a recorded
maintainer decision instead. A `promote` that failed after its push because an
asset was missing or differed, or a promoted release that later loses an asset,
leaves the stable catalog naming a release that cannot serve it. Read the
release back with `observe`. Restore a missing asset by hand, outside the
publisher, with exactly the manifest's bytes from the retained release unit
(same name, same bytes, so the manifest's digest still holds), then dispatch
`promote` again with the same preimage: it verifies the ref without a write and
checks the assets again. An asset that cannot be restored with those bytes
needs a recorded maintainer decision; the publisher never moves the stable ref
back. A `promote` that failed after its push because the tag no longer is the
tag object that the publication receipt records needs that tag object restored
by hand, outside the publisher; then dispatch `promote` again with the same
preimage, which verifies the ref without a write and checks the tag and the
assets again. After an unknown push, read the ref back with `git ls-remote` and
compare it with the authorized preimage and the promotion commit that the
receipt records (`identities.promotion_commit`). When it is one of the two and
the authority for that preimage still holds, retry by dispatching `promote`
again with the same preimage: a ref that already is the promotion commit is
verified without a write. With no receipt, that retry is the route. After a "ref moved"
result, read the ref and obtain authority for its current preimage before
promoting again. After a refused push that left the ref at its preimage (a
branch rule or a hook refused the update), resolve that cause, then dispatch
`promote` again with the same preimage. A workflow change on `main` after
publication needs no recovery: `publish`'s readback and `promote` record it and
proceed. A catalog tree that holds workflow files needs a new unit.

`python3 scripts/fork_release_publish_test.py` is the publisher's regression
test. It constructs a real unit from a stub runtime and a fixture allocation
receipt, runs every operation against an in-process stub of the GitHub
endpoints and local Git remotes, and checks the workflow's permissions, guards,
inputs, and pins, and that the documented invocations parse. It reaches no
GitHub host.
