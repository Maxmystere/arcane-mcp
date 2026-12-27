# arcane-mcp

Lets an AI agent look after Docker Compose projects through [Arcane](https://getarcane.app), on one host or
several. It is an [MCP](https://modelcontextprotocol.io) server: one 19 MB container next to Arcane,
for amd64 and arm64.

- **Nothing changes without you.** Every tool that changes something first shows you what will happen, and you
  answer in your client. This cannot be switched off.
- **The agent never sees your secrets.** Passwords, keys and tokens in compose files, `.env` files, containers and
  logs are hidden. For a new password the agent writes `CHANGE_ME`; you set the real value in Arcane, and the
  project does not start before you did.
- **Compose files are checked first**: missing variables, and settings that give a container
  control of the host. You see the findings in the question, and a new file in full.

This is what you see before a change:

```text
Change project linkding on host nas?

⚠️ app mounts the Docker socket: full control of the host.

• .env: TZ = Europe/Paris (was UTC)

@ services > app
-     image: sissbruecker/linkding:1.41.0
+     image: sissbruecker/linkding:1.42.0

@ services > app > volumes
+       - /var/run/docker.sock:/var/run/docker.sock

  ( ) Save and apply now   ( ) Save only   ( ) No
```

A long change comes in parts, with "Show more" as another answer. You can only agree once you have seen every warning.
If a change does not fit in eight parts, the first warning says that its end is not shown.

It needs Arcane 3 (tested with 3.5.0) and a client that supports MCP *elicitation*, which is how a server asks the
user something. With another client the reading tools work and every change is refused.

## Install

**1. Create an API key** in Arcane (Settings → API Keys) with these permissions:

| Area | Permissions |
|---|---|
| Projects | `list` `read` `create` `update` `deploy` `down` `restart` `delete` |
| Containers | `list` `read` `logs` |
| Images, volumes, networks | `images:list` `volumes:list` `networks:list` |
| Environments, variables | `environments:list` `environments:read` `variables:list` |
| Activities, events | `activities:list` `activities:read` `events:list` |
| System | `system:read` `system:prune` `system:upgrade` |
| Updates, vulnerabilities | `image-updates:check` `vulnerabilities:list` `vulnerabilities:read` |

Arcane adds `image-updates:list` and `image-updates:read` by itself and then counts 28.

A tool whose permission is missing says which one it needs; the others keep working. For an agent that may only
look, leave out everything but `list`, `read`, `logs` and `check`.

**2. Run the server.** Add it to a compose file:

```yaml
services:
  arcane-mcp:
    image: ghcr.io/maxmystere/arcane-mcp:3
    environment:
      ARCANE_BASE_URL: http://arcane:3552
      ARCANE_API_KEY_FILE: /run/secrets/arcane_api_key
      ARCANE_MCP_HTTP_TOKEN_FILE: /run/secrets/arcane_mcp_token
    secrets: [arcane_api_key, arcane_mcp_token]
    user: "1000:1000" # must be able to read the two files
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    restart: unless-stopped

secrets:
  arcane_api_key: { file: ./secrets/arcane_api_key }
  arcane_mcp_token: { file: ./secrets/arcane_mcp_token }
```

`openssl rand -hex 32` makes a good token. The image has a health check, so other services can wait for
`condition: service_healthy`.

**3. Connect your client** to `http://arcane-mcp:8000/mcp` with the header `Authorization: Bearer <token>`.

Hermes (`config.yaml`):

```yaml
mcp_servers:
  arcane:
    url: http://arcane-mcp:8000/mcp
    headers:
      Authorization: Bearer ${ARCANE_MCP_TOKEN}
    timeout: 1800 # the whole call: the time you take to answer, and the download of images
    elicitation:
      timeout: 900 # the time you have for each question
agent:
  clarify_timeout: 900 # the same for every question Hermes shows, not only those of this server
```

Hermes waits as long as the shortest of the three, and only 90 seconds without `clarify_timeout`. A question that runs
out counts as a no: nothing is changed.

Claude Code:

```bash
claude mcp add --transport http arcane http://127.0.0.1:8000/mcp --header "Authorization: Bearer $ARCANE_MCP_TOKEN"
```

The server speaks plain HTTP. Keep it in a private Docker network, or put a proxy with TLS in front of it.

## Settings

| Variable | |
|---|---|
| `ARCANE_BASE_URL` | Address of Arcane itself, such as `http://arcane:3552`; one that redirects is refused |
| `ARCANE_API_KEY` | The API key |
| `ARCANE_MCP_LISTEN` | Address to listen on; `:8000` in the image. Empty: MCP over standard input and output |
| `ARCANE_MCP_HTTP_TOKEN` | What clients must send, at least 16 characters |

Each can come from a file instead: add `_FILE` to the name (not for `ARCANE_MCP_LISTEN`).

## Tools

Tools take an `env_id` for the host; without it they use the one Arcane runs on. *Asks* means you decide first.

| | Tools |
|---|---|
| Hosts | `list_environments` `get_host_info` |
| Projects | `list_projects` `get_project` `get_project_file` `list_project_files` |
| Projects, *asks* | `create_project` `update_project` `edit_project_file` `move_project_file` `delete_project_file` `start_project` `stop_project` `restart_project` `update_project_images` `remove_project` |
| Containers | `list_containers` `inspect_container` `get_container_logs` |
| Upkeep | `check_image_updates` `list_volumes` `list_networks`, and `prune_system` (*asks*) |
| Monitoring | `list_activities` `get_activity` `list_events` `get_vulnerability_summary` `list_vulnerabilities` |
| Arcane itself | `check_arcane_upgrade`, and `upgrade_arcane` (*asks*) |

`edit_project_file` changes or creates text files such as `config/app.yml`; a line with a hidden secret, and a file that is
hidden completely, only you can change in Arcane. `delete_project_file` deletes one file or empty folder for good.
`remove_project` asks whether the volumes and files go too. `prune_system` lists what is unused and lets you pick.

## Good to know

- Secrets are recognised by their name (`DB_PASSWORD`, `API_KEY` …) and by common shapes such as
  `user:password@host` or a private key. A password under a name like `FOO`, or one an application prints alone in
  its log, cannot be recognised. Nor can the values of a removed project, which old events about its
  images may still quote, or a global variable marked as secret in Arcane when an error quotes it. Do not make a
  password part of an image name: lists of containers and downloads show those.
- An approval counts for exactly what was shown, for 15 minutes. If the project changed meanwhile, or you answer later,
  you are asked again.
- When a container is replaced, containers of other projects that use its network (`network_mode: container:name`, as
  behind a VPN) lose theirs, and a restart cannot repair them. Ask the agent to recreate those projects:
  `start_project` with `recreate`.
- In `.env` the agent can add, change or remove variables if you agree, but it cannot set or read a password. It may
  leave a new one empty; the question shows that.

## Development

```bash
go test ./...            # no network needed
docker build -t arcane-mcp .
```

`AGENTS.md` describes the code and the live tests. The Python version (2.0.0, 121 tools) is under the tag `v2.0.0`.

## License

[MIT](LICENSE). This project began as a copy of [MikeCase/arcane-mcp](https://github.com/MikeCase/arcane-mcp) by Mike Case.
