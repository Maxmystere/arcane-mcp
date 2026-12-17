# Arcane v3.1.1 API notes (ground truth for arcane-mcp)

Everything here was verified against one of two sources, never from memory:

* **Spec** — `docs/arcane-openapi-v3.1.1.json`, generated from the
  `getarcaneapp/arcane` source at tag `v3.1.1` (`go run ./cmd/main.go openapi -f json`
  in `backend/`). 326 paths. `info.version` reads `dev` because it is a source build.
  Spec paths have **no `/api` prefix** (the `servers` entry adds it); this document
  writes the full `/api/...` path.
* **Go** — the Arcane source at the same tag. References are
  `path/from/repo/root.go:line`.

No live Arcane server was available, so nothing below was observed on the wire.
Where behaviour depends on runtime data (e.g. which name a given project ended up
with) this document says what the code does and stops there.

The tables in "List endpoints" are generated from the spec; do not hand-edit them —
`tests/spec_utils.py` answers the same questions programmatically
(`load_spec().query_params("GET", "/agents/{id}/projects")`).

## 1. Answers to the Phase 1 questions

### 1.1 `GET /projects`: is `name=` supported? Does `search` match the project name?

**Yes to both, in v3.1.1.**

* `name` is declared on `ListProjectsInput` (`backend/internal/project/handler.go:52`,
  spec: `GET /agents/{id}/projects` query `name` — "Filter by exact project name
  (comma-separated for several)").
* It is an **exact, case-sensitive** match: `pagination.ApplyFilter(query, "name", ...)`
  (`backend/internal/project/service.go:2662`) builds `name = ?`, or `name IN (?)`
  when the value contains a comma (`backend/pkg/pagination/db_utils.go:13-21`).
  It matches the `name` column only — not `composeName`, not `dirName`.
* `search` is a substring match (`LIKE %term%`) over **`name`, `path`, `status`,
  `dir_name` and tag names** (`backend/internal/project/service.go:2663-2669`).
  It does **not** look at `compose_project_name`. Case sensitivity of `LIKE` is the
  database's (SQLite: case-insensitive for ASCII; PostgreSQL: case-sensitive), so a
  resolver should compare case-insensitively client-side after fetching.
* `status` and `name` filter in SQL; `updates` and `label` are applied in memory
  over the container snapshot, and in that mode `limit` is clamped to 1..100
  (default 20) (`service.go:2671-2676`; accessors in
  `backend/internal/project/children/listing/service.go:575-612`).
* `updates` compares against `updateInfo.status` (`has_update`, `up_to_date`,
  `error`, `not_pulled`, `unknown`; computed in `service.go:2600-2616`). With
  `updates=has_update` (and no `tags` filter) the result can also contain
  **untracked compose projects** discovered from running containers
  (`isDiscovered: true`, `service.go:2725-2738`) — those have no usable project ID
  for deploy actions.
* `archived`: default excludes archived projects; `true` = only archived, `all` = both.
* `updateInfo` is filled in on normal list pages too (`service.go:2761-2764`), so a
  compact list can show `hasUpdate` without an extra call.

### 1.2 Which field holds the compose project name? How could `ar-sync-in` relate to `sync-in`?

A project row has three name-like fields (`backend/internal/project/model.go:27-37`,
exposed as `types.Project` in `types/project.go`):

| API field | DB column | What it is |
|---|---|---|
| `name` | `name` | Display name. On discovery it is the **resolved compose project name** (`ResolvedProjectName`), i.e. the compose file's top-level `name:` / `COMPOSE_PROJECT_NAME` from `.env` if set, otherwise the normalized directory name (`service.go:3154-3163`, `children/sync/service.go:312-360`). |
| `dirName` | `dir_name` | The project directory's name on disk. |
| `composeName` | `compose_project_name` | Set **only when** the compose project name differs from the normalized directory name (`children/sync/service.go:358`: `ComposeProjectName: Ternary(proj.Name != "" && proj.Name != normName, &proj.Name, nil)`); empty otherwise. |

"Normalized" is compose-go's `loader.NormalizeProjectName` (lower-case, strip
characters outside `[a-z0-9_-]`; `backend/pkg/projects/discovery.go:287-293`).

How containers are matched to a project
(`backend/internal/project/children/listing/service.go:84-100`): by the
`com.docker.compose.project` label equal to `NormalizeProjectName(name)`, else equal
to `composeName`, else by the compose working-dir label equal to the project path.

What this means for `ar-sync-in` vs `sync-in`:

* **Arcane has no `ar-` prefix anywhere** (searched `backend/` for `"ar-`; nothing).
  There is no prefix rule to strip, and the resolver must not invent one.
* Docker names default networks `<compose project name>_default`, so a network
  `ar-sync-in_default` means the containers' compose project name is `ar-sync-in`.
* The code gives exactly one way for an Arcane project to be *called* `sync-in`
  while its compose project is `ar-sync-in`: the directory (or stored `name`) is
  `sync-in`/`ar-sync-in` and the compose file or `.env` sets the other. Since
  v3.1.1 rewrites `name` to the explicit compose name on sync
  (`service.go:3190-3192`, `946-978`), in a fully synced install one of
  `name`, `composeName`, `dirName` equals `ar-sync-in`. Which one cannot be decided
  without real data.
* **Recommended resolution order** (all code-backed, no guessing): match the
  reference case-insensitively against `name`, `composeName` and `dirName` of the
  candidates returned by `?name=<ref>` and then `?search=<ref>` (search covers
  `name` and `dir_name` but *not* `compose_project_name`); if still nothing, ask
  Arcane which project owns the containers of that compose project:
  `GET /projects?label=com.docker.compose.project=<ref>`
  (label filter: `listing/service.go:603-612`, matches running services only).
* Containers expose the compose project directly: `GET /containers/{id}` →
  `composeInfo.projectName` / `serviceName`; list items carry it in
  `labels["com.docker.compose.project"]`. `GET /containers?groupBy=project` groups
  by it.

`GET /projects/{projectId}` looks up by database ID only (`WHERE id = ?`,
`service.go:657-666`) — a name in that path segment is a 404, which is the failure
the agent hit.

### 1.3 Stop / restart timeout parameter

**There is none.** `POST /agents/{id}/containers/{containerId}` accepts only
`action` (enum `start,stop,restart,kill,pause,unpause`, required) and `signal`
(kill only) (`backend/internal/container/handler.go:88-93`). The service calls
`ContainerStop(ctx, id, client.ContainerStopOptions{})` and
`ContainerRestart(ctx, id, client.ContainerRestartOptions{})` with empty options
(`backend/internal/container/service.go:445`, `:547`), i.e. Docker's default
(the container's `StopTimeout`, else 10 s). The `timeout` argument of
`stop_container` / `restart_container` was removed in Phase 6.

### 1.4 Container create body

`POST /agents/{id}/containers` takes schema `Container`
(`types/container.go:82-118`; `additionalProperties: false`):

* `environment`: **array of `KEY=VALUE` strings**; `env` is an alias used when
  `environment` is empty. A plain string is a 422.
* `labels`: **object** `{key: value}` (Arcane adds `com.arcane.created`).
* `command`: **array of strings** (overrides CMD); `cmd` is an alias used when
  `command` is empty. `entrypoint`: array of strings.
* `name`, `image`: strings, must not be empty (checked by the handler).
* Also: `ports` (`{containerPort: hostPort}`), `volumes` (`source:target[:opts]`
  strings), `networks` (names), `restartPolicy` (`no|always|unless-stopped|on-failure`),
  `user`, `hostname`, `workingDir`, `memory` (bytes), `cpus`, `privileged`,
  `autoRemove`, `tty`, `hostConfig`, `networkingConfig`, `healthcheck`,
  `credentials` (write-only).
* There is **no `start` flag**, and none is needed: the service **always starts**
  the container right after creating it and force-removes it again if the start
  fails (`backend/internal/container/service.go:1806-1811`). So "create and
  optionally start" cannot be offered; `create_container` means create + start.

Since Phase 6 `create_container` sends `command` (split with `shlex`),
`environment` (list) and `labels` (object); 1.x sent `env` and `labels` as raw
strings (both 422).

Container path segments accept a **name or ID**: the handlers pass the segment to
Docker (`GetContainerByReference`, `service.go:1533`; `ContainerStop(ctx, id, …)`).

### 1.5 Is there a usable (non-websocket) logs endpoint?

**Yes, one, without any tail parameter:**
`GET /api/agents/{id}/containers/{containerId}/logs/download`
(`backend/internal/container/module.go:195-203`, handler `handler.go:363-370`).

* No query parameters at all (spec and `GetContainerInput`). It always returns
  **every line Docker retains** (`Tail: "all"`, stdout+stderr, `Timestamps: true`;
  `service.go:2610-2616`).
* Response: `Content-Type: application/octet-stream`,
  `Content-Disposition: attachment; filename="container-<id12>-logs.log"`, plain
  text, demultiplexed (`backend/pkg/handlerutil/handlerutil.go:230-240`). It is a
  streamed body — not JSON, not NDJSON.
* Permission: `containers:logs`.
* So `get_container_logs(tail=N)` **tails client-side** (Phase 6,
  `arcane_mcp/logs.py`): it streams the body, keeps the last N lines in a
  bounded deque and applies the response size budget. The server cannot be asked
  for fewer bytes; for a chatty container the download can be large, so it is
  stopped after `ARCANE_MCP_MAX_LOG_BYTES` (default 50 MB) and the call fails.
* A TTY container's log is passed through raw (`DownloadLogs` skips `StdCopy`
  when `Config.Tty`), so it can carry terminal escape sequences; the tool strips
  them. Remote environments are served too: the route is in the agent command
  table (`backend/pkg/agent/commands.go:37`, `container.logs.download`).
