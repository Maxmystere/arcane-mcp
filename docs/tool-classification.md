# Tool classification

Generated from `arcane_mcp.safety.TOOLS`, the one table that decides each tool's title, its MCP
annotations and whether it asks for confirmation. Do not edit: `tests/test_classification.py`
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
once or store a compose file. A tool with a `dry_run` argument only reports while that is true
(the default). Every change is written to the audit log in every mode.

129 tools: 59 read, 40 write, 30 destructive; 35 ask for confirmation.

| tool | title | class | asks | readOnlyHint | destructiveHint | idempotentHint |
|---|---|---|:-:|:-:|:-:|:-:|
| `list_activities` | List activities | read | no | yes | no | yes |
| `get_activity` | Get activity log | read | no | yes | no | yes |
| `cancel_activity` | Cancel activity | write | no | no | no | yes |
| `clear_activity_history` | Clear activity history | destructive | yes | no | yes | yes |
| `list_events` | List events | read | no | yes | no | yes |
| `get_environment_events` | List environment events | read | no | yes | no | yes |
| `delete_event` | Delete event | destructive | yes | no | yes | yes |
| `list_containers` | List containers | read | no | yes | no | yes |
| `inspect_container` | Inspect container | read | no | yes | no | yes |
| `get_container_counts` | Count containers | read | no | yes | no | yes |
| `get_container_logs` | Get container logs | read | no | yes | no | yes |
| `get_container_stats` | Get container stats | read | no | yes | no | yes |
| `create_container` | Create container | write | no | no | no | no |
| `start_container` | Start container | write | no | no | no | yes |
| `stop_container` | Stop container | write | no | no | no | yes |
| `restart_container` | Restart container | write | no | no | no | no |
| `pause_container` | Pause container | write | no | no | no | yes |
| `unpause_container` | Unpause container | write | no | no | no | yes |
| `commit_container` | Commit container to image | write | no | no | no | no |
| `set_container_auto_update` | Set container auto-update | write | no | no | no | yes |
| `exec_in_container` | Exec in container | write | no | no | no | no |
| `kill_container` | Kill container | destructive | yes | no | yes | no |
| `remove_container` | Remove container | destructive | yes | no | yes | yes |
| `redeploy_container` | Redeploy container | destructive | yes | no | yes | no |
| `update_container` | Update container image | destructive | yes | no | yes | no |
| `list_environments` | List environments | read | no | yes | no | yes |
| `get_environment` | Get environment | read | no | yes | no | yes |
| `create_environment` | Create environment | write | no | no | no | no |
| `update_environment` | Update environment | write | yes | no | no | yes |
| `remove_environment` | Remove environment | destructive | yes | no | yes | yes |
| `list_images` | List images | read | no | yes | no | yes |
| `inspect_image` | Inspect image | read | no | yes | no | yes |
| `get_image_counts` | Count images | read | no | yes | no | yes |
| `search_images` | Search images | read | no | yes | no | yes |
| `get_image_history` | Get image history | read | no | yes | no | yes |
| `get_image_export` | Export image | read | no | yes | no | yes |
| `get_image_attestations` | Get image attestations | read | no | yes | no | yes |
| `get_image_vulnerabilities` | List image vulnerabilities | read | no | yes | no | yes |
| `get_vulnerability_summary` | Get image vulnerability summary | read | no | yes | no | yes |
| `check_image_update` | Check image update | read | no | yes | no | yes |
| `get_image_update_summary` | Get image update summary | read | no | yes | no | yes |
| `check_all_image_updates` | Check all image updates | write | no | no | no | yes |
| `scan_image_vulnerabilities` | Scan image for vulnerabilities | write | no | no | no | no |
| `pull_image` | Pull image | write | no | no | no | no |
| `build_image` | Build image | write | no | no | no | no |
| `tag_image` | Tag image | write | no | no | no | yes |
| `upload_image` | Upload image | write | no | no | no | no |
| `remove_image` | Remove image | destructive | yes | no | yes | yes |
| `prune_images` | Prune images | destructive | yes | no | yes | no |
| `list_networks` | List networks | read | no | yes | no | yes |
| `inspect_network` | Inspect network | read | no | yes | no | yes |
| `get_network_counts` | Count networks | read | no | yes | no | yes |
| `get_network_topology` | Get network topology | read | no | yes | no | yes |
| `create_network` | Create network | write | no | no | no | no |
| `connect_container_to_network` | Connect container to network | write | no | no | no | yes |
| `disconnect_container_from_network` | Disconnect container from network | write | no | no | no | yes |
| `remove_network` | Remove network | destructive | yes | no | yes | yes |
| `prune_networks` | Prune networks | destructive | yes | no | yes | no |
| `list_ports` | List published ports | read | no | yes | no | yes |
| `list_projects` | List projects | read | no | yes | no | yes |
| `find_project` | Find project | read | no | yes | no | yes |
| `projects_with_updates` | List projects with updates | read | no | yes | no | yes |
| `get_project` | Get project | read | no | yes | no | yes |
| `get_project_counts` | Count projects | read | no | yes | no | yes |
| `get_project_compose` | Get project compose file | read | no | yes | no | yes |
| `get_project_file` | Get project file | read | no | yes | no | yes |
| `get_project_runtime` | Get project runtime state | read | no | yes | no | yes |
| `pull_project_images` | Pull project images | write | no | no | no | no |
| `build_project` | Build project images | write | no | no | no | no |
| `archive_project` | Archive project | write | no | no | no | yes |
| `unarchive_project` | Unarchive project | write | no | no | no | yes |
| `restart_project` | Restart project | write | yes | no | no | no |
| `deploy_project` | Create project | write | yes | no | no | no |
| `update_project` | Update project compose | destructive | yes | no | yes | yes |
| `update_project_images` | Update project images | destructive | yes | no | yes | no |
| `update_project_services` | Update project services to new tags | destructive | yes | no | yes | no |
| `redeploy_project` | Redeploy project | destructive | yes | no | yes | no |
| `project_down` | Take project down | destructive | yes | no | yes | yes |
| `remove_project` | Remove project | destructive | yes | no | yes | yes |
| `list_registries` | List registries | read | no | yes | no | yes |
| `get_registry` | Get registry | read | no | yes | no | yes |
| `create_registry` | Create registry | write | no | no | no | no |
| `update_registry` | Update registry | write | yes | no | no | yes |
| `test_registry` | Test registry credentials | write | no | no | no | yes |
| `delete_registry` | Delete registry | destructive | yes | no | yes | yes |
| `get_docker_info` | Get Docker info | read | no | yes | no | yes |
| `get_docker_version` | Get Arcane version | read | no | yes | no | yes |
| `get_system_health` | Check system health | read | no | yes | no | yes |
| `check_system_upgrade` | Check for Arcane upgrade | read | no | yes | no | yes |
| `start_all_containers` | Start all containers | write | yes | no | no | yes |
| `start_stopped_containers` | Start stopped containers | write | yes | no | no | yes |
| `stop_all_containers` | Stop all containers | destructive | yes | no | yes | yes |
| `prune_system` | Prune system | destructive | yes | no | yes | no |
| `trigger_upgrade` | Upgrade Arcane | destructive | yes | no | yes | no |
| `get_updater_status` | Get updater status | read | no | yes | no | yes |
| `get_updater_history` | List updater history | read | no | yes | no | yes |
| `run_updater` | Run updater | destructive | yes | no | yes | no |
| `list_volumes` | List volumes | read | no | yes | no | yes |
| `inspect_volume` | Inspect volume | read | no | yes | no | yes |
| `get_volume_counts` | Count volumes | read | no | yes | no | yes |
| `get_volume_sizes` | List volume sizes | read | no | yes | no | yes |
| `get_volume_usage` | Get volume usage | read | no | yes | no | yes |
| `list_volume_backups` | List volume backups | read | no | yes | no | yes |
| `download_volume_backup` | Download volume backup | read | no | yes | no | yes |
| `browse_volume` | Browse volume | read | no | yes | no | yes |
| `read_volume_file` | Read volume file | read | no | yes | no | yes |
| `create_volume` | Create volume | write | no | no | no | no |
| `create_volume_backup` | Create volume backup | write | no | no | no | no |
| `create_volume_directory` | Create volume directory | write | no | no | no | no |
| `upload_to_volume` | Upload to volume | write | no | no | no | no |
| `delete_volume_file` | Delete volume file | destructive | yes | no | yes | yes |
| `delete_volume_backup` | Delete volume backup | destructive | yes | no | yes | yes |
| `restore_volume_backup` | Restore volume backup | destructive | yes | no | yes | no |
| `remove_volume` | Remove volume | destructive | yes | no | yes | yes |
| `prune_volumes` | Prune volumes | destructive | yes | no | yes | no |
| `get_vulnerability_summary_all` | Get vulnerability summary | read | no | yes | no | yes |
| `list_all_vulnerabilities` | List all vulnerabilities | read | no | yes | no | yes |
| `list_ignored_vulnerabilities` | List ignored vulnerabilities | read | no | yes | no | yes |
| `get_scanner_status` | Get scanner status | read | no | yes | no | yes |
| `ignore_vulnerability` | Ignore vulnerability | write | no | no | no | no |
| `unignore_vulnerability` | Remove vulnerability ignore | destructive | yes | no | yes | yes |
| `list_webhooks` | List webhooks | read | no | yes | no | yes |
| `create_webhook` | Create webhook | write | no | no | no | no |
| `update_webhook` | Update webhook | write | no | no | no | yes |
| `trigger_webhook` | Trigger webhook | write | no | no | no | no |
| `delete_webhook` | Delete webhook | destructive | yes | no | yes | yes |
| `read_audit_log` | Read audit log | read | no | yes | no | yes |
| `get_operation_status` | Check confirmation token | read | no | yes | no | yes |
| `confirm_operation` | Confirm proposed operation | destructive | no | no | yes | no |
