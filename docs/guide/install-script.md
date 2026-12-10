# Install Script

The quickest way to run Cognis on one Linux or macOS machine:

```bash
curl -fsSL https://cognis.run/install.sh | sh
```

The script installs the controller with Mnemory and Intaris, creates your admin
account, and connects the same machine as an executor under its host name. It
never uses sudo, sends no telemetry, and keeps existing settings and data when
you run it again. Read it first at <https://cognis.run/install.sh>.

## Methods

| Method | When | What runs |
|---|---|---|
| Native, Homebrew | macOS with Homebrew, when `cognisrun/tap` has every formula the install needs | `cognis-controller`, `mnemory`, `intaris` and `cognis-executor` as `brew services` |
| Native, uv | Linux with `systemd --user`, or macOS when Homebrew is missing or cannot install it yet | the same PyPI packages as `uv tool` installs, run by `systemd --user` units or launchd agents |
| Docker | Docker Engine or Desktop with Compose v2 | the published release images with Compose |

Native is the default where it works, because agents can then use your own
files and tools. With a native executor, agents act as you on this machine and
Intaris checks every tool call against the request. With Docker, the executor
runs in a container and sees only the folder you share.

The script offers only methods that work on the machine. Homebrew counts only
when every formula the install needs is published: in the local tap if
`cognisrun/tap` is tapped, on GitHub otherwise. The check reads files only and
never taps or updates anything. Until the controller, Mnemory and Intaris
formulas are published, a Mac with Homebrew installs the controller stack with
uv; an executor-only install already uses the `cognis-executor` formula. The
Homebrew path turns on by itself once the formulas are published. If the tap is
tapped but older than the formulas, run `brew update` first. On Homebrew 7 and
later, the script trusts exactly the formulas it installs
(`brew trust --formula`), which `brew services` and `brew upgrade` need.

When both native and Docker work, the script asks. Without a terminal it uses
native. If `uv` is missing, the uv method installs it with Astral's installer
and says so.

A first install refuses a data directory that already has content, for
example `~/.cognis` from a development controller; choose another with
`--dir`. An executor that was set up on the machine before (for example with
`brew install cognis-executor` for another controller) is left untouched: the
script neither starts, reconfigures nor removes it.

## Options

Pass options through `sh -s --`:

```bash
curl -fsSL https://cognis.run/install.sh | sh -s -- --help
```

| Option | Environment | Meaning |
|---|---|---|
| `--controller` | | Install only the controller, Mnemory and Intaris |
| `--executor` | | Install only an executor for an existing controller |
| `--method native\|brew\|uv\|docker` | `COGNIS_INSTALL_METHOD` | Choose the method |
| `--dir PATH` | `COGNIS_DIR` | Data directory (native `~/.cognis`, Docker `~/cognis`) |
| `--hostname NAME` | | Executor name (short host name by default) |
| `--admin-email EMAIL` | `COGNIS_ADMIN_EMAIL` | First admin account |
| | `COGNIS_ADMIN_PASSWORD` | Its password; there is no flag for it |
| `--data-dir PATH` | | Docker: folder the executor may use, for example `$HOME` |
| `--data-access ro\|rw` | | Docker: read-only (default) or read-write |
| `--controller-url URL` | `COGNIS_CONTROLLER_URL` | Executor only: controller address |
| `--token TOKEN` | `COGNIS_EXECUTOR_TOKEN` | Executor only: connection token |
| `--version vX.Y.Z` | `COGNIS_VERSION` | Release, latest by default |
| `--yes` | | Never ask; use options, saved answers and defaults |
| `--dry-run` | | Print the plan and stop |
| `--uninstall` | | Remove services and programs, keep data |
| `--delete-data` | | With `--uninstall`, also delete data and settings |

Ports come from `COGNIS_PORT` (8080), `MNEMORY_PORT` (8050) and `INTARIS_PORT`
(8060). Native services listen on `127.0.0.1` only.

With every answer given, the script runs without questions:

```bash
export COGNIS_ADMIN_PASSWORD='…'
curl -fsSL https://cognis.run/install.sh | sh -s -- --yes --admin-email you@example.com
unset COGNIS_ADMIN_PASSWORD
```