* Live logs are websocket-only: `/api/agents/{id}/ws/containers/{containerId}/logs`
  and `/ws/projects/{projectId}/logs` (`backend/api/ws/proxy_permissions.go:16-46`;
  not in the OpenAPI spec). Same for stats (`/ws/containers/{id}/stats`) and exec
  (`/ws/containers/{id}/terminal`). There is no REST stats or exec endpoint.
* There is no project-level logs download.

### 1.6 Does `/api/agents/{id}/...` with the manager's API key need `X-Arcane-Agent-Token`?

**No. The header should never be sent by this MCP server.**

* The manager authenticates the caller first (`X-Api-Key`), *then* proxies to the
  remote agent (`backend/internal/middleware/environment.go:115-119`).
* It looks up the environment's stored access token itself
  (`accessToken, enabled, err := m.resolver(ctx, envID)`, `environment.go:141`) and
  sets it on the outgoing request: `agent.SetAgentToken(proxyReq.Header, token)`
  (`environment.go:234`), which sets both `X-Arcane-Agent-Token` and `X-Api-Key`
  (`backend/pkg/agent/remenv.go:56-62`). The caller's own `X-Api-Key` and
  `Authorization` are stripped from the forwarded request (`remenv.go:30-36`).
* Environment `0` is the local Docker host (`types/environment.go:117`) and is not
  proxied at all (`environment.go:103`).
* Sending the header is not just useless: on the manager a valid environment
  access token in `X-Arcane-Agent-Token` is itself a credential that authenticates
  as that environment with environment-scoped permissions
  (`backend/internal/auth/handler.go:760-764`, `:1001-1006`), so it can change who
  the request runs as.
* The `Environment` body has no `accessToken` field either (§3, drift) — tokens
  are issued by Arcane through pairing/enrollment
  (`POST /agents/pair`, `/agents/enroll`, `/enrollment-tokens`), not supplied by clients.

→ Phase 5: delete `agent_token` support entirely. **Done** (re-checked against the
source at tag v3.1.1: `environment.go:115-141`, `:234`, `remenv.go:30-62`,
`auth/handler.go:760-764`, `:1001-1006`): no tool, no helper and no stored operation
carries a token, `api_request` sends no per-request headers, and there is no
environment variable for one.

## 2. Conventions

### 2.1 Pagination envelope

Paginated lists return `{"success": true, "data": [...], "pagination": {...}}`
plus, per endpoint, `counts` (containers, volumes, networks), `groups`
(containers with `groupBy`), `warnings` (volume backups) or `maxImageUploadSize`
(images). `failedEnvironments` appears only on multi-environment requests.

`PaginationResponse`:

| field | type | notes |
|---|---|---|
| `currentPage` | integer | Current page number (1-indexed) |
| `grandTotalItems` | integer | Total number of items without filters |
| `hasNextPage` | boolean | Whether another page exists after this one |
| `itemsPerPage` | integer | Number of items per page |
| `totalItems` | integer | Total number of items in the current filtered set |
| `totalPages` | integer | Total number of pages |

* Paging is **offset based**: `start` (0-based item offset, default 0) and `limit`
  (default 20; 50 for activities). `limit <= 0` falls back to the default;
  `limit=-1` means "all" for the in-memory paginators
  (`backend/pkg/pagination/reflect.go:50-53`). No general server-side maximum was
  found, except the 100 cap on projects when `updates`/`label` is used (§1.1).
* Endpoints with `includeTotal` (events, activities, volume backups) return
  `totalItems = -1` and `totalPages = -1` unless `includeTotal=true`; rely on
  `hasNextPage`.
* `sort` takes a column name, `order` is `asc`/`desc`.
* **Not paginated** (return `{"success", "data": [...]}` and ignore/reject
  `start`/`limit`): `GET /agents/{id}/webhooks` (no query params at all),
  `GET /agents/{id}/updater/history` (`limit` only),
  `GET /agents/{id}/events` (`type`, `limit`).

### 2.2 Request bodies

Arcane uses one type per resource for reads and writes. Schemas are
`additionalProperties: false`:

* an **unknown** field → 422 `unexpected property` (Huma v2.40 `validate.go:858-876`);
* a **`readOnly`** field in a request is accepted and ignored (`validate.go:803-806`);
* `required` lists in the spec include read-only fields; only the writable ones
  matter for a request.

### 2.3 Actions

Lifecycle actions are a query parameter on the resource, not a sub-path:

| Request | `action` enum |
|---|---|
| `POST /agents/{id}/containers/{containerId}` | `start, stop, restart, kill, pause, unpause` (+ `signal` for kill) |
| `POST /agents/{id}/projects/{projectId}` | `down, restart, archive, unarchive, updateservices` (+ repeated `services`) |
| `POST /agents/{id}/projects/{projectId}/deploy` | `up, redeploy, pull`; optional body `ProjectDeployOptions {pullPolicy: missing\|always\|never, forceRecreate, build, removeOrphans, recreateVolumes}` |
| `POST /agents/{id}/system/containers` | `startall, startstopped, stopall` |
| `POST /agents/{id}/networks/{networkId}` | `connect, disconnect` (body `{containerId, ...}`) |

`redeploy` **already pulls** the project's images before recreating
(`backend/internal/project/service.go:1919-1926`; a pull failure is logged and the
redeploy continues), so "update images" = one `deploy?action=redeploy` call; a
separate `pull` first is only needed to fail fast on pull errors.

`DELETE /agents/{id}/projects/{projectId}` takes an optional body
`{removeFiles, removeVolumes}`. **Without a body `removeFiles` defaults to `true`**
(`backend/internal/project/handler.go` `DestroyProject`:
`mo.PointerToOption(kit.FromPtr(input.Body).RemoveFiles).OrElse(true)`), and
`DestroyProject` then removes the whole project directory
(`project/service.go:1843-1848`, `RemoveAll` on the project path) after compose
down; `removeVolumes` defaults to `false`. A client that wants to keep the files
must send `{"removeFiles": false}`.

`POST /agents/{id}/projects/{projectId}?action=updateservices` is **not** "re-apply
the compose file": the handler (`handler.go:466-481`) calls
`UpdateProjectServices(..., ServiceUpdateOptions{Services, DiscoverTags: true})`,
which looks up newer image tags (`updates.ImageChanges`), **writes them into the
compose file** (`saveProjectServiceImages`, `service.go:1194-1207`) and then pulls
and recreates the services (activity type `auto_update`). Optional query parameter
`services` (`query:"services,explode"`, repeated) limits it to some services.

