// Package server offers Arcane to AI agents over MCP. Reads run at once; every change asks the user first.
package server

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"strings"
	"time"

	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type tools struct {
	arcane  *arcane.Client
	approve *approver
}

const instructions = `Manages Docker Compose projects on one or more hosts through Arcane. Containers are managed through their project.
To install an application: read one or two existing projects first (list_projects, get_project_file) and follow their conventions.
Put every secret in env as CHANGE_ME and refer to it as ${NAME:?explain what to set}; the user fills it in in Arcane. Never invent or ask for a password.`

// New returns the MCP server.
func New(client *arcane.Client, version string) *mcp.Server {
	s := mcp.NewServer(&mcp.Implementation{Name: "arcane-mcp", Version: version}, &mcp.ServerOptions{Instructions: instructions})
	t := &tools{client, newApprover()}
	add(s, read, "list_environments", "List the Docker hosts Arcane manages, with the env_id the other tools take.", t.listEnvironments)

	add(s, read, "list_projects", "List Compose projects with their status, running services and pending image updates.", t.listProjects)
	add(s, read, "get_project", "Show one project: its services with state, health and ports, its folder, and image updates found by the last check_image_updates.", t.getProject)
	add(s, read, "get_project_file", "Read a project's compose file and .env variables, or another file of its folder. Secrets are hidden.", t.getProjectFile)
	add(s, read, "list_project_files", "List one folder of a project's files, without their content; read them with get_project_file. Left out are compose files and .env in the main folder, and folders such as .git or build anywhere; a folder Arcane may not read looks empty.", t.listProjectFiles)
	add(s, write, "create_project", "Save a new Compose project that follows the conventions of one or two existing ones, read before with get_project_file; the user is asked first and may start it at once. Never invent or ask for a password, key or token: write ${NAME:?what to set} in the compose file and send CHANGE_ME in env, then the user sets the real value in Arcane.", t.createProject)
	add(s, write, "update_project", "Change a project's compose file or .env variables, after reading them with get_project_file; the user sees the changes, is asked first and may apply them at once. Never invent or ask for a password, key or token: handle them as in create_project.", t.updateProject)
	add(s, write, "edit_project_file", "Change a text file in a project's folder with edits, or create one with content; the user sees the changes and is asked first. Never invent or ask for a password, key or token: write CHANGE_ME, then the user sets the real value in Arcane.", t.editProjectFile)
	add(s, write, "move_project_file", "Move or rename one file in a project's folder, never over another one. The user is asked first.", t.moveProjectFile)
	add(s, destroy, "delete_project_file", "Delete one file or one empty folder in a project's folder, for good. The user is asked first.", t.deleteProjectFile)
	add(s, write, "start_project", "Start a project (compose up), replacing containers whose configuration changed, or redeploy it with recreate, replacing all. The user is asked first.", t.startProject)
	add(s, write, "stop_project", "Stop a project (compose down); its volumes and files stay. The user is asked first.", t.stopProject)
	add(s, write, "restart_project", "Restart a project or one of its services, without applying changes. The user is asked first.", t.restartProject)
	add(s, write, "update_project_images", "Download the newest images of a project's tags and replace its containers. The user is asked first.", t.updateProjectImages)
	add(s, destroy, "remove_project", "Remove a project. The user is asked first and decides whether its volumes and files are deleted too.", t.removeProject)

	add(s, read, "list_containers", "List containers, running and stopped, with their project, state, image and ports.", t.listContainers)
	add(s, read, "inspect_container", "Show one container: state, health, command, mounts, networks, environment and labels. Secrets are hidden.", t.inspectContainer)
	add(s, read, "get_container_logs", "Read the newest log lines of a container, or only those that contain a text.", t.getContainerLogs)

	add(s, read, "check_image_updates", "Ask the registries for newer images of one project or the whole host, which can take a minute. Installs nothing.", t.checkImageUpdates)
	add(s, destroy, "prune_system", "Clean up a host. The user sees what is unused and picks what to remove: stopped containers and networks, images and build cache, volumes.", t.pruneSystem)
	add(s, read, "list_volumes", "List volumes with their project and whether something uses them.", t.listVolumes)
	add(s, read, "list_networks", "List networks with their project and subnets.", t.listNetworks)

	add(s, read, "get_host_info", "Show a host: system, Docker version, CPU, memory, containers, and disk space held by unused things.", t.getHostInfo)
	add(s, read, "list_activities", "List what Arcane did or is doing (deployments, updates, clean-ups), newest first.", t.listActivities)
	add(s, read, "get_activity", "Show one activity with its messages, for example why a deployment failed.", t.getActivity)
	add(s, read, "list_events", "List events of a host (started, stopped, changed, failed), newest first.", t.listEvents)
	add(s, read, "get_vulnerability_summary", "Count the known vulnerabilities in a host's scanned images.", t.getVulnerabilitySummary)
	add(s, read, "list_vulnerabilities", "List known vulnerabilities in a host's scanned images, most severe first.", t.listVulnerabilities)

	add(s, read, "check_arcane_upgrade", "Show Arcane's own version, whether a newer one exists, and how the last upgrade went.", t.checkArcaneUpgrade)
	add(s, write, "upgrade_arcane", "Upgrade Arcane itself to the newest version. The user is asked first.", t.upgradeArcane)
	return s
}

