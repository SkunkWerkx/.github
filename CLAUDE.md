# HyperForge — notes for agents

`README.md` is the design record: the pipeline, the conventions, the Rust core recipe and
the ledger of lessons paid for in red runs. Read the relevant part before changing a
workflow. This file holds what the code alone won't tell you.

## Blast radius

- Everything here ships to HyperUuid, HyperCast and HyperTabular, which call it at `@master`:
  a Forge merge reaches every consumer's next run at once, and breakage it causes is fixed
  forward. Each release run resolves master to one commit (`referenced_workflows`), checks
  the Forge out at it as `.hyperforge` and records it in the inventory as `forge_sha`;
  recovery needs master unchanged since the packaging run, so never merge here while a
  release is in flight anywhere.
- A change must keep the consumers' current workflows working until they move, or merge in
  lockstep with their PRs; prove it on a consumer's PR CI before merging here.
- Reusable workflows check out their own revision (`job.workflow_sha`) into `.hyperforge`
  and call local actions as `./.hyperforge/.github/actions/...`; actions find the Forge's
  scripts through `github.action_path`. A bare `./.github/...` resolves to the caller's
  repo, not this one.
- Identity rule: a *reusable workflow* runs under the Forge's OIDC identity (its
  attestations verify with `--signer-repo SkunkWerkx/.github`; nuget.org, PyPI and RubyGems
  Trusted Publishing reject it). A *composite action* runs in the caller's job and keeps the
  caller's identity. Anything that publishes, or that a consumer must verify with `--repo`
  alone (the gems, the inventory, the release attestation), is a composite action in the
  consumer's `release.yml`; anything that only builds, commits or checks can be a reusable
  workflow.
- Each consumer describes itself in `.github/hyper.json` (`hyper_config.py` is the schema
  and the derived defaults: library names per RID, the Swift bundle, the Go and Swift target
  sets, the Ruby ABIs and platform gems, the version files, the export rule and the ABI
  probe). Every action, reusable workflow and script reads names from it; nothing else may
  hard-code a consumer's name. Inside a composite action `secrets` and `vars` do not exist
  and `inputs.*` means the action's inputs, so they arrive as inputs and every `run` names
  its `shell`.

## Names that are load-bearing

- crates.io Trusted Publishing is registered against each consumer's `release.yml`: crates.io
  matches the OIDC token's `workflow_ref` claim, which names the top-level calling workflow,
  never the reusable `hyper-publish-crate.yml` it calls (rust-lang/crates.io,
  `crates/crates_io_trustpub/src/github/claims.rs`). Renaming a consumer's `release.yml`
  breaks its crates.io publishing until the publisher is registered again. crates.io is the
  one registry whose first version is published by hand: `crate-placeholder/` pushes a
  yanked `0.0.1` by token, and Trusted Publishing takes over from the next version. npm is
  the same per package (the root and the eight platform packages), first published by the
  owner with a granular token.
- The `publish` jobs of `hyper-publish-crate.yml` and `hyper-publish-maven.yml` are
  load-bearing by name (below), and every consumer calls the files by path; don't rename or
  split those files or jobs.
- The NuGet push must stay in each consumer's `release.yml`: nuget.org validates the
  executing workflow file, which for anything in here is the Forge.
- `package_preparation.py` proves "no earlier upload was attempted" by matching the
  consumers' job names (`pack-crates / publish`, `maven-publish / publish`) and the publish
  step names in run history. A renamed job makes recovery refuse every fresh upload; a
  renamed publish step is worse, because the check then silently stops seeing it.
- The tests extract and run step scripts by their `- name:`. Renaming a step breaks them.

## Publishing is irreversible

- crates.io, Maven Central, NuGet, RubyGems and npm never let a version be replaced. Attest
  before upload, upload only the attested bytes, never repack at publish time, never retry
  an HTTP mutation blindly, and write the receipt before the request (the
  `package_preparation.py` header).
- The release is two deliberate acts: the tag push packs, attests (build provenance and the
  release attestation, `docs/predicates/release-v1.md`), preserves and proves every
  Trusted Publisher exchange without uploading; `gh workflow run release.yml --ref vX.Y.Z
  -f prepared_run_id=<tag run>` publishes from the preserved bytes through the recovery
  path, so every release exercises recovery. `publish` inputs and the `inputs.publish ==
  'true'` gates are what keep the tag run from uploading; the contract tests hold every
  mutation step to them.