Image update types (`backend/internal/imageupdate/model.go:65-68`): `digest` (same
tag, new image), `tag` (a newer tag exists), `local`, `not_pulled`. A successful
pull clears `hasUpdate` only for `digest` records
(`image/service.go:589` -> `imageupdate/service.go:963-1040`
`MarkImageRefUpToDateAfterPull`); a `tag` update needs `updateservices`.

Untracked compose projects: `GET /projects?updates=has_update` appends rows for
compose projects Arcane found on the host but does not manage, with
`id: "compose:<name>"` and `isDiscovered: true`
(`project/children/listing/service.go:474-486`). That value is not a project ID
(`GET /projects/compose:x` is a 404); only the updater accepts it
(`updater/service.go:452`, `resourceIds` of `POST /updater/run`).

Project `status` (`project/children/listing/service.go:148-173` `ProjectStatus`):
`running` only when **every** runtime service is `running`/`up`; `partially running`
when some are (a one-shot service that exited keeps a project there for good);
otherwise `stopped` or `unknown`. `DELETE /agents/{id}/containers/{containerId}`
takes `force` and `volumes` as query params. `DELETE /agents/{id}/images/{imageId}`
takes `force` as a query param and **no body**.

### 2.4 Endpoints that answer with `application/x-json-stream`

Only handlers that call `httpx.SetJSONStreamHeaders`
(`backend/pkg/httpx/request.go:18-21`) stream NDJSON. In v3.1.1 that is exactly:

| Endpoint | Go |
|---|---|
| `POST /agents/{id}/projects/{projectId}/deploy?action=up\|redeploy\|pull` | `backend/internal/project/handler.go:371-419` → `streamProjectOperation` (`:324-369`) |
| `POST /agents/{id}/projects/{projectId}/build` | `handler.go:890` |
| `POST /agents/{id}/projects/{projectId}/jobs/{jobName}/run` | `handler.go:922` |
| `POST /agents/{id}/images/pull` | `backend/internal/image/handler.go:308-323` |
| `POST /agents/{id}/images/build` | `image/handler.go:368-380` |

The spec declares **no content type** for these 200 responses (Huma
`StreamResponse`), so the spec alone cannot tell you; this list comes from the Go
source. Stream shape: a first line `{"activityId": "...", "type": "activity"}`,
then progress/log lines, then exactly one of `{"done":true}` or
`{"error":"<message>"}` (`backend/pkg/activity/handler.go:140-171`).
HTTP status is 200 even when the operation fails — the failure is the `error` line.

Everything else is plain JSON, including `POST .../updater/run`,
`POST .../system/prune`, `POST .../system/upgrade/jobs` and
`POST .../volumes/{volumeName}/backups`. The last one answers **202** with
`{success, data: VolumeBackupEntry}` — the backup is queued as an activity
(`volume/children/backup/handler.go:152-164` → `service.go:1193-1224` `StartBackup`),
the entry has `status: "running"` (`types/backup.go:276-278`: `running`,
`succeeded`, `failed`) and an `activityId`. Read as a stream (1.x) the record was
lost; `create_volume_backup` reads it as JSON since Phase 6.
Other non-JSON responses: `text/event-stream` on `GET /stream` and
`GET /agents/{id}/system/upgrade/progress`; `application/octet-stream` downloads
(`.../logs/download`, `.../backups/{id}/download`, `.../workspace/file/download`,
`.../images/{name}/export`, `.../vulnerabilities/export` (CSV)). Of these only the
log download has a tool (`get_container_logs`, streamed); `get_image_export` and
`download_volume_backup` parsed an archive as JSON and were removed in Phase 6.

### 2.5 Request shapes checked in Phase 6 (spec and Go source, v3.1.1)

| Request | What it takes | Evidence |
|---|---|---|
| `GET .../images/search` | query `term` (not `query`); asks the Docker daemon to search Docker Hub (`ImageSearch`, at most 25 results); answer `{success, data: [{name, description, starCount, official, automated}]}` | `image/handler.go:80-83`, `image/service.go:684-707` |
| `POST .../images/pull` | `{imageName, tag?, auth?, credentials?}`; the reference pulled is `imageName:tag` unless `tag` is empty, or is `latest` and `imageName` already contains a colon | `types/image.go:296-304` `GetFullImageName`, `image/handler.go:308-311` |
| `POST .../images/{name}/tag` | `{repository, tag?}`; target is `repository[:tag]` | `image/handler.go:195-215`, `image/service.go:606-617` |
| `POST .../images/build` | `BuildRequest`: `contextDir` required (a directory on the Arcane host or a git URL), `tags` is a list, `dockerfile` is a **path**, inline text is `dockerfileInline`; `load` puts the image into the local daemon (the UI sends `load: true` for the local provider) | `image/handler.go:368-371`, `build/service.go:298-314`, `frontend/src/lib/components/action-buttons.svelte:514-519` |
| `POST .../images/upload` | `{uploadId}` (required) of a finished upload session — not a file. No tool | `image/handler.go:541-549` |
| `POST .../networks` | `{name, options: {driver, internal, attachable, labels, ipam, ...}}`; no top-level `driver` | `network/handler.go:50-53, :141-153` |
| `POST .../projects/{id}/deploy?action=up` | `ProjectService.DeployProject`: compose up with the stored file — images pulled / built when missing (pull policy from the options, the project or the `defaultDeployPullPolicy` setting, else `missing`), containers that diverged are recreated (`RecreateDiverged`), orphans removed only for GitOps projects or with `removeOrphans`. `redeploy` is `PullProjectImages` + the same deploy | `project/handler.go:382-392`, `project/service.go:1353-1437, :1885-1932`, `pkg/projects/coordinator.go:42-93`, `pkg/projects/cmds.go:128-132` |
| `PATCH .../projects/{id}` | `name`, `composeContent`, `envContent`, `overrideContent`; **only the submitted fields are applied** (`SubmittedFields`), so `{envContent}` alone replaces the `.env` and leaves the compose file | `project/handler.go:701-737`, `project/service.go:3244-3390` |
| `GET .../projects/{id}/compose` | the project with `composeContent` **and** `envContent` (`IncludeComposeContent`, `IncludeEnvState`); `envContent` is omitted when there is no `.env` | `project/handler.go:653-660` |
| `GET .../projects/{id}/workspace/file` | query `relativePath` names the file; without it the path is the project directory → 400 "workspace path is a directory". The compose, override and `.env` files are "not part of the workspace" (403) | `project/children/workspace/service.go:69-76, :171-189`, `pkg/projects/workspace.go:9-24` |
| `POST .../updater/run` | body `UpdaterOptions {dryRun, forceUpdate, type, resourceIds}`; see §3 "Scoped runs" | `types/updater.go:28-35` |

## 3. Updater

| Endpoint | Purpose |
|---|---|
| `GET /agents/{id}/updater/status` | What is updating **right now**. No schedule. |
| `GET /agents/{id}/updater/history?limit=50` | Past auto-update records (not paginated). |
| `POST /agents/{id}/updater/run?automatic=` | Run the updater; body `UpdaterOptions`; returns `UpdaterResult` (JSON). |
| `POST /agents/{id}/updater/projects/{projectId}/check` | Re-check one project's images; returns `ProjectUpdateInfo`. |
| `GET /agents/{id}/projects/{projectId}/updates` | The project with fresh `updateInfo`. |
| `GET /agents/{id}/images/updates/summary` | Counts: `totalImages`, `imagesWithUpdates`, `digestUpdates`, `errorsCount`. |
| `GET /agents/{id}/projects/counts` | Includes `updatesAvailable` (active projects with a pending image update). |

#### `GET /api/agents/{id}/updater/status` — get-updater-status

No query parameters.

Response schema `ApiResponseUpdaterStatus`: top-level keys `data` (UpdaterStatus), `environments` (array<EnvironmentDataUpdaterStatus>?), `failedEnvironments` (array<EnvironmentFailure>?), `success` (boolean)

Item schema `UpdaterStatus`:

| field | type | notes |
|---|---|---|
| `containerIds` | array<string>? |  |
| `projectIds` | array<string>? |  |
| `updatingContainers` | integer |  |
| `updatingProjects` | integer |  |

