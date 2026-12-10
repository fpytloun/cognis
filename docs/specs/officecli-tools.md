# OfficeCLI executor-native Office tools

Cognis exposes Office document tooling through the `office` tool group. The
public API is curated (`office_read`, `office_get`, `office_query`,
`office_validate`, `office_render`, `office_create`, `office_patch`) and does
not expose raw OfficeCLI shell execution.

## Certified runtime

OfficeCLI is an executor-local capability. Cognis certifies exactly one
release, `OFFICECLI_CERTIFIED_VERSION` in
`packages/executor/src/cognis/tools/executor/officecli/manifest.py`, together
with the SHA256 of its Linux and macOS (x64, arm64) assets. Unknown versions do
not expose Office tools. Runtime executor configuration appends the `office_*`
tools only after the executor has resolved a certified, checksum-verified
OfficeCLI runtime. Static API discovery may list the curated Office tool
schemas for management/documentation, but that does not bypass per-executor
runtime gating. `Dockerfile.executor` installs the same release and Linux
checksums into the general executor image.

The runtime resolver checks the platform, version, and SHA256 hash. If the
certified binary is missing and auto-install is enabled, it downloads only the
pinned release asset into a versioned cache path under
`$COGNIS_DATA_DIR/cache/officecli/<version>/<platform>/officecli`.

Every OfficeCLI subprocess sets `OFFICECLI_SKIP_UPDATE=1`.

## Artifact behavior

Office tools accept either a local `source_path` or `source_artifact_id`.
Artifact bytes are hidden from guardrails; guardrails see only safe metadata
such as filename, MIME type, and size. The executor receives base64 content
after authorization and materializes it into a temporary directory.

Mutating tools work on a temp copy by default and return a new artifact unless
an explicit `output_path`/`publish_artifact=false` behavior is requested. When
artifact publishing is disabled and no output path is supplied, create/patch
handlers write to a persistent executor workspace-relative output path rather
than returning a deleted temporary path. Use `expected_sha256` or
`expected_base_sha256` to reject stale inputs; hashes are computed over the
exact materialized bytes.

## Version bumps

Renovate (`.renovaterc.json`) proposes each new OfficeCLI release as one PR
that updates the version and every checksum in `manifest.py` and
`Dockerfile.executor`, using the `# renovate:` annotations next to the pins, and
merges it on its own once the required checks on `main` pass.

The `OfficeCLI qualification` workflow
(`.gitea/workflows/officecli-qualification.yml`) is one of those required
checks. It runs on PRs that touch the pins or the Office tool code, and Gitea
counts it as passed on PRs it skips. With `COGNIS_OFFICECLI_QUALIFICATION=1` it
runs `tests/unit/test_officecli_tools.py` and
`tests/integration/test_officecli_golden.py`, which:

- download the pinned release through the executor installer and check the
  version, checksum and capability report;
- drive every Office tool handler against the real binary for DOCX, XLSX and
  PPTX (create, every read view, get, query, validate, patch with set, add and
  remove, every render mode) and check the parsed results;
- download the release asset of every platform in the manifest, macOS
  included, and compare it with the pinned SHA256;
- check that `Dockerfile.executor` pins the same version and that its amd64
  and arm64 checksums match the downloaded release assets.

An unavailable runtime fails the workflow instead of skipping. Merge a bump only
after the workflow passes; document any command-shape or output differences in
the PR.