- The finalizer writes the GitHub Release from the CHANGELOG's `## [X.Y.Z]` section
  (`release_notes.py`); `release_guard.py record` refuses a tag whose CHANGELOG lacks it, so
  the failure comes before anything publishes.
- Release and recovery steps: `docs/release-runbook.md`.

## No leg builds a language runtime

A leg takes the runtime its platform packages (setup-php, setup-python, a Homebrew tap, an Alpine
package, a container image), or there is no leg and no artifact for that platform. The PHP
osx-x64 leg compiled an x86_64 PHP from source under Rosetta and was retired on 2026-10-31 for
it (`php_ext_package.py` has the receipt; `test_no_leg_builds_a_php_runtime` pins the rule).
Cross-building the library and testing it under Rosetta is a different thing and stays.

## Modes

`mode: pr` skips everything only a release needs (attestations, the second Ruby ABI,
osx-x64, native wheels, ruby.wasm, ext-php-rs). Release-only work gates on
`inputs.mode != 'pr'`; a PR run must sign nothing. In the per-binding family below, `pr`
runs one leg, linux-x64 unless a binding's riskier boundary is elsewhere: `hyper-core.yml` compiles
the core and runs its suite, each binding runs its suite through the corpus, Swift on `xcode-27`
(osx-arm64) and PHP on ZTS. A core change lints Rust and runs every suite; a binding change lints
and runs that binding (the consumer's `pr_changes.py`). `hyper-build-static.yml` builds Swift's one
archive: `cargo cdylib` compiles the same no_std source, so only a target-specific break waits. The
platforms, musl, floors, AOT, packs, smokes, stubs and
export checks wait for the board and a release, which `prepare-release.yml` and a `purpose=board`
dispatch run in full. `hyper-build-wasm.yml`'s `archive`
(default true) switches the browser-wasm archive build off for a pull request that cannot reach
it (the Blazor check skips with it); the WASI, Rust browser and Go wasm jobs run without it.

## The per-binding family: a consumer's PR board

A consumer runs only what a pull request touched by calling the family below, one reusable
workflow per concern, and gating each call on its own change detection; the Forge has no
opinion on the gating, only on what each workflow does. All three consumers run it. Each
artifact name has one producer (two producers of `native-<rid>` fail the upload).

- `hyper-core.yml` (inputs `mode`, `crate`, `project`, `osx_x64`, `musl`, `static_libs`,
  `attest_native`, `c_smoke`): the core on the seven RIDs, `cargo cdylib`, the crate's suite,
  the glibc floor, the cdylib's exports against the C ABI and, with `c_smoke`, the C archive
  assembled from the leg's own libraries and the consumer's `c/smoke/` built against it.
  Uploads `native-<rid>`, osx-x64 in release mode only; attests in release mode.
- `hyper-core-checks.yml`: the core's source-level checks (the
  ABI parity, release-check, the corpus oracle, semver, the MSRV, no_std, no-panic, big-endian,
  wasmtime) in one job on three hosts (ubuntu x64 and arm64, Windows x64); the x64-only
  steps carry `matrix.arch == 'x64'`. No binding lint lives here.
- A binding's lint is not a job. Each `hyper-test-<binding>.yml` (PHP's is
  `hyper-build-php-extension.yml`) takes `lint`, false by default, and runs the formatter and linter
  on one leg (linux-x64, macOS for Swift) after its toolchain and before its suite, so a pull
  request sets a toolchain up once. Callers pass the classifier's `lint_<binding>` on a pull request
  and nothing off one: what reached master has been linted. Go takes `linters` instead (`none`,
  `core`, `fast`, `sweep`): `core` is the committed-core regeneration check, the one check a core
  change must not skip; `fast` adds gofmt, go vet and revive; `sweep` adds the cross-compile sweep
  and the race run off a pull request. `hyper-core.yml`
  takes `lint` the same way: rustfmt, clippy (bare metal and the extra targets included), actionlint
  and the C lint on its linux-x64 leg, for a pull request that moved the core or `.github/`.
  `hyper-core-checks.yml` lints nothing.
- Only a `purpose=release` dispatch attests (`github.event.inputs.purpose`, the event's, since a
  reusable workflow has no such input): the tail is the one reader of a native's provenance.