**The schedule is not in `/updater/status`.** It is available from the jobs API:

* `GET /agents/{id}/jobs/schedules` → `JobScheduleConfig.autoUpdateInterval`, a
  cron expression (default `0 0 * * *`,
  `backend/internal/scheduler/auto_update_job.go:13,22-24`).
* `GET /agents/{id}/jobs` → `jobs[]`; the entry with `id == "auto-update"` has
  `schedule`, `nextRun`, `enabled`, `lastRun`, `lastSuccess`, `lastError`.
* The job only runs when settings `autoUpdate` **and** `pollingEnabled` are true
  (`auto_update_job.go:25-27`; `GET /agents/{id}/settings`).

`JobScheduleConfig`:

| field | type | notes |
|---|---|---|
| `autoHealInterval` | string |  |
| `autoUpdateInterval` | string |  |
| `dockerClientRefreshInterval` | string |  |
| `environmentHealthInterval` | string |  |
| `environments` | array<EnvironmentDataJobScheduleConfig>? | Per-environment job schedules behind a multi-environment response |
| `eventCleanupInterval` | string |  |
| `expiredSessionsCleanupInterval` | string |  |
| `failedEnvironments` | array<EnvironmentFailure>? | Environments whose results are missing from a multi-environment response |
| `imageAutoPatchInterval` | string |  |
| `pollingInterval` | string |  |
| `scheduledPruneInterval` | string |  |
| `vulnerabilityScanInterval` | string |  |

`JobStatus`:

| field | type | notes |
|---|---|---|
| `canRunManually` | boolean |  |
| `category` | string |  |
| `children` | array<JobStatus>? |  |
| `currentRun` | SchedulerRun |  |
| `description` | string |  |
| `enabled` | boolean |  |
| `id` | string |  |
| `isContinuous` | boolean |  |
| `lastError` | string |  |
| `lastRun` | SchedulerRun |  |
| `lastSuccess` | string |  |
| `managerOnly` | boolean |  |
| `name` | string |  |
| `nextRun` | string |  |
| `prerequisites` | array<JobPrerequisite>? |  |
| `schedule` | string |  |
| `settingsKey` | string |  |
| `workerHealth` | SchedulerWorkerHealth |  |

#### `GET /api/agents/{id}/updater/history` — get-updater-history

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `limit` | integer | 50 |  |  | Number of history entries to return |

Response schema `ApiResponseListAutoUpdateRecord`: top-level keys `data` (array<AutoUpdateRecord>?), `environments` (array<EnvironmentDataListAutoUpdateRecord>?), `failedEnvironments` (array<EnvironmentFailure>?), `success` (boolean)

Item schema `AutoUpdateRecord`:

| field | type | notes |
|---|---|---|
| `createdAt` | string |  |
| `details` | map<string,any> |  |
| `endTime` | string |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `error` | string |  |
| `id` | string |  |
| `newImageVersions` | map<string,any> |  |
| `oldImageVersions` | map<string,any> |  |
| `resourceId` | string |  |
| `resourceName` | string |  |
| `resourceType` | string |  |
| `startTime` | string |  |
| `status` | string |  |
| `updateApplied` | boolean |  |
| `updateAvailable` | boolean |  |
| `updatedAt` | string |  |

`resourceType` is `container` or `project`; `resourceId`/`resourceName` identify
it. Records have **no project field** for container updates and their `id` is not
an activity ID (activities of type `auto_update` are the cross-reference:
`GET /agents/{id}/activities?type=auto_update`).

`UpdaterOptions`:

| field | type | notes |
|---|---|---|
| `dryRun` | boolean |  |
| `forceUpdate` | boolean |  |
| `resourceIds` | array<string>? |  |
| `type` | string |  |

`UpdaterResult`:

| field | type | notes |
|---|---|---|
| `activityId` | string |  |
| `checked` | integer |  |
| `duration` | string |  |
| `endTime` | string |  |
| `failed` | integer |  |
| `items` | array<UpdaterResourceResult>? |  |
| `restarted` | integer |  |
| `skipped` | integer |  |
| `startTime` | string |  |
| `success` | boolean |  |
| `updated` | integer |  |

`UpdaterResourceResult`:

| field | type | notes |
|---|---|---|
| `details` | map<string,any> |  |
| `error` | string |  |
| `newImages` | map<string,string> |  |
| `oldImages` | map<string,string> |  |
| `resourceId` | string |  |
| `resourceName` | string |  |
| `resourceType` | string |  |
| `status` | string |  |
| `updateApplied` | boolean |  |
| `updateAvailable` | boolean |  |

#### What `dryRun` really does (read in the source, not observed live)

`POST /agents/{id}/updater/run` with `{"dryRun": true}` is a preview that pulls
nothing and recreates nothing. Evidence, Arcane v3.1.1 and its updater engine
`kit.getarcane.app/updater` v0.12.4 (`backend/go.mod:102`):

| Where | What happens with `DryRun` |
|---|---|
| `backend/internal/updater/handler.go:50-56` | body field is passed on as `UpdaterOptions.DryRun` |
| `backend/internal/updater/service.go:358-364` (`applyBatch`) | handed to the engine: `s.engine.ApplyPending(ctx, updater.Options{Force, DryRun, IgnoreSettingsExclusions})` |
| engine `types.go:16-18` | "DryRun reports what would be updated without pulling or recreating anything." |
| engine `apply.go:133-136` (`applyUpdatePlan`, image-wide records) | `if opts.DryRun { return StatusSkipped, "" }` — before `ImagePuller.PullImage`; nothing becomes `StatusUpdated`, so `RestartContainersUsingOldImages` is not reached and no record is cleared (`!plan.pulled`) |
| engine `targeted.go:306-317` (`pullTargetPlans`, container / tag records) | each planned container is reported as `StatusSkipped` with `UpdateAvailable: true`, `OldImage`, `NewImage`, and un-marked for restart; `targeted.go:111` skips `executeRestartPlans`; `targeted.go:132` skips `ClearImageUpdateRecord` |
| engine `container.go:103-113` (`UpdateContainer`, only with `resourceIds`) | reported as `StatusSkipped` before the pull |
| `service.go:374-379` | the orphaned-record cleanup is skipped |

So in a dry-run result an item with `status: "skipped"`, **no `error`** and a
`newImages.main` is something a real run would update (`updateAvailable` is
`true` on the container path and unset on the image-wide path); an item that is
`skipped` **with** an `error` is one the run leaves alone, the `error` being the
reason (excluded, unmanaged, immutable reference ...). `updated` / `restarted`
are 0.

It is not free of side effects on Arcane's side, which is why the tool does not
treat it as a read: it takes the update lock (`acquireUpdate`, a run in
progress makes it fail), starts an `auto_update` activity with metadata
`{"dryRun": true}` (`service.go:266-276`), writes two `auto-update` events
(`service.go:344-351`, `:381-390`) and **one updater-history row per item**
(`RunRecorder.RecordUpdateRun`, engine `results.go:42-47` →
`service.go:1803-1819`) with status `skipped`.

#### Scoped runs (`type` + `resourceIds`; read in the source, not observed live)

With `resourceIds` the run is limited to the containers they match
(`updater/service.go:354-357` → `applyScopedUpdates`, `:434-506`
`scopedContainerIDs`):

| `type` | A `resourceId` is | Matching |
|---|---|---|
| `""` / `container` | a container ID | used as given; each container is handed to `engine.UpdateContainer` |
| `project` | a project ID, or `compose:<name>` | the lower-cased compose project name (from the project record, or the part after `compose:`) against each container's `com.docker.compose.project` label; services that are built locally or have `pull_policy: never` are skipped with that reason |
| `image` | an image ID or reference | against each container's image ID or its normalised configured reference |
| anything else | — | 400 `unsupported scoped update type` |

No container matches → 400 "no compose-managed containers matched the requested
resources" (`common/errors.go:45`). For `project` / `image`, running containers
go through `ApplyPending` restricted to the scope (only pending updates are
applied); stopped ones, and everything with `type: container`, through
`UpdateContainer`. A scoped run has no overall deadline
(`service.go:337-341`: `DefaultAutoUpdateApply` only applies without
`resourceIds`). `compose:<name>` is the pseudo-ID of a compose project Arcane
found on the host but does not manage (§2.3): this is the only API route that
updates such a project. `dryRun` and `automatic` apply to scoped runs too.
`run_updater(scope=, targets=)` sends this body; project names are resolved to
IDs first, container names / short IDs to the complete ID.

