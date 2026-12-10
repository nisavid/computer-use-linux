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
  identity rules/results. A synthetic manifest uses an explicit
  `synthetic: true` and null allocation receipt, and is ineligible for publishing.
  A real manifest uses `synthetic: false` and a verified allocation receipt.
- `build`: `builder_revision`, `toolchain`, `locked_inputs` with immutable
  identities/digests, `runtime_inputs`, and reproduction inputs.
- `profile`: `architecture: "x86_64"`, `session: "wayland"`,
  `compositor: "KDE KWin"`, and supported claims/limits.
- `runtime`: binary name, actual reported full version, size, SHA-256, and
  immutable fork release-asset repository/tag/name/download identity.
- `assets`: complete expected published asset list with unique names, roles,
  sizes, and SHA-256 digests. Roles cover the runtime, account ZIP, catalog
  package, and any selected checksum artifact. The manifest itself is bound
  by its external digest and is excluded from its own hashed asset list.
- `packages`: `account_zip` and `catalog`, each with package SHA-256,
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

## Required receipt observations

| Kind | Required observations |
| --- | --- |
| allocation | Complete inventory and preimage, chosen identity/reason, serialization, recheck, reservation or allocation result, unchanged-retry binding. |
| construction | Source/build identities, equivalent frozen-input reproduction, runtime reported version and digest, both package inventories/permissions, independently bundled pins, review and validation evidence. |
| native | Runtime digest, claimed behavior matrix, actual compositor/portal/toolkit/layout/targets/backend, isolated target/decoy and independent effect observations, retained failures and cleanup. |
| draft | Release ID and draft state, exact tag/source and complete asset provider identities/digests, authenticated retrieval, construction prerequisite. |
| route | Route/client and stored full version, package/materialized inventory, launcher/downloaded runtime digest, discovery, actual execution, changed-version update and prior version, draft overrides/limits, immutable remote transport where applicable. |
| publication | Existing release ID, public state, unchanged tag/assets/manifest, GitHub latest disabled, draft/native/route prerequisites and observed result. |
| public-download | Ordinary launcher path with fresh caches and no override, anonymous public asset retrieval/digest, executed runtime, both routes' relevant results. |
| promotion | Required passing receipts, observed stable-ref preimage, intended immutable catalog commit, guarded result and final ref/content readback. |
| recovery | Original operation and uncertain/partial result, observed provider/ref/account identities, intended-versus-observed classification, remaining missing steps, current authority. |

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
cannot read a host file through one; that check is not confinement (#76).
`construct` exports the candidate under its temporary directory (`TMPDIR`, or
else Python's default temporary directory), so keep that on a filesystem or
directory that neither folds case nor normalizes names. The builder does not
detect one that does. On it, distinct candidate directories can merge into one,
and a hostile candidate can make the export create files, directories, and links
through one of the candidate's own links, possibly outside the export, before
`construct` refuses.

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
policy for each package, both notices included, and the launcher. With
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
  A synthetic manifest also has a null `inventory_sha256`; both route results
  are `synthetic-unallocated`. A real construction consumes a passing
  `allocation` receipt with a null `manifest_sha256`. Its `identities` must
  bind `candidate_commit`, `incorporated_baseline_sha256`, `numeric_version`,
  `full_version`, `inventory_sha256`, `routes` for exactly `account_zip` and
  `catalog`, and `destinations`. Each route is an object with exactly `rule`,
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
  distinguishes it, with `+` percent-encoded in the download URL. The packages
  are `computer-use-linux-<full-version>-account.zip` and
  `computer-use-linux-<full-version>-catalog.zip`.
- **Archives.** Entries are stored uncompressed in bytewise path order, with
  explicit directory entries, 1980-01-01 timestamps, and Unix modes: 0755 for
  directories and the launcher, 0644 otherwise. Links are rejected. The account
  ZIP's root is the plugin root. The catalog ZIP's root holds
  `.claude-plugin/marketplace.json` and `plugins/computer-use-linux/`. Both
  packages add the repository `LICENSE` and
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
  is a construction output, not a release asset.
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
construction, as **Publication state** above requires. `diff -r` compares the
runtime, both ZIPs, the manifest and its `.sha256` file, and the catalog bundle
byte for byte, and reports any file present in only one directory;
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
