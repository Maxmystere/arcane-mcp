# Changelog

Entries start at 0.4.0. Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [SemVer](https://semver.org/).

## [3.5.0] — 2026-12-27

### Added

- **Three tools change the other files of a project**, such as `config/app.yml`, and ask you first like every change. They
  need no new permission.
  - `edit_project_file` replaces exact pieces of a text file, or creates a new one. You see the lines that change.
  - `move_project_file` moves or renames one file, never over another one.
  - `delete_project_file` deletes one file or one empty folder, for good.
- An agent can neither write a secret this way nor uncover a hidden one, and only you can change the line it stands in. The
  compose file and `.env` are still changed with `update_project`.

## [3.4.0] — 2026-12-27

### Added

- **`list_project_files`** lists one folder of a project's files with name, type and size, on any host. It needs no new
  permission. Arcane leaves out compose files and `.env` in the main folder, which `get_project_file` reads without
  `path`, and folders such as `.git` or `build`.

### Fixed

- **A file whose content Arcane does not show is no longer passed off as empty**: `get_project_file` now says that it is
  binary, too large, a symlink or a special file.

## [3.3.3] — 2026-12-26

### Fixed

- **An agent that asks for `compose.yaml` or `.env` by name is told how to read them**: `get_project_file` without `path`,
  on any host. Arcane refuses these names with "project configuration is not part of the workspace", which an agent could
  take to mean that the files of a remote host can be neither read nor changed.

## [3.3.2] — 2026-12-26

### Changed

- The question warns when a change removes the default value of a password that is not set in `.env` or as a global variable.

### Fixed

- **An empty default value is no secret**: files with `API_KEY: ${API_KEY:-}` are shown as they are, and an agent can save them.
- Of `DB_PASSWORD: ${DB_PASSWORD:-value}` only the default value is hidden, no longer the reference around it. The agent
  is told that you can override it in `.env`.
- When a project cannot start because of a default such as `${SECRET_KEY_BASE:-CHANGE_ME}`, the message names the variable.
- **A password that starts with `$$`** is hidden, and an agent cannot save one. In commands, `$$NAME` is still a variable,
  also when an environment variable or a label holds the command.

## [3.3.1] — 2026-12-26

### Changed

- The question before a project is recreated says that a stopped project starts, what is lost, and when images are
  downloaded. Where a question lists the services, it says which images are built at every start.
- No answer has a comma any more, since Hermes splits answers at commas.

## [3.3.0] — 2026-12-26

### Added

- **`start_project` can replace all containers of a project** (`recreate`), also unchanged ones, after one question. It
  repairs projects that use the network of another project's container (`network_mode: container:name`) after that one
  was replaced. Until now that took `stop_project` and `start_project`, and two questions.

## [3.2.1] — 2026-12-25

### Fixed

- **Projects with `extra_hosts` can be read, changed and started again.** Every form of it made `get_project`,
  `get_project_file`, `start_project` and others fail with "Arcane's answer could not be read". So did `configs` with
  a `mode`. The file itself was never the problem.

### Changed

- Tested with Arcane 3.5.0.
- The README shows all three timeouts of Hermes. With only the one it named before, a question ran out after 90 seconds.

## [3.2.0] — 2026-12-24

### Fixed

- **A project never starts with `CHANGE_ME` as a password**, not even when the API key may not read global variables, when
  it is written in lower case, comes from a global variable, or stands in a file with several YAML documents. Before, a
  failed check let it start. One that is only mentioned, as in `${DB_PASSWORD:?replace CHANGE_ME}`, no longer blocks it.
- **An agent can no longer replace a password** by an empty value, `true` or `$something`, also not one that refers to
  another variable (`DB_PASSWORD=${OTHER}`), nor save one as a default value (`${DB_PASSWORD:-value}`) or in a comment.
- **Global variables used in `.env` count**: the question shows the image and settings that really start, and passwords
  put together that way are hidden.
- **More secrets are hidden**: default values in compose files, copies of a secret in a container's labels and other
  variables, global variables in what Arcane prints, reasons of failed checks, long warnings, and values below their name
  in files with several YAML documents or that cannot be parsed, also in the question about a change.
- **Errors no longer quote secrets** when a project cannot be stopped, restarted, removed or checked for updates, nor
  lines of a `.env` or compose file that Arcane cannot read.
- **Searching activities and events no longer tells about secrets.** Arcane searches their texts with the secrets in them,
  so an agent could guess one piece by piece from the number of matches. Only the texts without their secrets are matched now.
- **Failures that Arcane notes about an image** and not about the project, such as a failed download, no longer show the
  project's secrets. The reason of a failure is left out when its secrets are unknown: its project was removed, or, if
  it does not name one, any project of the host cannot be read.
- **You are asked again** when the override file changed, or when something else would be cleaned up than what was shown.
  `update_project_images` starts nothing if the project's files changed during the download.
- A folder below `~` is recognized as a host path.

### Changed

- **`create_project` shows the whole compose file** and the variables, not only images and ports.
- **Long lines and lists are shown in full.** If a change is too long for eight parts, the first warning says so.
- An answer counts for 15 minutes instead of 10, as long as the client timeout the README suggests.

### Removed

- **The check for Traefik routers and hosts that are already taken.** It only helped with one proxy, and that is not the
  job of this server. Passwords in `basicauth.users` labels stay hidden.

## [3.1.0] — 2026-12-23

- **Long questions come in parts**, with "Show more" as another answer, instead of leaving lines out. You can only agree
  once you have seen every warning. Parts are short enough for Discord, which cut long questions, warnings included.
- **Changes are easier to read**: they keep their YAML indentation and say where they belong, such as `services > app`.

## [3.0.1] — 2026-12-23

- The value of a variable marked as secret in Arcane is also hidden in logs and commands, whatever its name.
- The image is published as `ghcr.io/maxmystere/arcane-mcp`, for amd64 and arm64.
- A LICENSE file: MIT, as the package said before.
- `get_project` says that its image updates come from the last `check_image_updates`.

## [3.0.0] — 2026-12-23

Rewritten in Go, and much smaller: 26 tools for looking after Compose projects instead of 121 for all of Arcane.
The Python version stays available under the tag `v2.0.0`.

### Changed

- **One image of 19 MB** without a shell or packages, with a health check. No more Python, `pip` or `uv`.
- **Every change asks the user**, not only the risky ones. There are no confirmation tokens and no setting to turn
  the question off. A client without MCP elicitation can read but not change.
- **Questions have choices** where they help: create and start or create only, save or save and apply, keep or
  delete the data, which unused things to clean up.
- **Secrets cannot be revealed**, `reveal_secrets` is gone. Agents write `CHANGE_ME` for a password, and a project
  does not start while one is left.
- **Compose files are checked** for missing variables, Traefik routers and hosts already in use, and settings that
  give control of the host.
- Settings: `ARCANE_MCP_LISTEN` replaces `ARCANE_MCP_TRANSPORT`, `ARCANE_MCP_HTTP_HOST` and `ARCANE_MCP_HTTP_PORT`.
  `ARCANE_BASE_URL`, `ARCANE_API_KEY`, `ARCANE_MCP_HTTP_TOKEN` and their `_FILE` forms stay. All others are gone.

### Removed

- Registries, webhooks, volume backups, volume files, image and network management, the updater, the audit log tool,
  and changes to single containers: those go through their project now.

### Renamed

| 2.0.0 | 3.0.0 |
|---|---|
| `deploy_project` | `create_project` |
| `project_up`, `redeploy_project` | `start_project` |
| `project_down` | `stop_project` |
| `get_project_compose` | `get_project_file` |
| `find_project`, `projects_with_updates` | `list_projects` |
| `get_docker_info` | `get_host_info` |
| `check_system_upgrade`, `trigger_upgrade` | `check_arcane_upgrade`, `upgrade_arcane` |

### Tested

Every tool on a real Arcane 3.4.2, on its own host and through a remote agent, with both versions of MCP elicitation,
including an upgrade of Arcane from 3.4.1.

## [2.0.0] — 2026-12-23

A safer server with smaller answers. Almost every tool's result changed, so read this before upgrading.
The complete list, with the reasons, is in `NOTES.md` ("Breaking changes for CHANGELOG").

**Tested against a real Arcane v3.4.2**, on its local Docker host and through a remote agent: the life of a
Compose project (create, read, start, restart, update, stop, remove), image updates, container and log
reading, prune, monitoring lists, the approval prompt, secret masking. **Not tested on a real server**, only
against the v3.1.1 API description: every other tool (registries, webhooks, volume backups, image builds,
networks, the updater ...), an actual Arcane upgrade, vulnerability data from a real scan, and the HTTP
transport.

### Upgrade in short

- **You see 26 tools instead of all.** Set `ARCANE_MCP_TOOLSET=full` for all 121, or pick your own.
- **Risky actions ask you first**, through your client's MCP elicitation prompt. `ARCANE_MCP_CONFIRM=none`
  runs them at once; `token` keeps the confirmation-token flow.
- **`project_id` is now `project`, `container_id` is now `container`**: a name or an ID.
- **Lists** return `{total, returned, start, limit, has_more, items}` with short items, 50 at most.
- **A failed call is an MCP error** (`isError`), no longer a result with an `error` key.

### Breaking

- **Tool sets.** `ARCANE_MCP_TOOLSET` (`core` | `readonly` | `full` | `none`), `ARCANE_MCP_TOOLS_INCLUDE`,
  `ARCANE_MCP_TOOLS_EXCLUDE`, `ARCANE_MCP_READ_ONLY`. An unknown name stops the server at start.
- **Confirmation.** `ARCANE_MCP_CONFIRM` (`elicit` | `token` | `none`). `operation_hash` is gone. Redeploying
  and updating projects and containers now ask too.
- **Removed tools:** `classify_tool`, `exec_in_container`, `get_container_stats`, `trigger_webhook`,
  `create_volume_directory`, `upload_to_volume`, `delete_volume_file`, `upload_image`, `get_image_export`,
  `download_volume_backup`. Except for `classify_tool`, none of them could work.
- **No credentials in arguments:** `agent_token` is removed everywhere; `create_environment(name, enabled)` and
  `update_environment` also lose `api_url`, since Arcane pairs the agent itself; the registry tools take no `env_id`.
- **Renamed or changed arguments:** `search_images(term)`, `pull_image(image)`,
  `build_image(context_dir, tags, ...)`, `commit_container(repository)`, `create_container` (lists and
  mappings), `get_project_file(path)`; `stop_container` / `restart_container` lose `timeout`.
- **Safer defaults:** `remove_project` keeps files and volumes unless asked; `prune_images` and
  `prune_system` take only dangling images by default; every prune tool starts as a dry run; `run_updater`
  leaves containers excluded from updates alone.
- **Shorter results** for deployments, pulls, builds, prunes and `run_updater`: a summary with an
  `activityId` for `get_activity`. `prune_system` returns `{started, activityId, note}`, since the prune
  has only started by then. Anything above `ARCANE_MCP_MAX_RESPONSE_CHARS` (20000) is shortened.
- **IDs and names** with `..`, surrounding spaces or control characters are refused.

### Added

- `find_project`, `projects_with_updates`, `update_project_images`, `project_up`, a working
  `get_container_logs`, and `update_project(env_content=...)` for the `.env` file.
- Secrets are masked in every result, prompt, error and log; `reveal_secrets=true` shows them and is logged.
- Compose files are checked before saving; the prompt shows risky settings and a diff.
- Optional HTTP transport behind a bearer token (`ARCANE_MCP_TRANSPORT=http`), and secrets from files
  (`ARCANE_API_KEY_FILE`, `ARCANE_MCP_HTTP_TOKEN_FILE`).
- `ARCANE_MCP_DEFAULT_ENV`, `ARCANE_MCP_CONFIRM_WRITES`, `ARCANE_MCP_MAX_LOG_BYTES`,
  `ARCANE_MCP_UPDATE_TIMEOUT`, `ARCANE_MCP_UPDATE_POLL_INTERVAL`.
- An audit log that rotates and holds no secrets.
- Opt-in live tests (`tests/live/`).

### Fixed

- Path traversal: an ID such as `../containers/abc` could reach another Arcane route.
- `create_network`, `create_container`, `commit_container`, `create_volume_backup`, `prune_system` and
  `remove_image(force=true)` sent requests Arcane rejects or ignores.
- Invalid arguments and failures no longer put their values in the log.

## [1.0.0] — 2026-11-19

Targets **Arcane v3** only. Everything below was verified against a live v3.1.1 instance and its
`/api/openapi.json`, not inferred from the release notes.

### Breaking

- **Arcane v2 support is gone.** The v2 routes (`/api/environments/...`) were dropped by upstream in
  3.0.0. If you are still on Arcane 2.x, pin `arcane-mcp==0.4.0` — the last release that speaks v2.
- **Routes moved to `/api/agents/{id}`**, and resource *actions* moved off their sub-paths onto query
  parameters. `POST /containers/{id}/start` is now `POST /containers/{id}?action=start`; project
  down/restart/archive/unarchive/update-services are `POST /projects/{id}?action=...`; project
  up/redeploy/pull is `POST /projects/{id}/deploy?action=...` with a `ProjectDeployOptions` body.
- **Lists paginate internally.** v3 returns 20 items per page; every list tool now walks
  `pagination.hasNextPage` and returns the whole collection in one envelope. `list_projects`
  previously returned 20 of 34 with no way to ask for the rest.
- **Registries are global**, at `/api/registries` (was `/api/container-registries`). Their request
  body changed: `name` → `description`, `password` → `token`, and updates are `PATCH`.
- **`ignore_vulnerability` signature changed**: `(urn)` → `(image_id, vulnerability_id, pkg_name,
  reason="")`. v3 ignores by image + vulnerability + package, and a Trivy URN has no counterpart.
- **`create_webhook` signature changed**: `(name, url)` → `(name, target_type, action_type,
  target_id="")`. v3 webhooks are internal-event targets, not outbound URLs.
- `kill_container` gained an optional `signal`; `stop_container`/`restart_container` keep their
  `timeout` argument but v3 has no timeout parameter, so it is ignored.

### Fixed

- `PUT /system/health` → **HEAD** `/system/health`; `get_system_health` now reports from the status
  code and headers (GET returns 404 in v3).
- `/image-updates/*` → `/images/updates/*`; `check_image_update` takes `imageRef`.
- `/activities/{id}/cancel` → `POST /activities/{id}?action=cancel`.
- Per-agent events: `/api/events/environment/{id}` → `/api/events/agent/{id}`.
- `/vulnerabilities/ignore` → `/vulnerabilities/ignored`, `scanner-status` → `scanner`.
- System bulk actions: `POST /system/containers?action=startall|startstopped|stopall`.
- Upgrade: `POST /system/upgrade/jobs` (JSON, 202) instead of the old streaming endpoint.
- Volume backups: restore is `POST /volumes/{name}/backups/{id}?action=restore`; `force` moved to a
  query parameter. `browse_volume` / `read_volume_file` now use the v3 **workspace** API.
- Project teardown is a plain `DELETE /projects/{id}`; project update is `PATCH`.
- Container auto-update: `/auto-update` → `/autoupdate`.
- **HTTP timeouts**: httpx's 5-second default is replaced with connect 10 s / read 120 s, overridable
  via `ARCANE_HTTP_TIMEOUT`. A remote Arcane or a quiet `docker pull` used to raise `ReadTimeout`
  after the operation had already started.

### Removed (reported as explicit notices, no HTTP request)

These have no v3 equivalent that can be implemented without the workspace-manifest format:
`exec_in_container`, `get_container_logs`, `get_container_stats` (v3 exposes only
`/containers/{id}/logs/download`, a file), `create_volume_directory`, `upload_to_volume`,
`delete_volume_file`, and `trigger_webhook` (v3 has no trigger endpoint).

## [0.4.0] — 2026-11-19

### Fixed

- **Project creation sent the wrong request entirely.** `POST /api/environments/{env_id}/projects`
  has required `multipart/form-data` since Arcane v2.8.0, with two mandatory text parts: `project`
  (a JSON string whose `composeContent` key carries the compose text) and `manifest`
  (`{"fileChanges": []}` for a plain create). Confirmation tokens now record an `encoding` so
  `confirm_operation` replays JSON or multipart correctly; tokens created before this release
  still replay as JSON.
- **Project update sent `compose` instead of `composeContent`,** so the API rejected or ignored the
  compose body.
- **Project teardown called an endpoint that does not exist.** `DELETE /projects/{id}` 404s on v2,
  which exposes `/projects/{id}/destroy`; v3 moved destroy onto the bare DELETE. Both are handled.
- **Five destructive tools handed out an `operation_hash` computed from a different target string
  than the token stored,** so their own confirmation token could never be validated:
  `remove_network`, `remove_volume`, `restore_volume_backup`, `delete_volume_backup`,
  `delete_volume_file`.

### Added

- **Runtime detection of the Arcane major version.** Arcane v3.0.0 renamed `/api/environments` to
  `/api/agents` (upstream PR #4731) and switched project update from `PUT` to `PATCH`; every route
  is now built through one resolver instead of hardcoded strings, so a single build works against
  both majors. Detection reads `GET /api/version` once per process and falls back to v2 without
  caching if the probe fails. `ARCANE_API_VERSION` overrides detection (`"2"`, `"3"`, `"v3.1.0"`).

### Changed

- Test suite moved to the proposal/confirm flow with request-body assertions, and gained coverage
  for version detection and encoding replay. 98 tests pass; the suite was 14 failed / 11 errors at
  this commit's parent.

### Known issues

- Volume and project file browsing still target the pre-v2.8.0 `/browse` endpoints, which were
  replaced by the `workspace` API. `browse_volume`, `read_volume_file`, `create_volume_directory`,
  `upload_to_volume`, `delete_volume_file` and `get_project_file` return 404 on current Arcane
  releases. Fixing them needs the workspace upload manifest, which is the same machinery as project
  create, so it is tracked separately rather than patched here.

### Acknowledgements

- **[@obstschale](https://github.com/obstschale)** — issue #2. The report correctly traced the
  failure to a transport-level content-type rejection and proposed carrying the encoding on the
  token, which is what this release does. The `422 cannot read multipart form` detail is what made
  the root cause findable.
- **[@czer323](https://github.com/czer323)** — issue #1. The rename was only half the story (the
  create endpoint had no top-level compose key to rename, because the whole request shape had
  changed), but the report pointed at the right functions and got the trail started.