`UpdaterResult.success` is `omitempty`: it is absent when false. The tool's
report derives its verdict from `failed` and the items.

`automatic` (query, boolean): `IgnoreSettingsExclusions: !input.Automatic`
(`handler.go:55`). **Without `automatic=true` a manual run also updates
containers that are excluded from updates** (opt-out label, settings
exclusions) — engine `types.go:19-22`, `apply.go:34` (`usedImages(...,
exclusionPolicy(!opts.IgnoreSettingsExclusions))`). The scheduled job honours
them. `run_updater` therefore sends `automatic=true` unless
`include_excluded=True`.

Not verified without a live Arcane: the exact item list a dry run returns for a
real host (the mapping above is from the code paths), and how long a dry run
takes (the targeted path inspects every container and may query registries for
tag selection).

## 4. Prune

| Endpoint | Options | Result |
|---|---|---|
| `POST /agents/{id}/images/prune` | query `dangling` (bool); optional body `{mode: dangling\|all\|olderThan, until, dangling, filters}` | `{imagesDeleted[], spaceReclaimed}` |
| `POST /agents/{id}/volumes/prune` | none (no query, no body) | `{volumesDeleted[], spaceReclaimed, activityId}` |
| `POST /agents/{id}/networks/prune` | none | `{networksDeleted[], spaceReclaimed, activityId}` |
| `POST /agents/{id}/system/prune` | body `PruneAllRequest` (required) | `PruneAllResult` |

* **No prune endpoint has a dry-run option** (spec: no such param or field; Go:
  none in `PruneAllRequest`, `types/system.go:207-237`).
* **`images/prune` with no body and no `dangling` query prunes ALL unused images**,
  not just dangling ones: the mode falls through to
  `Ternary(input.Dangling, "dangling", "all")` with `Dangling` defaulting to false
  (`backend/internal/image/handler.go:481-496`). The 1.x `prune_images` tool
  sent neither, so it was `docker image prune -a`. Since Phase 4 the tool always
  sends `{"mode": "dangling" | "all"}` (default `dangling`).
* `volumes/prune` removes **unused anonymous volumes only** (Docker's default
  without `all`), skipping Arcane-internal volumes
  (`backend/internal/volume/service.go:601-607`). Named volumes are pruned only
  through `system/prune` with `volumes: {mode: "all"}`.
* `networks/prune` removes all networks not used by any container
  (`backend/internal/network/service.go:419-421`).
* `PruneAllRequest`: each of `containers`, `images`, `volumes`, `networks`,
  `buildCache` is an **object** `{mode, until?}` — omit a key to skip that
  category. Modes (`types/system.go:370-386`): containers `none|stopped|olderThan`;
  images `none|dangling|all|olderThan`; volumes `none|anonymous|all`; networks
  `none|unused|olderThan`; buildCache `none|unused|all|olderThan`. The Go decoder
  still tolerates legacy booleans (`types/system.go:402-560`) but the published
  schema says object and Huma validates the schema first, so the booleans the
  1.x `prune_system` tool sent are expected to be rejected. Since Phase 4 the tool
  sends mode objects and leaves out every category that is not selected.
* The manual `POST /system/prune` does not wait: it starts a background activity
  and answers `{success, activityId}` at once
  (`backend/internal/system/children/prune/service.go`); what was removed is in
  that activity.
* `POST /api/webhooks/trigger/{token}` still exists in v3.1.1 as a hidden,
  token-authenticated route (`backend/internal/webhook/module.go:40-49`,
  `Hidden: true`), so it is not in the published spec. It answers 202
  `{success, data: {status: "accepted"}}`, 404 for an unknown token and 403 for a
  disabled hook (`handler.go:52-76`). Phase 6 removed the `trigger_webhook` stub
  (whose text said the route was gone) and offers no tool for it: the token is the
  only credential of that route and would be a model-supplied argument.

`PruneAllResult`:

| field | type | notes |
|---|---|---|
| `activityId` | string |  |
| `buildCacheSpaceReclaimed` | integer |  |
| `containerSpaceReclaimed` | integer |  |
| `containersPruned` | array<string>? |  |
| `errors` | array<string>? |  |
| `imageSpaceReclaimed` | integer |  |
| `imagesDeleted` | array<string>? |  |
| `networksDeleted` | array<string>? |  |
| `spaceReclaimed` | integer |  |
| `success` | boolean |  |
| `volumeSpaceReclaimed` | integer |  |
| `volumesDeleted` | array<string>? |  |

### Data available to build a prune preview

