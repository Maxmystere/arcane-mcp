package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// The same scenarios as tests/live (Python), against a running server and a disposable Arcane.
// Every Docker host must carry the engine label arcane-mcp.live-test=1.

type live struct {
	*testing.T
	session   *mcp.ClientSession
	env       string
	answer    string
	questions []string
}

type bearer string

func (b bearer) RoundTrip(r *http.Request) (*http.Response, error) {
	r = r.Clone(r.Context())
	r.Header.Set("Authorization", "Bearer "+string(b))
	return http.DefaultTransport.RoundTrip(r)
}

// arcaneAPI is the person in front of the Arcane UI.
func arcaneAPI(t *testing.T, method, path string, body any) map[string]any {
	t.Helper()
	raw, _ := json.Marshal(body)
	r, _ := http.NewRequest(method, os.Getenv("ARCANE_LIVE_URL")+"/api/"+path, bytes.NewReader(raw))
	r.Header.Set("X-Api-Key", os.Getenv("ARCANE_LIVE_API_KEY"))
	r.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(r)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	out := map[string]any{}
	_ = json.NewDecoder(resp.Body).Decode(&out)
	if resp.StatusCode >= 300 {
		t.Fatalf("%s %s: %d %v", method, path, resp.StatusCode, out)
	}
	return out
}

func (l *live) call(tool string, args map[string]any) (map[string]any, string, bool) {
	l.Helper()
	if args == nil {
		args = map[string]any{}
	}
	args["env_id"] = l.env
	result, err := l.session.CallTool(l.Context(), &mcp.CallToolParams{Name: tool, Arguments: args})
	if err != nil {
		l.Fatal(tool, err)
	}
	raw, _ := json.Marshal(result)
	if strings.Contains(string(raw)+strings.Join(l.questions, ""), planted) {
		l.Errorf("%s shows the planted secret", tool)
	}
	text := result.Content[0].(*mcp.TextContent).Text
	out := map[string]any{}
	_ = json.Unmarshal([]byte(text), &out)
	return out, text, result.IsError
}

func (l *live) ok(tool string, args map[string]any) map[string]any {
	l.Helper()
	out, text, failed := l.call(tool, args)
	if failed {
		l.Fatalf("%s: %s", tool, text)
	}
	return out
}

func (l *live) wantError(tool string, args map[string]any, want string) {
	l.Helper()
	if _, text, failed := l.call(tool, args); !failed || !strings.Contains(text, want) {
		l.Errorf("%s: want an error with %q, got %s", tool, want, text)
	}
}

func (l *live) total(tool string, args map[string]any) int {
	l.Helper()
	return int(l.ok(tool, args)["total"].(float64))
}

func (l *live) project(suffix string) string {
	name := fmt.Sprintf("live-%x-%s", time.Now().UnixNano()&0xffffffff, suffix)
	l.Cleanup(func() {
		if id := l.id(name); id != "" {
			arcaneAPI(l.T, "DELETE", "agents/"+l.env+"/projects/"+id, map[string]any{"removeFiles": true, "removeVolumes": true})
		}
	})
	return name
}

func (l *live) id(name string) string {
	for _, p := range arcaneAPI(l.T, "GET", "agents/"+l.env+"/projects?search="+name, nil)["data"].([]any) {
		return p.(map[string]any)["id"].(string)
	}
	return ""
}

const app = `services:
  app:
    image: busybox:1.36
    init: true
    command: ["sh", "-c", "echo note-live > /conf/note.txt; sleep 3600"]
    volumes: ["./conf:/conf"]
`

func TestLive(t *testing.T) {
	url := os.Getenv("ARCANE_LIVE_MCP_URL")
	if url == "" {
		t.Skip("needs ARCANE_LIVE_MCP_URL, ARCANE_LIVE_MCP_TOKEN, ARCANE_LIVE_URL and ARCANE_LIVE_API_KEY")
	}
	hosts := map[string]string{}
	for _, item := range arcaneAPI(t, "GET", "agents", nil)["data"].([]any) {
		env := item.(map[string]any)
		id := env["id"].(string)
		if connected, _ := env["connected"].(bool); id != "0" && !connected {
			continue
		}
		if info, _ := json.Marshal(arcaneAPI(t, "GET", "agents/"+id+"/system/docker/info", nil)); !strings.Contains(string(info), "arcane-mcp.live-test=1") {
			t.Fatalf("host %s is not marked as a test host", id)
		}
		hosts[id] = env["name"].(string)
	}
	for env, host := range hosts {
		for _, protocol := range []string{"2025-11-25", "2026-07-28"} {
			t.Run(host+"/"+protocol, func(t *testing.T) {
				t.Parallel()
				l := &live{T: t, env: env}
				client := mcp.NewClient(&mcp.Implementation{Name: "live"}, &mcp.ClientOptions{
					ElicitationHandler: func(_ context.Context, r *mcp.ElicitRequest) (*mcp.ElicitResult, error) {
						l.questions = append(l.questions, r.Params.Message)
						return &mcp.ElicitResult{Action: "accept", Content: map[string]any{"decision": l.answer}}, nil
					},
				})
				var err error
				l.session, err = client.Connect(t.Context(), &mcp.StreamableClientTransport{
					Endpoint: url, HTTPClient: &http.Client{Transport: bearer(os.Getenv("ARCANE_LIVE_MCP_TOKEN"))},
				}, &mcp.ClientSessionOptions{ProtocolVersion: protocol})
				if err != nil {
					t.Fatal(err)
				}
				if got := l.session.InitializeResult().ProtocolVersion; got != protocol {
					t.Fatalf("negotiated %s", got)
				}
				l.scenarios(host)
			})
		}
	}
}

