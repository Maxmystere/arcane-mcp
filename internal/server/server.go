// Package server offers Arcane to AI agents over MCP. Reads run at once; every change asks the user first.
package server

import (
	"context"
	"crypto/sha256"
	"crypto/subtle"
	"errors"
	"log/slog"
	"net/http"
	"strings"
	"time"

	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/Maxmystere/arcane-mcp/internal/compose"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type tools struct {
	arcane  *arcane.Client
	approve *approver
}

const instructions = `Manages Docker Compose projects through Arcane.
To install an application: read one or two existing projects first (list_projects, get_project_file) and follow their conventions.
Put every secret in env as CHANGE_ME and refer to it as ${NAME:?explain what to set}; the user fills it in in Arcane. Never invent or ask for a password.`

// New returns the MCP server.
func New(client *arcane.Client, version string) *mcp.Server {
	s := mcp.NewServer(&mcp.Implementation{Name: "arcane-mcp", Version: version}, &mcp.ServerOptions{Instructions: instructions})
	t := &tools{client, newApprover()}
	add(s, read, "list_projects", "List Compose projects with their status, running services and pending image updates.", t.listProjects)
	add(s, read, "get_project_file", "Read a project's compose file and .env variables, or another file of its folder. Secrets are hidden.", t.getProjectFile)
	add(s, read, "list_containers", "List containers, running and stopped, with their project, state, image and ports.", t.listContainers)
	add(s, write, "create_project", "Save a new Compose project, and start it if the user chooses so. The user is asked first. Passwords, keys and tokens: write ${NAME:?what to set} in the compose file and send CHANGE_ME in env; the user sets the real value in Arcane, no tool can do that.", t.createProject)
	add(s, write, "start_project", "Start a project (compose up), replacing containers whose configuration changed. The user is asked first.", t.startProject)
	return s
}

const (
	read  = true
	write = false
)

func add[In any](s *mcp.Server, readOnly bool, name, description string, run func(context.Context, *mcp.CallToolRequest, In) (any, error)) {
	destructive, openWorld := false, false
	tool := &mcp.Tool{Name: name, Description: description, Annotations: &mcp.ToolAnnotations{
		ReadOnlyHint: readOnly, IdempotentHint: readOnly, DestructiveHint: &destructive, OpenWorldHint: &openWorld,
	}}
	mcp.AddTool(s, tool, func(ctx context.Context, req *mcp.CallToolRequest, in In) (*mcp.CallToolResult, any, error) {
		began := time.Now()
		out, err := run(ctx, req, in)
		if err != nil {
			err = errors.New(oneLine(compose.HideInText(err.Error()), 1500))
		}
		result, asIs := out.(*mcp.CallToolResult)
		if !readOnly && !(asIs && result.NeedsInput()) {
			slog.Info("change", "tool", name, "error", err, "took", time.Since(began).Round(time.Millisecond).String())
		}
		if asIs || err != nil {
			return result, nil, err
		}
		return nil, out, nil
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