| Category | Preview source | Reclaimable size |
|---|---|---|
| Images | `GET /agents/{id}/images?inUse=false` (items: `id`, `repoTags`, `size`, `inUse`, `usedBy`). Dangling = `repoTags` empty / `<none>`. | sum of `size`; total via `GET /agents/{id}/system/df` → `unusedImagesBytes` |
| Volumes | `GET /agents/{id}/volumes?inUse=false` (items: `name`, `inUse`, `containers`, `size`, `labels`). Anonymous volumes are the ones `volumes/prune` takes; the list has no explicit "anonymous" flag (64-hex names / `com.docker.volume.anonymous` label is Docker's convention). | `size` when computed (`GET /agents/{id}/volumes/sizes`); `df.unusedVolumesBytes` |
| Containers | `GET /agents/{id}/containers?status=stopped` (`stopped` = state ≠ running) | `df.stoppedContainersBytes` |
| Networks | `GET /agents/{id}/networks?inUse=false` (items: `name`, `inUse`, `isDefault`) | none (networks hold no space) |
| Build cache | no list endpoint | `df.buildCacheBytes` only |

`SystemDiskUsage`:

| field | type | notes |
|---|---|---|
| `buildCacheBytes` | integer | Bytes held by build cache records that are not in use |
| `stoppedContainersBytes` | integer | Writable-layer bytes held by containers that are not running |
| `unusedImagesBytes` | integer | Bytes held by images not referenced by any container |
| `unusedVolumesBytes` | integer | Bytes held by volumes no container references |

`inUse` filters take the strings `true`/`false`. A preview built this way is an
estimate: nothing locks the state between preview and prune.

## 5. List endpoints

### 5.1 Projects

#### `GET /api/agents/{id}/projects` — list-projects

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction (asc or desc) |
| `status` | string |  |  |  | Filter by status (comma-separated: running,stopped,partially running) |
| `updates` | string |  |  |  | Filter by update status (has_update, up_to_date, error, unknown) |
| `archived` | string |  |  |  | Archived filter: 'true' (only archived), 'all' (include archived). Default excludes archived. |
| `tags` | string |  |  |  | Filter by tag names (comma-separated, OR semantics) |
| `label` | string |  |  |  | Filter by container label key or key=value on any running service |
| `name` | string |  |  |  | Filter by exact project name (comma-separated for several) |
| `start` | integer | 0 |  |  | Start index for pagination |
| `limit` | integer | 20 |  |  | Number of items per page |

Response schema `PaginatedProject`: top-level keys `data` (array<Project>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `Project`:

| field | type | notes |
|---|---|---|
| `activityId` | string |  |
| `archivedAt` | string |  |
| `composeContent` | string |  |
| `composeFileName` | string |  |
| `composeFiles` | array<string>? |  |
| `composeName` | string |  |
| `configurationError` | ProjectConfigurationError |  |
| `createdAt` | string |  |
| `dirName` | string |  |
| `envContent` | string |  |
| `envFileExists` | boolean |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `gitOpsManagedBy` | string |  |
| `gitOpsSyncMode` | string |  |
| `gitRepositoryProvider` | string |  |
| `gitRepositoryURL` | string |  |
| `hasBuildDirective` | boolean |  |
| `id` | string |  |
| `includeFiles` | array<ProjectIncludeFile>? |  |
| `isArchived` | boolean |  |
| `isDiscovered` | boolean |  |
| `jobs` | array<ProjectJob>? |  |
| `lastSyncCommit` | string |  |
| `name` | string |  |
| `networks` | map<string,NetworkConfig> |  |
| `overrideContent` | string |  |
| `overrideFileName` | string |  |
| `path` | string |  |
| `projectsRoot` | string |  |
| `redeployDisabled` | boolean |  |
| `relativePath` | string |  |
| `runningCount` | integer |  |
| `runtimeServices` | array<ProjectRuntimeService>? |  |
| `serviceCount` | integer |  |
| `services` | array<ServiceConfig>? |  |
| `status` | string |  |
| `statusReason` | string |  |
| `tags` | array<ProjectTag>? |  |
| `updateInfo` | ProjectUpdateInfo |  |
| `updatedAt` | string |  |
| `urls` | array<string>? |  |
| `volumes` | map<string,VolumeConfig> |  |

Nested (the parts a compact view needs):

`ProjectUpdateInfo`:

| field | type | notes |
|---|---|---|
| `checkedImageCount` | integer |  |
| `errorCount` | integer |  |
| `errorMessage` | string |  |
| `hasUpdate` | boolean |  |
| `imageCount` | integer |  |
| `imageRefs` | array<string>? |  |
| `imagesNotPulled` | integer |  |
| `imagesWithUpdates` | integer |  |
| `lastCheckedAt` | string |  |
| `notPulledImageRefs` | array<string>? |  |
| `serviceUpdates` | map<string,ProjectServiceUpdateInfo> |  |
| `status` | string |  |
| `updateInfoByRef` | map<string,ImageUpdateInfo> |  |
| `updatedImageRefs` | array<string>? |  |

`ProjectRuntimeService`:

| field | type | notes |
|---|---|---|
| `containerId` | string |  |
| `containerName` | string |  |
| `health` | string |  |
| `iconDarkUrl` | string |  |
| `iconLightUrl` | string |  |
| `image` | string |  |
| `name` | string |  |
| `ports` | array<string>? |  |
| `redeployDisabled` | boolean |  |
| `serviceConfig` | ServiceConfig |  |
| `status` | string |  |

`status` values (`types/project.go:516-522`): `running`, `stopped`,
`partially running`, `unknown`, and transitional `deploying`, `stopping`, `restarting`; `status` filter is comma-separated and
lower-cased before comparing. Heavy fields (`composeContent`, `envContent`,
`services`, `runtimeServices`, `includeFiles`, `updateInfo.updateInfoByRef`) are
what make an unprojected project list large.

### 5.2 Containers

#### `GET /api/agents/{id}/containers` — list-containers

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction |
| `groupBy` | string |  |  |  | Optional grouping mode (for example: project) |
| `updates` | string |  |  |  | Filter by update status (has_update, up_to_date, error, unknown) |
| `standalone` | string |  |  |  | Filter standalone containers only (true/false) |
| `label` | string |  |  |  | Filter by label key or key=value |
| `status` | string |  |  |  | Filter by state (running, exited, paused, restarting, created, dead, stopped, unhealthy) |
| `start` | integer | 0 |  |  | Start index |
| `limit` | integer | 20 |  |  | Limit |
| `includeInternal` | boolean | false |  |  | Include internal containers |
| `includeHidden` | boolean | false |  |  | Include hidden containers |

Response schema `ContainerPaginatedResponse`: top-level keys `counts` (ContainerStatusCounts), `data` (array<ContainerSummary>?), `failedEnvironments` (array<EnvironmentFailure>?), `groups` (array<ContainerSummaryGroup>?), `pagination` (PaginationResponse), `resourceSortSupported` (boolean), `success` (boolean)

Item schema `ContainerSummary`:

| field | type | notes |
|---|---|---|
| `autoUpdateEnabled` | boolean |  |
| `command` | string |  |
| `created` | integer |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `hidden` | boolean |  |
| `hostConfig` | ContainerHostConfig |  |
| `id` | string |  |
| `image` | string |  |
| `imageId` | string |  |
| `labels` | map<string,string> |  |
| `mounts` | array<ContainerMount>? |  |
| `names` | array<string>? |  |
| `networkSettings` | ContainerNetworkSettings |  |
| `ports` | array<ContainerPort>? |  |
| `redeployDisabled` | boolean |  |
| `resourceSample` | ContainerResourceSample |  |
| `state` | string |  |
| `status` | string |  |
| `updateInfo` | ImageUpdateInfo |  |
| `updateStrategy` | string |  |

* `search` matches the first name, `image`, `state` and `status`
  (`backend/internal/container/service.go:2342-2352`).
* **There is no `all` parameter.** The list contains stopped containers by
  default; narrow with `status=`. `status=stopped` means "not running".
* `updates`: `has_update | up_to_date | error | unknown` (`service.go:2400-2412`).
* `label`: `key` or `key=value`; `standalone=true` = not part of a compose project.
* `includeInternal` / `includeHidden` default to false (Arcane's own helper
  containers and containers labelled hidden).
* `names` entries carry Docker's leading `/`. Compose project/service are in
  `labels["com.docker.compose.project"]` / `["com.docker.compose.service"]`.
* `updateInfo` is `ImageUpdateInfo`:

`ImageUpdateInfo`:

| field | type | notes |
|---|---|---|
| `authMethod` | string |  |
| `authRegistry` | string |  |
| `authUsername` | string |  |
| `blocked` | boolean |  |
| `blockedReason` | string |  |
| `checkTime` | string |  |
| `currentCreated` | string |  |
| `currentDigest` | string |  |
| `currentVersion` | string |  |
| `error` | string |  |
| `hasUpdate` | boolean |  |
| `latestCreated` | string |  |
| `latestDigest` | string |  |
| `latestVersion` | string |  |
| `responseTimeMs` | integer |  |
| `updateType` | string |  |
| `usedCredential` | boolean |  |

`GET /agents/{id}/containers/{containerId}` returns `ContainerDetails`, which adds
`composeInfo`, `config` (including `env`), `state`, `name`:

`ContainerComposeInfo`:

| field | type | notes |
|---|---|---|
| `configFiles` | string |  |
| `projectName` | string |  |
| `serviceName` | string |  |
| `workingDir` | string |  |

### 5.3 Images

#### `GET /api/agents/{id}/images` — list-images

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction (asc or desc) |
| `inUse` | string |  |  |  | Filter by in-use status (true/false) |
| `updates` | string |  |  |  | Filter by update availability (true/false) |
| `hardened` | string |  |  |  | Filter by Docker Hardened Image status (true/false or a support status) |
| `label` | string |  |  |  | Filter by label key or key=value |
| `start` | integer | 0 |  |  | Start index for pagination |
| `limit` | integer | 20 |  |  | Number of items per page |

Response schema `ImageListResponse`: top-level keys `data` (array<ImageSummary>?), `failedEnvironments` (array<EnvironmentFailure>?), `maxImageUploadSize` (integer), `pagination` (PaginationResponse), `success` (boolean)

Item schema `ImageSummary`:

| field | type | notes |
|---|---|---|
| `created` | integer |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `hardened` | HardenedImageInfo |  |
| `id` | string |  |
| `inUse` | boolean |  |
| `labels` | map<string,any> |  |
| `pinnedReferences` | array<string>? |  |
| `repo` | string |  |
| `repoDigests` | array<string>? |  |
| `repoTags` | array<string>? |  |
| `size` | integer |  |
| `tag` | string |  |
| `updateInfo` | ImageUpdateInfo |  |
| `usedBy` | array<ImageUsedBy>? |  |
| `virtualSize` | integer |  |
| `vulnerabilityScan` | VulnerabilityScanSummary |  |

`updates` here is a **boolean** filter (`true`/`false`), unlike projects/containers.

`ImageUsedBy`:

| field | type | notes |
|---|---|---|
| `id` | string |  |
| `name` | string |  |
| `type` | string |  |

`GET /agents/{id}/images/search` takes `term` (the handler answers 400 "term is
required" without it); the current tool sends `query`.

### 5.4 Volumes

#### `GET /api/agents/{id}/volumes` — list-volumes

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction (asc or desc) |
| `inUse` | string |  |  |  | Filter by in-use status (true/false) |
| `label` | string |  |  |  | Filter by label key or key=value |
| `start` | integer | 0 |  |  | Start index for pagination |
| `limit` | integer | 20 |  |  | Number of items per page |
| `includeInternal` | boolean | false |  |  | Include internal volumes |

Response schema `PaginatedWithCountsVolumeVolumeUsageCountsData`: top-level keys `counts` (VolumeUsageCountsData), `data` (array<Volume>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `Volume`:

| field | type | notes |
|---|---|---|
| `activityId` | string |  |
| `containers` | array<string>? |  |
| `createdAt` | string |  |
| `driver` | string |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `id` | string |  |
| `inUse` | boolean |  |
| `labels` | map<string,string> |  |
| `mountpoint` | string |  |
| `name` | string |  |
| `options` | map<string,string> |  |
| `scope` | string |  |
| `size` | integer |  |
| `usageData` | UsageData |  |

Volumes are addressed by **name** in paths (`/volumes/{volumeName}`).

### 5.5 Networks

#### `GET /api/agents/{id}/networks` — list-networks

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction (asc or desc) |
| `inUse` | string |  |  |  | Filter by in-use status (true/false) |
| `label` | string |  |  |  | Filter by label key or key=value |
| `start` | integer | 0 |  |  | Start index for pagination |
| `limit` | integer | 20 |  |  | Number of items per page |

Response schema `PaginatedWithCountsNetworkSummaryNetworkUsageCounts`: top-level keys `counts` (NetworkUsageCounts), `data` (array<NetworkSummary>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `NetworkSummary`:

| field | type | notes |
|---|---|---|
| `created` | string |  |
| `driver` | string |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `id` | string |  |
| `inUse` | boolean |  |
| `ipam` | NetworkIPAM |  |
| `isDefault` | boolean |  |
| `labels` | map<string,string> |  |
| `name` | string |  |
| `options` | map<string,string> |  |
| `scope` | string |  |

### 5.6 Events

Three endpoints; none has a `since` parameter.

**Default order is not chronological.** Without `sort`, `PaginateAndSortDB`
(`backend/pkg/pagination/reflect.go`) orders by the `id` column only — a
UUID. The event tools therefore always send `sort=timestamp&order=desc`
unless the caller names another column, and implement `since` client-side by
reading newest first and stopping at the first older event
(`src/arcane_mcp/events.py`). Source reading only; not observed on a server.

#### `GET /api/events` — listEvents

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction |
| `severity` | string |  |  |  | Filter by severity |
| `type` | string |  |  |  | Filter by event type (exact type or category prefix, comma-separated) |
| `start` | integer | 0 |  |  | Start index |
| `limit` | integer | 20 |  |  | Limit |
| `includeTotal` | boolean |  |  |  | Return exact totalItems and totalPages; otherwise they are -1 and hasNextPage reports whether more rows exist |

Response schema `PaginatedEvent`: top-level keys `data` (array<Event>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `Event`:

| field | type | notes |
|---|---|---|
| `createdAt` | string |  |
| `description` | string |  |
| `environmentId` | string |  |
| `id` | string |  |
| `metadata` | map<string,any> |  |
| `resourceId` | string |  |
| `resourceName` | string |  |
| `resourceType` | string |  |
| `severity` | string |  |
| `timestamp` | string |  |
| `title` | string |  |
| `type` | string |  |
| `updatedAt` | string |  |
| `userId` | string |  |
| `username` | string |  |

`severity`: `info | warning | error | success`
(`backend/internal/event/model.go:126-129`). `type`: exact type or category prefix,
comma-separated — types are dotted, e.g. `container.start`, `container.die`,
`image.pull`, `project.deploy`, `project.error`, `volume.backup.create`,
`system.prune`, `system.auto_update`, `user.login` (`event/model.go`). To get
"events since T" a tool has to page newest-first and stop client-side at T.

#### `GET /api/events/agent/{environmentId}` — getEventsByEnvironment

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction |
| `severity` | string |  |  |  | Filter by severity |
| `type` | string |  |  |  | Filter by event type (exact type or category prefix, comma-separated) |
| `start` | integer | 0 |  |  | Start index |
| `limit` | integer | 20 |  |  | Limit |
| `includeTotal` | boolean |  |  |  | Return exact totalItems and totalPages; otherwise they are -1 and hasNextPage reports whether more rows exist |

Response schema `PaginatedEvent`: top-level keys `data` (array<Event>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

#### `GET /api/agents/{id}/events` — listRecentEnvironmentEvents

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `type` | array<string>? |  |  |  | Event type filter (exact type or category prefix, comma-separated); repeat to get the most recent events for each filter |
| `limit` | integer | 20 |  |  | Maximum number of events per type filter |

Response schema `ApiResponseListEvent`: top-level keys `data` (array<Event>?), `environments` (array<EnvironmentDataListEvent>?), `failedEnvironments` (array<EnvironmentFailure>?), `success` (boolean)

`DELETE /api/events/{eventId}` deletes one event (global, not environment scoped).

### 5.7 Activities

#### `GET /api/agents/{id}/activities` — list-activities

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | desc |  |  | Sort direction |
| `status` | string |  |  |  | Filter by activity status |
| `type` | string |  |  |  | Filter by activity type |
| `resourceType` | string |  |  |  | Filter by resource type |
| `start` | integer | 0 |  |  | Start index; on a multi-environment request it applies to each environment |
| `limit` | integer | 50 |  |  | Limit; on a multi-environment request it applies to each environment |
| `includeTotal` | boolean |  |  |  | Return exact totalItems and totalPages; otherwise they are -1 and hasNextPage reports whether more rows exist |

Response schema `PaginatedActivity`: top-level keys `data` (array<Activity>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `Activity`:

| field | type | notes |
|---|---|---|
| `batchId` | string |  |
| `createdAt` | string |  |
| `durationMs` | integer |  |
| `endedAt` | string |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `error` | string |  |
| `id` | string |  |
| `latestMessage` | string |  |
| `metadata` | map<string,any> |  |
| `progress` | integer |  |
| `resourceId` | string |  |
| `resourceName` | string |  |
| `resourceType` | string |  |
| `sourceEnvironmentId` | string |  |
| `sourceEnvironmentName` | string |  |
| `startedAt` | string |  |
| `startedBy` | ActivityStartedBy |  |
| `status` | string |  |
| `step` | string |  |
| `type` | string |  |
| `updatedAt` | string |  |

* Default order is **desc** and default `limit` is **50**.
* `status`: `queued | running | success | failed | cancelled` (`types/activity.go:77-81`).
* `type`: `job_run, image_pull, image_build, image_update_check, project_pull,
  project_build, project_deploy, project_redeploy, project_down, project_restart,
  project_destroy, project_job_run, container_start, container_stop,
  container_restart, container_redeploy, container_edit, container_delete,
  container_kill, container_pause, container_unpause, vulnerability_scan,
  image_patch, auto_update, system_prune, resource_action` (`types/activity.go`).
* `resourceType`: e.g. `project`, `container`, `image`.
* `GET /agents/{id}/activities/{activityId}` returns one activity with its log
  messages; `POST .../activities/{activityId}?action=cancel` cancels;
  `DELETE /agents/{id}/activities/history` clears finished ones.

### 5.8 Volume backups

#### `GET /api/agents/{id}/volumes/{volumeName}/backups` — list-volume-backups

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction |
| `type` | string |  |  |  | Management origin filter |
| `start` | integer | 0 |  |  | Start index |
| `limit` | integer | 20 |  |  | Limit |
| `includeTotal` | boolean |  |  |  | Return exact totalItems and totalPages; otherwise they are -1 and hasNextPage reports whether more rows exist |

Response schema `PaginatedWithWarningsVolumeBackup`: top-level keys `data` (array<VolumeBackup>?), `pagination` (PaginationResponse), `success` (boolean), `warnings` (array<string>?)

Item schema `VolumeBackup`:

| field | type | notes |
|---|---|---|
| `activityId` | string |  |
| `createdAt` | string |  |
| `destination` | string |  |
| `error` | string |  |
| `format` | string |  |
| `id` | string |  |
| `localSnapshotId` | string |  |
| `policyId` | string |  |
| `remoteAvailable` | boolean |  |
| `remoteInstanceId` | string |  |
| `remoteSnapshotId` | string |  |
| `s3DestinationId` | string |  |
| `s3DestinationName` | string |  |
| `size` | integer |  |
| `status` | string |  |
| `trigger` | string |  |
| `type` | string |  |
| `updatedAt` | string |  |
| `volumeName` | string |  |

### 5.9 Registries (global, not environment scoped)

#### `GET /api/registries` — listContainerRegistries

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction |
| `start` | integer | 0 |  |  | Start index |
| `limit` | integer | 20 |  |  | Items per page |

Response schema `PaginatedContainerRegistry`: top-level keys `data` (array<ContainerRegistry>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `ContainerRegistry`:

| field | type | notes |
|---|---|---|
| `awsAccessKeyId` | string |  |
| `awsRegion` | string |  |
| `awsSecretAccessKey` | string |  |
| `createdAt` | string |  |
| `description` | string |  |
| `enabled` | boolean |  |
| `host` | string |  |
| `id` | string |  |
| `insecure` | boolean |  |
| `namespace` | string |  |
| `registryType` | string |  |
| `repositoryNames` | array<string>? |  |
| `token` | string |  |
| `updatedAt` | string |  |
| `url` | string |  |
| `username` | string |  |

`token` and `awsSecretAccessKey` are write-only: never returned. The credential
field for create/update is **`token`** (there is no `password` field).

### 5.10 Webhooks

#### `GET /api/agents/{id}/webhooks` — list-webhooks

No query parameters.

Response schema `ApiResponseListWebhook`: top-level keys `data` (array<Webhook>?), `environments` (array<EnvironmentDataListWebhook>?), `failedEnvironments` (array<EnvironmentFailure>?), `success` (boolean)

Item schema `Webhook`:

| field | type | notes |
|---|---|---|
| `actionType` | string | Action to run; supported values depend on targetType. |
| `createdAt` | string | Creation timestamp |
| `enabled` | boolean | Whether the webhook is active |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `id` | string | Webhook ID |
| `lastTriggeredAt` | string | Timestamp of last successful trigger |
| `name` | string | Human-readable name for this webhook |
| `targetId` | string | Container ID, project ID, or GitOps sync ID to target. Leave empty for 'updater' webhooks. |
| `targetName` | string | Resolved target resource name when available |
| `targetType` | string | Resource type this webhook targets: 'container', 'project', 'updater', or 'gitops' |
| `tokenPrefix` | string | Masked token prefix for identification |

### 5.11 Vulnerabilities

#### `GET /api/agents/{id}/vulnerabilities/all` — list-environment-vulnerabilities

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Sort field |
| `order` | string |  |  |  | Sort order |
| `severity` | string |  |  |  | Comma-separated severity filter |
| `imageName` | string |  |  |  | Filter by image/repo name (substring) |
| `start` | integer |  |  |  | Start offset |
| `limit` | integer |  |  |  | Limit |
| `ignored` | boolean |  |  |  | Show only ignored vulnerabilities instead of active ones |
| `fixAvailable` | boolean |  |  |  | Show only vulnerabilities with a fixed version |

Response schema `PaginatedVulnerabilityWithImage`: top-level keys `data` (array<VulnerabilityWithImage>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `VulnerabilityWithImage`:

| field | type | notes |
|---|---|---|
| `class` | string |  |
| `cvss` | CVSSInfo |  |
| `description` | string |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `fixedVersion` | string |  |
| `ignoreId` | string |  |
| `ignored` | boolean |  |
| `imageId` | string |  |
| `imageName` | string |  |
| `installedVersion` | string |  |
| `lastModifiedDate` | string |  |
| `pkgName` | string |  |
| `publishedDate` | string |  |
| `references` | array<string>? |  |
| `severity` | string |  |
| `title` | string |  |
| `type` | string |  |
| `vulnerabilityId` | string |  |

#### `GET /api/agents/{id}/vulnerabilities/ignored` — list-ignored-vulnerabilities

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Sort field |
| `order` | string |  |  |  | Sort order |
| `start` | integer |  |  |  | Start offset |
| `limit` | integer |  |  |  | Limit |

Response schema `PaginatedIgnoredVulnerability`: top-level keys `data` (array<IgnoredVulnerability>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `IgnoredVulnerability`:

| field | type | notes |
|---|---|---|
| `createdAt` | string |  |
| `createdBy` | string |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `id` | string |  |
| `imageId` | string |  |
| `installedVersion` | string |  |
| `pkgName` | string |  |
| `reason` | string |  |
| `vulnerabilityId` | string |  |

#### `GET /api/agents/{id}/images/{imageId}/vulnerabilities/list` — list-image-vulnerabilities

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Sort field |
| `order` | string |  |  |  | Sort order |
| `severity` | string |  |  |  | Comma-separated severity filter |
| `start` | integer |  |  |  | Start offset |
| `limit` | integer |  |  |  | Limit |

Response schema `PaginatedVulnerability`: top-level keys `data` (array<Vulnerability>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `Vulnerability`:

| field | type | notes |
|---|---|---|
| `class` | string |  |
| `cvss` | CVSSInfo |  |
| `description` | string |  |
| `fixedVersion` | string |  |
| `installedVersion` | string |  |
| `lastModifiedDate` | string |  |
| `pkgName` | string |  |
| `publishedDate` | string |  |
| `references` | array<string>? |  |
| `severity` | string |  |
| `title` | string |  |
| `type` | string |  |
| `vulnerabilityId` | string |  |

### 5.12 Ports

#### `GET /api/agents/{id}/ports` — list-ports

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction (asc or desc) |
| `start` | integer | 0 |  |  | Start index for pagination |
| `limit` | integer | 20 |  |  | Number of items per page |

Response schema `PaginatedPortMapping`: top-level keys `data` (array<PortMapping>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Item schema `PortMapping`:

| field | type | notes |
|---|---|---|
| `containerId` | string |  |
| `containerName` | string |  |
| `containerPort` | integer |  |
| `environmentId` | string | Environment the row came from in a multi-environment list |
| `environmentName` | string | Display name of the environment the row came from |
| `hostIp` | string |  |
| `hostPort` | integer |  |
| `id` | string |  |
| `isPublished` | boolean |  |
| `protocol` | string |  |

### 5.13 Environments (`/api/agents`)

#### `GET /api/agents` — listEnvironments

| query param | type | default | enum | required | meaning |
|---|---|---|---|---|---|
| `search` | string |  |  |  | Search query for filtering by name or API URL |
| `sort` | string |  |  |  | Column to sort by |
| `order` | string | asc |  |  | Sort direction (asc or desc) |
| `type` | string |  |  |  | Filter by environment type (comma-separated: http,agent,websocket,grpc) |
| `start` | integer | 0 |  |  | Start index for pagination |
| `limit` | integer | 20 |  |  | Items per page |

Response schema `PaginatedEnvironment`: top-level keys `data` (array<Environment>?), `failedEnvironments` (array<EnvironmentFailure>?), `pagination` (PaginationResponse), `success` (boolean)

Writable `Environment` fields are only `name` and `enabled`; everything else
(including `apiUrl`) is read-only.

What the handlers do with a body (`backend/internal/environment/handler.go`):

* `POST /api/agents` (`CreateEnvironment`, `:372`) reads `name` and `enabled`
  (default true when not submitted) and creates a record with status `pending`.
  The service assigns the URL itself — `agent://<slug of the name>` or
  `agent://<uuid>`, made unique (`service.go` `CreateEnvironment`). The answer is
  the `Environment` record: **no token, no API key**. The agent's access token is
  issued during pairing / enrollment (`POST /agents/pair`, `/agents/enroll`,
  `/enrollment-tokens`, `GET /agents/{id}/deployment`), which this server does
  not call.
* `PATCH /api/agents/{id}` (`UpdateEnvironment`, `:444`) applies `name` and — for
  a remote environment only — `enabled`; for the local environment `0` a submitted
  `enabled` is dropped without an error. Nothing else in the body is used.

So `create_environment(name, enabled=True)` and
`update_environment(env_id, name=None, enabled=None)` are the whole write surface.