- `hyper-test-<binding>.yml`, eight of them (csharp, java, typescript, ruby, python, r,
  swift, go): the binding's suite on the five desktop hosts, the two musl RIDs through
  `musl-suite` where the binding has a musl story (not R; Swift's is `swift-static-suite`,
  folded into its Linux legs), and an osx-x64 job in release mode. Each downloads only what
  it loads: `native-<rid>` for the bindings that load the shared library, `static-libs` for
  the ones that link it, nothing for Python, TypeScript, R and Go. Java's musl legs build the
  JNI shim alone through `musl-native` with `core: "false"`. The binding inputs are
  one vocabulary across the family (`test_hyper_test_bindings.py` holds each name to its type
  and default), toggles on by default; there is no `rids` input. Uploads are
  `aot-report-<rid>`, `jni-<rid>`, `node-<rid>` and `ruby-native-<rid>-<abi>`.
- A desktop leg's steps are not in its workflow. `hyper-core.yml`'s `core` job and each
  `hyper-test-<binding>.yml`'s `test` job check out, download what the leg loads, and call one
  composite action, `suite-<name>` (core, csharp, go, java, python, r, ruby, swift,
  typescript), which holds the toolchain, the companion fetch, the lint, the build and the
  suite, so that a second caller can run the same steps. In a suite every input is a string: a
  workflow's boolean is compared (`inputs.lint == 'true'`), never read as a truth value, where
  `'false'` is true. The tests read a job through `workflow_steps.py`, which puts a suite's
  steps back where the call is, in the calling job's words (`matrix.rid`, `inputs.lint`), so a
  step is found by its `- name:` wherever it lives; `test_workflow_steps.py` holds the rules
  that make that reading sound. Load a workflow in a test with `workflow_steps.workflow` or
  `.text`, never `yaml_lite.load` on its text: that sees one `uses:` where the steps were.
- `hyper-build-php-extension.yml` is one job per platform, not per zip: its `build` job calls
  `php-ext-leg` once per slot (`matrix.slots[N]`, from `php_ext_package.py jobs`), each slot
  one PHP minor and thread safety set up over the last, with its own artifact, attestation
  and `php-dist/<artifact>/`. The workflow has `php_ext_package.SLOTS` calls, since a step
  cannot loop; a test holds the two equal. `workflow_steps` splices the first call's steps
  (they read `matrix.slots[0].minor`) and leaves the later calls as the steps they are.
  `php_ext_package.py matrix` still lists every build, one entry each: `companion_map` and
  the inventory count zips, not jobs.
- A board does not call the family job by job. `hyper-board.yml` is one job per platform (`leg` on
  the five desktop RIDs, `leg-musl`, `leg-osx-x64`, and `go-big-endian`): the core, then Go, Java,
  TypeScript, R, Python, C#, Swift and Ruby, then the RID's wheels. It is generated: never edit
  it. Change the source job in `hyper-core.yml`, a `hyper-test-<binding>.yml` or
  `hyper-build-wheels.yml` and run `python3 .github/scripts/board_gen.py --write`
  (`test_hyper_board.py` fails on a stale file). `board_gen.py` holds the order, the timeouts and
  the gating: a step runs unless the core or an earlier step of its own binding failed. A fetch
  keeps its source's `leg`, so `companion_map.py` has no board entries. A consumer's `ci.yml`
  gates `core` and every `test-<binding>` to pull requests and calls `board` off one, with
  `board-php` beside it (`hyper-build-php-extension.yml` again, every platform);
  `hyper-build-wheels.yml` takes `native_wheels: false` there.
- `hyper-pie-acceptance.yml` follows PHP: one `install` job per platform, calling `pie-install`
  once per slot.
- `hyper-test-c.yml` gains `smokes` and `lint` (both default true): the board passes false
  for both, since `hyper-core.yml` smokes each archive on the leg that built it and
  `hyper-core-checks.yml` lints the consumers; `pack` alone runs.
- `musl-native` gains `core` (default `"true"`): `"false"` builds and uploads only the JNI
  shim, so a musl test leg never produces a second `native-<rid>`. `musl-suite`'s script
  takes an empty library directory for `go` alone.
- Runner labels in this family are explicit, never `-latest`: `ubuntu-26.04`,
  `ubuntu-26.04-arm`, `xcode-27`, `windows-2025-vs2026`, `windows-11-vs2026-arm` (the last
  two are in `.github/actionlint.yaml`); the shape tests (`test_hyper_core.py`,
  `test_hyper_core_checks.py`, `test_hyper_lint.py`, `test_hyper_test_bindings.py`) pin it.
  The toolchains those images ship are used where they are the current release (Rust,
  Python, Node, Go, .NET, the JDKs, Swift on Linux and macOS), and
  a step asserts the version where the leg depends on it.