// kind is what a tool may do; clients see it as MCP hints.
type kind int

const (
	read kind = iota
	write
	destroy
)

func add[In any](s *mcp.Server, k kind, name, description string, run func(context.Context, *mcp.CallToolRequest, In) (any, error)) {
	destructive, openWorld := k == destroy, false
	tool := &mcp.Tool{Name: name, Description: description, Annotations: &mcp.ToolAnnotations{
		ReadOnlyHint: k == read, IdempotentHint: k == read, DestructiveHint: &destructive, OpenWorldHint: &openWorld,
	}}
	mcp.AddTool(s, tool, func(ctx context.Context, req *mcp.CallToolRequest, in In) (*mcp.CallToolResult, any, error) {
		began := time.Now()
		out, err := run(ctx, req, in)
		if waiting, ok := errors.AsType[*pause](err); ok {
			return waiting.result, nil, nil
		}
		if err != nil {
			err = errors.New(said(err.Error(), 1500))
		}
		if k != read {
			slog.Info("change", "tool", name, "error", err, "took", time.Since(began).Round(time.Millisecond).String())
		}
		if err != nil {
			return nil, nil, err
		}
		var text strings.Builder
		answer := json.NewEncoder(&text)
		answer.SetEscapeHTML(false) // "->" costs an agent less than "-\u003e"
		err = answer.Encode(out)
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: strings.TrimSpace(text.String())}}}, nil, err
	})
}

// Handler serves MCP over HTTP to whoever knows the token.
func Handler(s *mcp.Server, token string) (http.Handler, error) {
	if len(token) < 16 {
		return nil, errors.New("the HTTP token needs at least 16 characters")
	}
	same := func(*http.Request) *mcp.Server { return s }
	// MCP 2026-07-28 has no sessions; older clients need one to be asked for approval.
	current := mcp.NewStreamableHTTPHandler(same, &mcp.StreamableHTTPOptions{Stateless: true, PropagateRequestCancellation: true})
	older := mcp.NewStreamableHTTPHandler(same, &mcp.StreamableHTTPOptions{SessionTimeout: time.Hour})
	want := sha256.Sum256([]byte(token))
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		scheme, sent, _ := strings.Cut(r.Header.Get("Authorization"), " ")
		got := sha256.Sum256([]byte(strings.TrimSpace(sent)))
		switch {
		case r.URL.Path == "/healthz": // says nothing but that the server runs
			_, _ = w.Write([]byte("ok\n"))
		case !strings.EqualFold(scheme, "Bearer") || subtle.ConstantTimeCompare(got[:], want[:]) != 1:
			reason := "wrong token"
			if scheme == "" {
				reason = "no Authorization header"
			} else if !strings.EqualFold(scheme, "Bearer") {
				reason = "the Authorization header does not start with Bearer"
			} else if strings.HasPrefix(sent, "${") {
				reason = "the client sent a ${VARIABLE} instead of its value"
			}
			slog.Warn("refused", "reason", reason, "client", r.RemoteAddr)
			w.Header().Set("WWW-Authenticate", "Bearer")
			http.Error(w, "unauthorized", http.StatusUnauthorized)
		case r.URL.Path != "/mcp":
			http.NotFound(w, r)
		case r.Header.Get("Mcp-Protocol-Version") >= "2026-07-28":
			current.ServeHTTP(w, r)
		default:
			older.ServeHTTP(w, r)
		}
	}), nil
}
