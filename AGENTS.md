# AGENTS.md

Go MCP server that lets an AI agent manage Docker Compose projects through the Arcane API (v3, tested with 3.5.0).
30 tools, one binary, HTTP or stdio. `README.md` is for the people who run it.

## Rules

1. **Every tool that changes something asks the user first** (`approver.ask`), and is refused when the client cannot
   ask. No setting turns this off. Choices: four at most, no default, no comma in a label (Hermes splits answers at
   commas). Questions are plain text, since many clients show Markdown as it is written, and at most 1600 characters a
   part, since Discord cuts at 2000.
2. **The model never sees a secret.** Results, errors, questions, log lines and the server's own log go through
   `compose.Hide…` or `said()`. A tool never takes a secret either: agents write `CHANGE_ME`, users set the value.
3. **What the user approves is what happens.** Everything the question depends on goes into `change.bind`, so an
   answer counts only while it is unchanged.
4. **Stay small**: under 4,000 lines without tests. Add a check only for what Arcane or Docker lets pass silently.
5. Paths are built from separate segments by `internal/arcane`, which refuses unusual ones. Never join them by hand.

## Layout

| | |
|---|---|
| `main.go` | settings, stdio or HTTP, `health` for the image's health check |
| `internal/arcane` | the HTTP client: `Data`, `List`, `All`, `Send`, `Project`, `Create`, `Deploy`, `Logs` |
| `internal/compose` | no network: `check.go` (warnings), `secrets.go` (hiding), `env.go` (`.env` edits), `edit.go` (edits of other files), `diff.go` |
| `internal/server/server.go` | the list of tools, the bearer token |
| `internal/server/approve.go` | the question to the user, for both protocol versions |
| `internal/server/common.go` | what the tools share: hosts, pages, `said()`, and `hiding()` for what quotes a project's variables |
| `internal/server/{projects,files,hosts,maintenance,monitoring}.go` | the tools |

A tool is a method `func(ctx, req, in) (any, error)` and one `add` line in `server.go`. Descriptions are sent to the
model with every request: one or two sentences. Rules an agent must know belong there; Hermes does not pass on the
server's `instructions`.

## Tests

```bash
gofmt -l . && go vet ./... && go test ./...
```

They use a fake Arcane with planted credentials, and check every request against `internal/server/testdata/arcane-openapi.json`
(from `GET /api/openapi.json`; replace it when moving to a newer Arcane, together with `getarcane.dev/types`).
`TestEveryTool` needs an entry in `calls` for each new tool.

The live tests create, change, prune and delete things. They run against a server you start and only on Docker hosts
with the engine label `arcane-mcp.live-test=1`:

```bash
ARCANE_LIVE_URL=http://127.0.0.1:3552 ARCANE_LIVE_API_KEY=… \
ARCANE_LIVE_MCP_URL=http://127.0.0.1:8000/mcp ARCANE_LIVE_MCP_TOKEN=… go test ./internal/server -run TestLive -v
```

## What Arcane does that the API description does not say

- **Deploying** answers with a stream (NDJSON); success is only its last line `{"done": true}`. Restart, stop and
  delete answer when they are done. Prune answers at once and works in the background: poll its activity.
- **Images**: `up` with a `build:` section downloads a public image of the same name unless `build` is true.
  `pull` skips services that are built. `redeploy` goes on with old images when the download fails.
- **Shared networks**: a container with `network_mode: container:name` keeps the ID of that container. Once it is replaced,
  `up` sees no change and `restart` fails with "No such container"; only `forceRecreate` helps. Compose handles
  `service:name` by itself. A container's details do not include the network mode.
- **Secrets**: `/projects/{id}/runtime` holds the values of `.env` in plain text. Errors quote values, and lines of files
  that cannot be parsed: use `refused`, `hiding` or `about`.
- **Projects** carry the parsed compose file (`services`, `serviceConfig`), which compose-go writes in forms it cannot read
  back, such as `extra_hosts` as a list. `lean` in `client.go` skips it; do not use these fields.
- **Global variables** also replace references inside `.env`, where they win over a variable of the file. The value of
  one marked as secret is never returned. Files with several YAML documents start.
- **Files of a project**: in the project's main folder, `workspace/file` refuses `.env` and every usual name of a compose or
  override file with 403, on every host and also when there is no such file. `/projects/{id}/compose` returns the ones in
  use. Of several compose files Arcane uses one (`composeFileName`), `compose.yaml` first, unless `COMPOSE_FILE` or a Git
  sync says otherwise; the others cannot be read.
- **Listing a folder**: `workspace` returns one whole folder and checks the path like `workspace/file`, but refuses every
  symlink. A folder with more than 2000 entries (by default) is cut off; only `fileTreeTruncated` tells, and the tool does
  not pass it on. Without saying so it leaves out the files above, `.git` and the folders in the setting
  `projectScanSkipDirs`, and answers with an empty list for a subfolder it may not read.
- **Files without content**: `workspace/file` answers 200 with no `content` for binary, large and special files and
  symlinks; only `readOnlyReason` tells, and for a file managed by Git not even that: it says `gitops_managed`.
- **Changing files**: `PATCH …/workspace` is multipart: a `manifest` value (JSON) and file parts named `files`, which the
  changes refer to by index. All changes are made or none. With a baseline, `update_file` answers 409 when the file is another
  by now; move and delete have no such check. `rename` keeps the folder and `move` the name, so both take two changes.
- **Edits and secrets**: an agent edits the text it sees, which is not the real one: secrets are hidden, YAML with a secret
  has other spaces, `.env` files are sorted. `compose.Replace` finds the same place in the real text. Its errors must not
  depend on a hidden value, or an agent could guess it piece by piece.
- **Concurrency**: send `expectedComposeHash` (from `/projects/{id}/compose`) when saving; 409 means someone was faster.
- **Deleting** without `removeFiles` moves the files to `.arcane-trash-…` beside the project folder.
- **Lists** of events and activities have `total: -1` without `includeTotal=true`.
- **Searches** of events and activities look at the texts as they are, secrets included: use `searched`. A failed download
  is also an event about the image, which does not name the project.
- **Upgrades**: `canUpgrade` is true even on the newest version; use `updateAvailable` of `/agents/{id}/version`.
- **Creating** a project is multipart: a `project` part and a `manifest` part, both JSON.

## Releases

Set `version` in `main.go`, add an entry to `CHANGELOG.md`, and push a tag such as `v3.0.1`: `.github/workflows/release.yml`
tests it, publishes the image to `ghcr.io/maxmystere/arcane-mcp` and creates the release.