## Companions

A consumer with a `companions` block (HyperTabular, on HyperCast) tests every board but a
`purpose=release` dispatch against a pinned companion commit and run (the spec,
`docs/superpowers/specs/2026-11-01-companion-pins-design.md`; the runbook's "Moving a
companion pin" and "Release order"). What that asks of a change here:

- The mode comes from the event (`hyper_mode.py`, `MODE_RELEASE` in `if:`s), never from
  `inputs.purpose`, which is empty inside a reusable workflow; a test greps for it.
- Every board job that resolves the companion runs `fetch-companions` first, with its `leg`;
  a new leg, matrix value or artifact name goes into `companion_map.py`, and a job that
  resolves without fetching goes into `NO_FETCH` (`test_companion_workflows.py`) with its
  reason. A renamed upload fails `test_companion_map`, not a consumer's run.
- A container or interpreter that installs afresh reads `.companions/env` (through
  `companion_container.sh` or its own guard) and proves its origin inside; a new one joins
  `ISOLATED_ENVIRONMENTS` or `INLINE_CONTAINERS_EXEMPT`.
- A cache that could hold the companion is keyed with `fetch-companions`' `commit` output
  when `active` is `'true'`, job-local or off; Go's and npm's are content-addressed. The test
  fails on a cache step it doesn't know.
- A leg runs the Forge's companion scripts with `fetch-companions`' `python` output
  (`"$FETCH_PYTHON"`), or a Python leg's own setup-python interpreter, never `python3`: on a
  Windows runner without setup-python that may be missing or the WindowsApps alias (`plan.sh`
  resolves a real 3.11+, and without one a leg with no block still passes). Any other `python3`
  in a Windows-capable job joins `WINDOWS_PYTHON3` (`test_companion_workflows.py`) with why it
  never runs there bare.
- Only `hyper-companions.yml` declares `HYPER_COMPANION_APP_KEY`.

## Bun and npm

Bun installs, runs scripts on every TypeScript leg, builds the native addons and packs (those builds
and `npm_package.py` run the napi CLI with `--bun`, or its shebang takes the leg's Node; the WASI build
still runs on Node, and `pack-npm` sets up no Node). Node and npm come in for `npm publish` alone, in
`publish-npm`, because Bun has no OIDC trusted publishing or provenance (oven-sh/bun#15601,
oven-sh/bun#22423), and in a consumer's npm scenarios; Node also runs the suites, since it is the
runtime the packages ship for. Every install site and the wiring still accept a `package-lock.json`
(`if [ -f bun.lock ]`, `bun_lock.present`, which also packs such a package with npm), so the Forge
could merge before the consumers moved and a pinned companion commit from before the move still packs.
Drop that branch, with its tests, once every consumer's master and pin carry `bun.lock`.

## Fail fast: the newest binding runs first

The rule applies to any job that runs several bindings in sequence, which is `hyper-board.yml`'s
legs: `board_gen.py`'s `SOURCES` is the order. Order a toolchain's PATH edits with
later steps in mind: setup-r keeps Rtools off PATH (`windows-path-include-rtools: false`) because
on Windows its MSYS `usr/bin` would otherwise lead PATH for every later step, and GNU tar
there broke setup-dotnet's extraction.

## Versions and floors

- Each language's primary toolchain is its current release; check endoflife.date rather
  than assuming. The only exceptions, each commented where it is pinned: a real platform
  constraint, or a deliberate older floor shipped beside the primary and dropped at its EOL.
- Floors follow upstream support and match across all three repos; raise them together.
- Every third-party `uses:` is pinned to a commit SHA with its version as a trailing
  comment (a test enforces it, in workflows and in `action.yml` files alike). Dependabot
  bumps them monthly in one grouped PR, after a 7-day cooldown; `dtolnay/rust-toolchain` is
  ignored there and refreshed by hand to the head of its `stable` branch. A Dependabot PR
  only runs `validate.yml`; the consumers' next runs are where it proves itself.
- Every binding's tool pin (ruff, revive, SwiftLint, PHP, Ruby, JDK, actionlint, wasmtime)
  lives in the `hyper-test-<binding>.yml` that uses it or in `hyper-core-checks.yml`; a pin
  that appears in two of them carries the same value in both. `validate.yml` repeats the actionlint pin for the Forge itself. wasmtime is a release tarball checked against its SHA-256; Dependabot does not
  see it, so its version and checksum are bumped together by hand.

## Writing docs here

- When a red run teaches something, add a ledger row and a comment at the workflow step
  that pays for it.
- Byte counts, run IDs, dates and benchmark figures are point-in-time receipts. Don't
  refresh them without re-measuring. `docs/superpowers/` is a historical record.
- Don't paste real commit SHAs into prose or examples (write `<A>`, `<B>` or `<forge-sha>`).

## Validating

`validate.yml` runs `python3 -m unittest discover -s .github/scripts -p 'test_*.py'` and
actionlint (pinned version, flags in the workflow). It runs on pull requests that touch
`.github/**` or `docs/**` and on pushes to master that touch `.github/**`. actionlint never reads an `action.yml`; `test_forge_actions.py` is their lint
(a shell on every `run`, pinned `uses:`, the publish gates). Nothing here builds a
platform: real behaviour shows up only in the consumers' release-mode CI and in a real
release.

## Disk

The suites fill a laptop quickly, and scratch checkouts multiply it: one session's scratch folder
reached 99 GB and one container 50 GB, until a 460 GB disk had 117 MB left, Docker's VM went
read-only and other apps failed to save. `.github/scripts/dev_purge.sh` takes that back. It prints
its plan unless given `--yes`, and `--stop` is a separate decision. It never touches tracked files,
untracked source, toolchains, Docker volumes or a scratch folder in use. Delete a scratch checkout
when its run ends. Each consumer's `local-clean.sh`, which `local-core.sh` starts with, runs
`dev_purge.sh --yes --only scratch,docker` on every retry. Never run `--stop` or the caches and
builds parts unasked: `--stop` ends the owner's other sessions.

`dev_purge_hook.sh` is the brake, a Claude Code PreToolUse hook on Bash installed per developer in
`~/.claude/settings.json` (its header has the JSON). Under 50 GB free (`DEV_PURGE_MIN_FREE_GB`) it
refuses every command except those that only inspect or free space. It sees a command before it
starts, so one already running keeps writing, and only Bash passes through it. The hook runs from
this checkout, so a branch without the script turns it off, without an error that stops anything.

## Working with the owner

- The owner drives git. Don't commit, push, tag, open pull requests or dispatch workflows
  unless asked for that step by name; a go on the edits is not a go on git. Leave the work
  in the working tree, verified, and report it.
- Agreeing that an approach is sound, or stating a preference, is a design decision, not
  an instruction to start. Reading to scope the work is fine; edits wait for the go. During
  a release the owner may be acting in parallel: `git fetch` and compare with origin before
  editing.
- Prove everything locally first, installing toolchains under `~` as needed. Every push to
  a PR branch runs the full matrix, so only what cannot run locally goes to CI, and the
  report says which parts those were.
- Fix stale docs, comments and links on sight; that permission is standing. READMEs state
  the current state only, history goes in the CHANGELOG, and README examples are verified
  by hand in the same pass. No CI step for docs.
- A change reaches all nine bindings and the sibling repos in the same pass, with parity
  in behaviour, API and wording. Where a binding can't follow, say why for that binding.
  Never leave a repo half-edited.
- Pre-1.0, a breaking change is a plain CHANGELOG entry under Unreleased; no semver
  callout, no upgrade hand-wringing.
- Install snippets keep `<version>` (Go: `@latest`); a concrete version there is the bug.
- Drafting release notes includes the pre-publish fixes: rename `[Unreleased]`, add the
  bullet for every package the diff touched, then draft from the fixed changelog.
- Never report commit, push or release state from memory; check with git or gh in the same
  turn, or leave it out.
- A verification counts only when its negative control fails. Copy the flags the repo's own
  alias or CI step uses before trusting a check.
- Formatters and their CI checks cover src, tests, benchmarks and smoke tests in every
  language.
- Tags are annotated and signed: `git tag -m "<Project> vX.Y.Z" vX.Y.Z <B>` (`tag.gpgsign` is on,
  so the tag carries the owner's SSH signature); commits are always signed.
- Remove agent worktrees and their branches once the work is in the main checkout;
  `.claude/` is untracked and `git add` picks it up.
