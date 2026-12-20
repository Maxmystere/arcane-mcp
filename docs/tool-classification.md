# Tool classification

Generated from `arcane_mcp.safety.TOOLS`, the one table that decides each tool's title, its MCP
annotations, whether it asks for confirmation and which tool sets it is in. Do not edit: `tests/test_classification.py`
fails when this file and the table differ. Regenerate with

    uv run python -c "from arcane_mcp.safety import classification_document as d; print(d(), end='')" > docs/tool-classification.md

* **read** — changes nothing on the Arcane side: only `GET` / `HEAD` requests, or a local helper.
  `readOnlyHint` is true for these tools and for no other.
* **write** — changes state without deleting anything (start, stop, create, pull, settings).
* **destructive** — removes or replaces something the API cannot bring back (containers, volumes,
  images, records, a running deployment). `destructiveHint` is true.

`openWorldHint` is false for every tool: the server only talks to the configured Arcane instance.

"Asks" means the tool goes through `propose_operation`. What happens then depends on
`ARCANE_MCP_CONFIRM`: `elicit` (default) asks the user through MCP elicitation and runs on an
explicit yes; `token` returns a `confirmation_token` for `confirm_operation` — a second look for
the agent, not approval by a person; `none` runs at once, for clients that ask their user before
every tool call. Every destructive tool asks, and so do the few writes that hit many containers at
once or store a compose file. With `ARCANE_MCP_CONFIRM_WRITES=1` (only with `elicit`) every
other write asks the user the same way before it runs. A tool with a `dry_run` argument only
reports while that is true (the default). Every change is written to the audit log in every mode.

"Group" is the tool's module and "core" marks the default tool set. `ARCANE_MCP_TOOLSET` selects
`core` (default), `readonly` (every tool of class read), `full` (every row) or `none`;
`ARCANE_MCP_TOOLS_INCLUDE` then adds and `ARCANE_MCP_TOOLS_EXCLUDE` removes tool names, groups,
classes or tool sets, and `ARCANE_MCP_READ_ONLY=1` leaves only class read. A tool that is not
selected is not registered.

121 tools: 56 read, 35 write, 30 destructive; 34 ask for confirmation; 26 are in `core`.