func (l *live) scenarios(host string) {
	// No changes nothing.
	name := l.project("a")
	l.answer = "no"
	if l.ok("create_project", map[string]any{"name": name, "compose": app}); l.total("list_projects", map[string]any{"search": name}) != 0 {
		l.Error("created after a No")
	}
	if !strings.Contains(l.questions[0], name) || !strings.Contains(l.questions[0], host) || !strings.Contains(l.questions[0], "busybox:1.36") {
		l.Errorf("question: %s", l.questions[0])
	}

	// Create only, then start.
	l.answer = "create"
	l.ok("create_project", map[string]any{"name": name, "compose": app})
	if n := l.total("list_containers", map[string]any{"project": name}); n != 0 {
		l.Errorf("%d containers before the start", n)
	}
	l.answer = "yes"
	if out := l.ok("start_project", map[string]any{"project": name}); out["done"] != "started" || out["activity_id"] == nil {
		l.Errorf("start: %v", out)
	}
	if item := l.ok("list_containers", map[string]any{"project": name})["items"].([]any)[0].(map[string]any); item["state"] != "running" || item["service"] != "app" {
		l.Errorf("container: %v", item)
	}
	if files := l.ok("get_project_file", map[string]any{"project": name}); files["compose"] != app {
		l.Errorf("compose file changed on the way: %v", files)
	}
	if file := l.ok("get_project_file", map[string]any{"project": name, "path": "conf/note.txt"}); file["content"] != "note-live\n" {
		l.Errorf("file: %v", file)
	}

	// A secret: placeholder, refused start, the user sets it, start.
	name = l.project("b")
	l.answer = "create"
	secret := strings.Replace(app, "    init", "    environment: {DB_PASSWORD: '${DB_PASSWORD:?set the password}'}\n    init", 1)
	l.wantError("create_project", map[string]any{"name": name, "compose": secret}, "set the password")
	l.ok("create_project", map[string]any{"name": name, "compose": secret, "env": map[string]any{"DB_PASSWORD": "CHANGE_ME"}})
	l.wantError("start_project", map[string]any{"project": name}, "DB_PASSWORD still has to be set")
	arcaneAPI(l.T, "PATCH", "agents/"+l.env+"/projects/"+l.id(name), map[string]any{"envContent": "DB_PASSWORD=" + planted + "\n"})
	l.answer = "yes"
	l.ok("start_project", map[string]any{"project": name})
	if env := l.ok("get_project_file", map[string]any{"project": name})["env"].(map[string]any); env["DB_PASSWORD"] != "[hidden]" {
		l.Errorf("env: %v", env)
	}

	// The same as an agent wrote it: list form, a sentence in the reference, a comment, a masked value.
	name = l.project("e")
	l.answer = "create"
	listed := strings.Replace(app, "    init", "    # password: set in Arcane\n    environment:\n      - DB_PASSWORD=${DB_PASSWORD:?Set the admin password in Arcane}\n    init", 1)
	if out := l.ok("create_project", map[string]any{"name": name, "compose": listed, "env": map[string]any{"DB_PASSWORD": "***"}}); out["to_be_set_by_the_user"] == nil {
		l.Errorf("placeholder: %v", out)
	}
	l.wantError("start_project", map[string]any{"project": name}, "DB_PASSWORD still has to be set")

	// Create and start in one answer; what Arcane does not mention is in the question.
	name = l.project("c")
	rule := "Host(`" + name + ".test`)"
	routed := app + "    labels: {traefik.http.routers.R.rule: \"" + rule + "\"}\n"
	l.answer = "start"
	l.ok("create_project", map[string]any{"name": name, "compose": strings.Replace(routed, ".R.", "."+name+".", 1)})
	l.answer = "no"
	l.call("create_project", map[string]any{"name": name + "2", "compose": strings.Replace(routed, ".R.", ".other-"+name+".", 1) + "    privileged: true\n    environment: {X: '${NOT_SET}'}\n"})
	last := l.questions[len(l.questions)-1]
	for _, want := range []string{"already used by " + name + "-app-1", "privileged", "empty: NOT_SET"} {
		if !strings.Contains(last, want) {
			l.Errorf("no %q in the question: %s", want, last)
		}
	}

	// Arcane's reason for a failed start reaches the agent.
	name = l.project("d")
	l.answer = "start"
	l.wantError("create_project", map[string]any{"name": name, "compose": app + "    networks: [nope]\nnetworks: {nope: {external: true}}\n"}, "could not be found")
}