Without a password the script prints a one-time setup link instead of creating
the account, and the executor is added later with `--executor`. A missing
required answer stops the script with the name of the option; it never waits
for input it cannot read.

## Add a machine as an executor

In Cognis, open **Settings → Executors**, add an executor with the machine's
name and generate a token. Then, on that machine:

```bash
export COGNIS_EXECUTOR_TOKEN='…'
curl -fsSL https://cognis.run/install.sh | sh -s -- --executor --controller-url https://cognis.example.com
```

The script checks the connection before it finishes. Use `--method docker`
with `--data-dir` to give a containerized executor one folder.

## Layout

Native installs keep everything in a few places:

| Path | Contents |
|---|---|
| `~/.config/cognis/install.env` | Answers from the installer; re-runs and upgrades reuse them |
| `~/.config/cognis/controller.env`, `mnemory.env`, `intaris.env` | Service settings, written once and never replaced |
| `~/.cognis/` | Data: SQLite databases, local vector storage, artifacts, logs in `logs/` |
| Executor configuration | `~/.config/cognis-executor/config.json` (Linux), `~/Library/Application Support/cognis-executor/config.json` (macOS) |
| Services | `brew services`; or `~/.config/systemd/user/cognis-*.service`; or `~/Library/LaunchAgents/run.cognis.*.plist` |

Mnemory and Intaris use SQLite and embedded Qdrant storage in their data
directories, so no database or Qdrant server is needed.

## Search and vectors

Search works from the first start. Mnemory and the Intaris session search keep
a keyword tier that needs no model. Their vector tiers are configured by the
installer (embedded Qdrant on native installs, the Compose Qdrant server on
Docker) and wait for an embedding model.

They get that model from Cognis, not from their own settings: Mnemory asks for
`routes/mnemory_embedding` and Intaris for `routes/intaris_embedding`, both
through the Cognis inference API with their companion tokens. Both routes
inherit **Companion embedding**, so choosing an embedding model in onboarding
or in **Settings → Routing** turns on semantic memory recall and semantic
session search at once, without running the installer again or restarting
anything. Intaris embeds new session records from then on and retries records
from the last few minutes. Older records stay keyword-only until you reindex
them (`POST /api/v1/search/reindex` on Intaris).

Knowledge bases use the separate **Embedding** route and their own vector
store:

- Docker uses the Compose Qdrant server. In this release the controller checks
  the **Embedding** route only when it starts, so restart it once after you
  choose the model (`cd ~/cognis && docker compose restart cognis`).
- Native installs need a controller with embedded Qdrant support
  (`COGNIS_KNOWLEDGEBASE_QDRANT_PATH`). The installer turns it on by itself
  once the installed controller supports it: run the installer again after an
  upgrade. Until then knowledge bases are disabled on native installs; set
  `COGNIS_KNOWLEDGEBASE_VECTOR_BACKEND=qdrant` and
  `COGNIS_KNOWLEDGEBASE_QDRANT_URL` in `controller.env` to use a Qdrant server
  instead.

Embedding dimensions must match the stores. The defaults are 1536, the size of
`text-embedding-3-small`. Changing the model of a populated store needs the
migration in [Inference API](inference-api.md).

Docker installs keep their Compose files, `.env` and the executor token in
`~/cognis`. Change the shared folder by running the script again with
`--data-dir` and `--data-access`.

## Upgrade and restart

These commands are safe for agents in the running instance to use on the
machine's own executor:

| Method | Upgrade | Restart |
|---|---|---|
| Homebrew | `brew update && brew upgrade cognis-controller mnemory intaris cognis-executor` | `brew services restart cognis-controller mnemory intaris cognis-executor` |
| uv, Linux | `uv tool upgrade --all` | `systemctl --user restart 'cognis-*'` |
| uv, macOS | `uv tool upgrade --all` | `launchctl kickstart -k gui/$(id -u)/run.cognis.<name>` for `controller`, `mnemory`, `intaris`, `executor` |
| Docker | run the install script again | `cd ~/cognis && docker compose restart` |

Restart the executor last, because an agent runs these commands through it.