| tool | title | group | class | core | asks | readOnlyHint | destructiveHint | idempotentHint |
|---|---|---|---|:-:|:-:|:-:|:-:|:-:|
| `list_activities` | List activities | activities | read | yes | no | yes | no | yes |
| `get_activity` | Get activity log | activities | read | yes | no | yes | no | yes |
| `cancel_activity` | Cancel activity | activities | write | no | no | no | no | yes |
| `clear_activity_history` | Clear activity history | activities | destructive | no | yes | no | yes | yes |
| `list_events` | List events | activities | read | yes | no | yes | no | yes |
| `get_environment_events` | List environment events | activities | read | no | no | yes | no | yes |
| `delete_event` | Delete event | activities | destructive | no | yes | no | yes | yes |
| `list_containers` | List containers | containers | read | yes | no | yes | no | yes |
| `inspect_container` | Inspect container | containers | read | yes | no | yes | no | yes |
| `get_container_counts` | Count containers | containers | read | no | no | yes | no | yes |
| `get_container_logs` | Get container logs | containers | read | yes | no | yes | no | yes |
| `create_container` | Create container | containers | write | no | no | no | no | no |
| `start_container` | Start container | containers | write | yes | no | no | no | yes |
| `stop_container` | Stop container | containers | write | yes | no | no | no | yes |
| `restart_container` | Restart container | containers | write | yes | no | no | no | no |
| `pause_container` | Pause container | containers | write | no | no | no | no | yes |
| `unpause_container` | Unpause container | containers | write | no | no | no | no | yes |
| `commit_container` | Commit container to image | containers | write | no | no | no | no | no |
| `set_container_auto_update` | Set container auto-update | containers | write | no | no | no | no | yes |
| `kill_container` | Kill container | containers | destructive | no | yes | no | yes | no |
| `remove_container` | Remove container | containers | destructive | no | yes | no | yes | yes |
| `redeploy_container` | Redeploy container | containers | destructive | no | yes | no | yes | no |
| `update_container` | Update container image | containers | destructive | no | yes | no | yes | no |
| `list_environments` | List environments | environments | read | yes | no | yes | no | yes |
| `get_environment` | Get environment | environments | read | no | no | yes | no | yes |
| `create_environment` | Create environment | environments | write | no | no | no | no | no |
| `update_environment` | Update environment | environments | write | no | no | no | no | yes |
| `remove_environment` | Remove environment | environments | destructive | no | yes | no | yes | yes |
| `list_images` | List images | images | read | yes | no | yes | no | yes |
| `inspect_image` | Inspect image | images | read | no | no | yes | no | yes |
| `get_image_counts` | Count images | images | read | no | no | yes | no | yes |
| `search_images` | Search images | images | read | no | no | yes | no | yes |
| `get_image_history` | Get image history | images | read | no | no | yes | no | yes |
| `get_image_attestations` | Get image attestations | images | read | no | no | yes | no | yes |
| `get_image_vulnerabilities` | List image vulnerabilities | images | read | no | no | yes | no | yes |
| `get_vulnerability_summary` | Get image vulnerability summary | images | read | no | no | yes | no | yes |
| `check_image_update` | Check image update | images | read | no | no | yes | no | yes |
| `get_image_update_summary` | Get image update summary | images | read | no | no | yes | no | yes |
| `check_all_image_updates` | Check all image updates | images | write | no | no | no | no | yes |
| `scan_image_vulnerabilities` | Scan image for vulnerabilities | images | write | no | no | no | no | no |
| `pull_image` | Pull image | images | write | no | no | no | no | no |
| `build_image` | Build image | images | write | no | no | no | no | no |
| `tag_image` | Tag image | images | write | no | no | no | no | yes |
| `remove_image` | Remove image | images | destructive | no | yes | no | yes | yes |
| `prune_images` | Prune images | images | destructive | no | yes | no | yes | no |
| `list_networks` | List networks | networks | read | no | no | yes | no | yes |
| `inspect_network` | Inspect network | networks | read | no | no | yes | no | yes |
| `get_network_counts` | Count networks | networks | read | no | no | yes | no | yes |
| `get_network_topology` | Get network topology | networks | read | no | no | yes | no | yes |
| `create_network` | Create network | networks | write | no | no | no | no | no |
| `connect_container_to_network` | Connect container to network | networks | write | no | no | no | no | yes |
| `disconnect_container_from_network` | Disconnect container from network | networks | write | no | no | no | no | yes |
| `remove_network` | Remove network | networks | destructive | no | yes | no | yes | yes |
| `prune_networks` | Prune networks | networks | destructive | no | yes | no | yes | no |
| `list_ports` | List published ports | ports | read | no | no | yes | no | yes |
| `list_projects` | List projects | projects | read | yes | no | yes | no | yes |
| `find_project` | Find project | projects | read | yes | no | yes | no | yes |
| `projects_with_updates` | List projects with updates | projects | read | yes | no | yes | no | yes |
| `get_project` | Get project | projects | read | yes | no | yes | no | yes |
| `get_project_counts` | Count projects | projects | read | no | no | yes | no | yes |
| `get_project_compose` | Get project compose file | projects | read | yes | no | yes | no | yes |
| `get_project_file` | Get project file | projects | read | no | no | yes | no | yes |
| `get_project_runtime` | Get project runtime state | projects | read | no | no | yes | no | yes |
| `pull_project_images` | Pull project images | projects | write | no | no | no | no | no |
| `build_project` | Build project images | projects | write | no | no | no | no | no |
| `archive_project` | Archive project | projects | write | no | no | no | no | yes |
| `unarchive_project` | Unarchive project | projects | write | no | no | no | no | yes |
| `restart_project` | Restart project | projects | write | yes | yes | no | no | no |
| `deploy_project` | Create project | projects | write | no | yes | no | no | no |
| `update_project` | Update project compose | projects | destructive | yes | yes | no | yes | yes |
| `update_project_images` | Update project images | projects | destructive | yes | yes | no | yes | no |
| `update_project_services` | Update project services to new tags | projects | destructive | no | yes | no | yes | no |
| `redeploy_project` | Redeploy project | projects | destructive | yes | yes | no | yes | no |
| `project_up` | Start project (compose up) | projects | destructive | yes | yes | no | yes | yes |
| `project_down` | Take project down | projects | destructive | yes | yes | no | yes | yes |
| `remove_project` | Remove project | projects | destructive | no | yes | no | yes | yes |
| `list_registries` | List registries | registries | read | no | no | yes | no | yes |
| `get_registry` | Get registry | registries | read | no | no | yes | no | yes |
| `create_registry` | Create registry | registries | write | no | no | no | no | no |
| `update_registry` | Update registry | registries | write | no | yes | no | no | yes |
| `test_registry` | Test registry credentials | registries | write | no | no | no | no | yes |
| `delete_registry` | Delete registry | registries | destructive | no | yes | no | yes | yes |
| `get_docker_info` | Get Docker info | system | read | no | no | yes | no | yes |
| `get_docker_version` | Get Arcane version | system | read | no | no | yes | no | yes |
| `get_system_health` | Check system health | system | read | no | no | yes | no | yes |
| `check_system_upgrade` | Check for Arcane upgrade | system | read | no | no | yes | no | yes |
| `start_all_containers` | Start all containers | system | write | no | yes | no | no | yes |
| `start_stopped_containers` | Start stopped containers | system | write | no | yes | no | no | yes |
| `stop_all_containers` | Stop all containers | system | destructive | no | yes | no | yes | yes |
| `prune_system` | Prune system | system | destructive | no | yes | no | yes | no |
| `trigger_upgrade` | Upgrade Arcane | system | destructive | no | yes | no | yes | no |
| `get_updater_status` | Get updater status | updater | read | yes | no | yes | no | yes |
| `get_updater_history` | List updater history | updater | read | yes | no | yes | no | yes |
| `run_updater` | Run updater | updater | destructive | no | yes | no | yes | no |
| `list_volumes` | List volumes | volumes | read | no | no | yes | no | yes |
| `inspect_volume` | Inspect volume | volumes | read | no | no | yes | no | yes |
| `get_volume_counts` | Count volumes | volumes | read | no | no | yes | no | yes |
| `get_volume_sizes` | List volume sizes | volumes | read | no | no | yes | no | yes |
| `get_volume_usage` | Get volume usage | volumes | read | no | no | yes | no | yes |
| `list_volume_backups` | List volume backups | volumes | read | no | no | yes | no | yes |
| `browse_volume` | Browse volume | volumes | read | no | no | yes | no | yes |
| `read_volume_file` | Read volume file | volumes | read | no | no | yes | no | yes |
| `create_volume` | Create volume | volumes | write | no | no | no | no | no |
| `create_volume_backup` | Create volume backup | volumes | write | no | no | no | no | no |
| `delete_volume_backup` | Delete volume backup | volumes | destructive | no | yes | no | yes | yes |
| `restore_volume_backup` | Restore volume backup | volumes | destructive | no | yes | no | yes | no |
| `remove_volume` | Remove volume | volumes | destructive | no | yes | no | yes | yes |
| `prune_volumes` | Prune volumes | volumes | destructive | no | yes | no | yes | no |
| `get_vulnerability_summary_all` | Get vulnerability summary | vulnerabilities | read | no | no | yes | no | yes |
| `list_all_vulnerabilities` | List all vulnerabilities | vulnerabilities | read | no | no | yes | no | yes |
| `list_ignored_vulnerabilities` | List ignored vulnerabilities | vulnerabilities | read | no | no | yes | no | yes |
| `get_scanner_status` | Get scanner status | vulnerabilities | read | no | no | yes | no | yes |
| `ignore_vulnerability` | Ignore vulnerability | vulnerabilities | write | no | no | no | no | no |
| `unignore_vulnerability` | Remove vulnerability ignore | vulnerabilities | destructive | no | yes | no | yes | yes |
| `list_webhooks` | List webhooks | webhooks | read | no | no | yes | no | yes |
| `create_webhook` | Create webhook | webhooks | write | no | no | no | no | no |
| `update_webhook` | Update webhook | webhooks | write | no | no | no | no | yes |
| `delete_webhook` | Delete webhook | webhooks | destructive | no | yes | no | yes | yes |
| `read_audit_log` | Read audit log | operations | read | yes | no | yes | no | yes |
| `get_operation_status` | Check confirmation token | operations | read | no | no | yes | no | yes |
| `confirm_operation` | Confirm proposed operation | operations | destructive | yes | no | no | yes | no |
