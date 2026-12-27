package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"net/http"
	"net/url"
	"os"
	"strings"
	"testing"
	"time"

	"getarcane.dev/types/v3"
	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// Scenarios against a running server and a disposable Arcane.
// Every Docker host must carry the engine label arcane-mcp.live-test=1.

type live struct {
	*testing.T
	session   *mcp.ClientSession
	env       string
	answer    any
	questions []string
	before    func() // runs while the next question is on screen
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
	name := fmt.Sprintf("live-%x-%s", rand.Uint32(), suffix)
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

const app = `configs: {c: {content: x}}
services:
  app:
    image: busybox:1.36
    init: true
    extra_hosts: ["db:10.0.0.2"]
    ulimits: {nofile: 1024}
    mem_limit: 64m
    configs: [{source: c, target: /c, mode: 0444}]
    command: ["sh", "-c", "echo note-live > /conf/note.txt; sleep 3600"]
    volumes: ["./conf:/conf"]
`

// liveHosts returns the IDs and names of the connected hosts, after checking that they are test hosts.
func liveHosts(t *testing.T) map[string]string {
	t.Helper()
	if os.Getenv("ARCANE_LIVE_MCP_URL") == "" {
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
	return hosts
}

func dial(t *testing.T, env, protocol string) *live {
	t.Helper()
	l := &live{T: t, env: env}
	client := mcp.NewClient(&mcp.Implementation{Name: "live"}, &mcp.ClientOptions{
		ElicitationHandler: func(_ context.Context, r *mcp.ElicitRequest) (*mcp.ElicitResult, error) {
			l.questions = append(l.questions, r.Params.Message)
			if before := l.before; before != nil {
				l.before = nil
				before()
			}
			return &mcp.ElicitResult{Action: "accept", Content: map[string]any{"decision": l.answer}}, nil
		},
	})
	var err error
	l.session, err = client.Connect(t.Context(), &mcp.StreamableClientTransport{
		Endpoint: os.Getenv("ARCANE_LIVE_MCP_URL"), HTTPClient: &http.Client{Transport: bearer(os.Getenv("ARCANE_LIVE_MCP_TOKEN"))},
	}, &mcp.ClientSessionOptions{ProtocolVersion: protocol})
	if err != nil {
		t.Fatal(err)
	}
	if got := l.session.InitializeResult().ProtocolVersion; got != protocol {
		t.Fatalf("negotiated %s", got)
	}
	return l
}

func TestLive(t *testing.T) {
	for env, host := range liveHosts(t) {
		for _, protocol := range []string{"2025-11-25", "2026-07-28"} {
			t.Run(host+"/"+protocol, func(t *testing.T) {
				t.Parallel()
				dial(t, env, protocol).scenarios(host)
			})
		}
	}
}

// A container that uses the network of another project's container loses it when that one is replaced.
func TestLiveRecreate(t *testing.T) {
	for env, host := range liveHosts(t) {
		t.Run(host, func(t *testing.T) {
			t.Parallel()
			l := dial(t, env, "2026-07-28")
			vpn, user := l.project("vpn"), l.project("user")
			// It says once a second whether it has a network.
			compose := "services: {app: {image: busybox:1.36, init: true, network_mode: 'container:" + vpn + "-app-1', command: [sh, -c, 'while sleep 1; do ls /sys/class/net | grep -c eth0; done']}}"
			online := func(want string) {
				t.Helper()
				time.Sleep(3 * time.Second)
				if log := l.ok("get_container_logs", map[string]any{"container": user + "-app-1", "tail": 1})["log"].(string); !strings.HasSuffix(log, " "+want) {
					t.Errorf("online: %s instead of %s", log, want)
				}
			}
			l.answer = "start"
			l.ok("create_project", map[string]any{"name": vpn, "compose": app})
			l.ok("create_project", map[string]any{"name": user, "compose": compose})
			online("1")
			l.answer = "yes"
			l.ok("start_project", map[string]any{"project": vpn, "recreate": true})
			l.ok("start_project", map[string]any{"project": user})
			online("0")
			l.wantError("restart_project", map[string]any{"project": user}, "No such container")
			if out := l.ok("start_project", map[string]any{"project": user, "recreate": true}); out["done"] != "recreated" {
				t.Error(out)
			}
			online("1")
		})
	}
}

// changeFiles edits, moves and deletes files of a project. The user puts some there with Arcane first.
func (l *live) changeFiles() {
	name := l.project("edit")
	l.answer = "create"
	l.ok("create_project", map[string]any{"name": name, "compose": app})
	id, user := l.id(name), arcane.New(os.Getenv("ARCANE_LIVE_URL"), os.Getenv("ARCANE_LIVE_API_KEY"))
	put := func(path, content string) {
		l.Helper()
		zero := 0
		if _, err := user.ChangeFiles(l.Context(), l.env, id, []string{content}, types.WorkspaceFileChange{Operation: types.FileOpCreateFile, RelativePath: path, UploadIndex: &zero}); err != nil {
			l.Fatal(path, err)
		}
	}
	replace := func(path, content string) {
		l.Helper()
		zero := 0
		if _, err := user.ChangeFiles(l.Context(), l.env, id, []string{content}, types.WorkspaceFileChange{Operation: types.FileOpUpdateFile, RelativePath: path, UploadIndex: &zero}); err != nil {
			l.Fatal(path, err)
		}
	}
	has := func(path, want string) {
		l.Helper()
		file, err := arcane.Data[types.WorkspaceFileContent](l.Context(), user, url.Values{"relativePath": {path}}, "agents", l.env, "projects", id, "workspace", "file")
		if err != nil || file.Content != want {
			l.Errorf("%s holds %q %v", path, file.Content, err)
		}
	}
	args := func(path string, more ...any) map[string]any {
		in := map[string]any{"project": name, "path": path}
		for i := 0; i < len(more); i += 2 {
			in[more[i].(string)] = more[i+1]
		}
		return in
	}
	conf, yml := "port = 80\npassword = "+planted+"\nhost = web\n", "# mine\ndb:\n  password: "+planted+"\n\n  port: 5432   # keep\n"
	put("conf/app.conf", conf)
	put("conf/app.yml", yml)
	put("secrets/db.txt", planted)
	put("conf/bin", "\x00\x01\x02")

	port := args("conf/app.conf", "edits", edits("port = 80", "port = 81"))
	l.answer = "no"
	l.ok("edit_project_file", port)
	has("conf/app.conf", conf)
	l.answer = "yes"
	if out := l.ok("edit_project_file", port); out["done"] != "file saved" || !strings.HasSuffix(l.questions[len(l.questions)-1], "\n- port = 80\n+ port = 81") {
		l.Errorf("edit: %v %s", out, l.questions[len(l.questions)-1])
	}
	has("conf/app.conf", strings.Replace(conf, "80", "81", 1))
	l.ok("edit_project_file", args("conf/app.yml", "edits", edits("port: 5432", "port: 5433")))
	has("conf/app.yml", strings.Replace(yml, "5432", "5433", 1))

	asked := len(l.questions)
	for want, in := range map[string]map[string]any{
		"occurs 0 times": args("conf/app.conf", "edits", edits("planted-s", "x")), "hidden value": args("conf/app.conf", "edits", edits("password =", "note =")),
		"exists already": args("conf/app.conf", "content", "x"), "with update_project": args("compose.yaml", "edits", edits("a", "b")), "completely": args("secrets/db.txt", "edits", edits("a", "b")),
		"HTTP 403": args("../x", "content", "x"), "HTTP 404": args("missing", "edits", edits("a", "b")), "is a directory": args("conf", "content", "x"), "(binary)": args("conf/bin", "edits", edits("a", "b")),
	} {
		l.wantError("edit_project_file", in, want)
	}
	l.wantError("edit_project_file", args(".env", "content", "A=1"), "with update_project")
	l.wantError("move_project_file", args("secrets/db.txt", "new_path", "notes.txt"), "would be shown")
	l.wantError("delete_project_file", args("conf"), "not empty")
	if len(l.questions) != asked {
		l.Errorf("asked for nothing: %q", l.questions[asked:])
	}

	// Someone else is faster: the user is asked about the new file.
	l.before = func() { replace("conf/app.conf", "port = 81\nhost = other\n") }
	l.ok("edit_project_file", args("conf/app.conf", "edits", edits("port = 81", "port = 82")))
	if has("conf/app.conf", "port = 82\nhost = other\n"); len(l.questions) != asked+2 {
		l.Errorf("%d questions about a changed file", len(l.questions)-asked)
	}

	l.ok("edit_project_file", args("new/deep/a.txt", "content", "one\n"))
	has("new/deep/a.txt", "one\n")
	l.ok("move_project_file", args("new/deep/a.txt", "new_path", "new/deep/b.txt"))
	l.ok("move_project_file", args("new/deep/b.txt", "new_path", "conf/c.txt"))
	l.ok("move_project_file", args("conf/c.txt", "new_path", "c.txt"))
	has("c.txt", "one\n")
	l.ok("move_project_file", args("conf/bin", "new_path", "new/bin"))
	l.wantError("move_project_file", args("c.txt", "new_path", "conf/app.conf"), "already exists")
	l.wantError("move_project_file", args("c.txt", "new_path", "nowhere/c.txt"), "destination folder not found")
	l.wantError("move_project_file", args("c.txt", "new_path", "compose.yaml"), "HTTP 403")
	l.wantError("move_project_file", args("c.txt", "new_path", "../c.txt"), "Arcane refused")
	has("c.txt", "one\n")
	l.ok("delete_project_file", args("c.txt"))
	l.ok("delete_project_file", args("new/bin"))
	l.wantError("delete_project_file", args("new"), "not empty")
	l.ok("delete_project_file", args("new/deep"))
	if out := l.ok("delete_project_file", args("new")); out["done"] != "folder deleted" {
		l.Error(out)
	}
	if _, text, _ := l.call("list_project_files", args("")); !strings.Contains(text, `"total":2,`) {
		l.Errorf("left over: %s", text)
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
	for _, path := range []string{"compose.yaml", "docker-compose.yml", ".env", "/opt/docker/" + name + "/compose.yaml"} {
		l.wantError("get_project_file", map[string]any{"project": name, "path": path}, "without path")
	}
	if _, text, failed := l.call("get_project_file", map[string]any{"project": name, "path": "missing.txt"}); !failed || text != "Arcane refused (HTTP 404): project workspace file not found" {
		l.Errorf("missing file: %s", text)
	}
	if file := l.ok("get_project_file", map[string]any{"project": name, "path": "conf/note.txt"}); file["content"] != "note-live\n" {
		l.Errorf("file: %v", file)
	}

	// Look around in its folder. The container leaves behind what an agent must not follow or take for empty.
	odd := l.project("files")
	l.answer = "start"
	l.ok("create_project", map[string]any{"name": odd, "env": map[string]any{"TZ": "Europe/Paris"}, "compose": `services:
  a:
    image: busybox:1.36
    init: true
    command: ["sh", "-c", "cd /conf; mkdir -p sub/deep; echo hi > sub/b.txt; echo hello > sub/a.txt; ln -s /etc out; ln -s ../../.. up; ln -s sub in; ln -s sub/a.txt note; head -c 9 /dev/zero > bin; : > empty; chmod -R 777 sub; mkdir -m 700 locked; sleep 3600"]
    volumes: ["./conf:/conf"]
`})
	time.Sleep(time.Second)
	for args, want := range map[string]string{
		`{}`:                                    `{"total":1,"items":[{"name":"conf","type":"directory"}],"has_more":false}`,
		`{"path":"conf"}`:                       `{"total":8,"items":[{"name":"locked","type":"directory"},{"name":"sub","type":"directory"},{"name":"bin","type":"file","size_bytes":9},{"name":"empty","type":"file","size_bytes":0},{"name":"in","type":"symlink"},{"name":"note","type":"symlink"},{"name":"out","type":"symlink"},{"name":"up","type":"symlink"}],"has_more":false}`,
		`{"path":"conf/sub/"}`:                  `{"total":3,"items":[{"name":"deep","type":"directory"},{"name":"a.txt","type":"file","size_bytes":6},{"name":"b.txt","type":"file","size_bytes":3}],"has_more":false}`,
		`{"path":"conf/../conf/sub","limit":1}`: `{"total":3,"items":[{"name":"deep","type":"directory"}],"has_more":true}`,
		`{"path":"conf/sub","start":2}`:         `{"total":3,"items":[{"name":"b.txt","type":"file","size_bytes":3}],"has_more":false}`,
		`{"path":"conf/locked"}`:                `{"total":0,"items":[],"has_more":false}`, // Arcane may not read it and does not say so
		`{"path":"conf/sub/deep"}`:              `{"total":0,"items":[],"has_more":false}`,
	} {
		in := map[string]any{"project": odd}
		_ = json.Unmarshal([]byte(args), &in)
		if _, text, failed := l.call("list_project_files", in); failed || text != want {
			l.Errorf("files %s: %s", args, text)
		}
	}
	for path, want := range map[string]string{
		"..": "HTTP 403", "../" + name: "HTTP 403", "conf/../../" + name: "HTTP 403", "/etc": "HTTP 403", `..\` + name: "HTTP 403", ".": "HTTP 403",
		"conf/out": "HTTP 403", "conf/up": "HTTP 403", "conf/up/" + name: "HTTP 403", "conf/in": "HTTP 403", "conf/in/deep": "HTTP 403",
		"missing": "HTTP 404", "conf/bin": "not a folder",
	} {
		l.wantError("list_project_files", map[string]any{"project": odd, "path": path}, want)
	}
	l.wantError("list_project_files", map[string]any{"project": odd + "-not"}, "no project named")
	l.wantError("get_project_file", map[string]any{"project": odd, "path": "conf/bin"}, "(binary)")
	l.wantError("get_project_file", map[string]any{"project": odd, "path": "conf/note"}, "(symlink)")
	if file := l.ok("get_project_file", map[string]any{"project": odd, "path": "conf/empty"}); file["content"] != "" {
		l.Errorf("empty file: %v", file)
	}

	l.changeFiles()
	l.answer = "yes"
	l.wantError("delete_project_file", map[string]any{"project": odd, "path": "conf/note"}, "symlink")
	l.wantError("move_project_file", map[string]any{"project": odd, "path": "conf/in/a.txt", "new_path": "a.txt"}, "HTTP 403")
	l.wantError("delete_project_file", map[string]any{"project": odd, "path": "conf/locked"}, "Arcane refused") // looks empty

	// Look at it, restart, stop, change, start.
	if p := l.ok("get_project", map[string]any{"project": name}); p["status"] != "running" || p["services"].([]any)[0].(map[string]any)["container"] != name+"-app-1" {
		l.Errorf("project: %v", p)
	}
	l.answer = "yes"
	l.ok("restart_project", map[string]any{"project": name, "service": "app"})
	l.wantError("restart_project", map[string]any{"project": name, "service": "nope"}, "nope")
	changed := strings.Replace(app, "sleep 3600", "echo version-two; sleep 3600", 1)
	l.answer = "apply"
	l.ok("update_project", map[string]any{"project": name, "compose": changed, "env": map[string]any{"TZ": "Europe/Paris"}})
	if question := l.questions[len(l.questions)-1]; !strings.Contains(question, "\n+     command:") || !strings.Contains(question, "TZ = Europe/Paris") {
		l.Errorf("the change is not shown: %s", question)
	}
	time.Sleep(time.Second)
	if log := l.ok("get_container_logs", map[string]any{"container": name + "-app-1", "search": "VERSION"}); log["shown"] != 1.0 || !strings.Contains(log["log"].(string), "version-two") {
		l.Errorf("log: %v", log)
	}
	if c := l.ok("inspect_container", map[string]any{"container": name + "-app-1"}); c["state"] != "running" || len(c["mounts"].([]any)) != 1 {
		l.Errorf("container: %v", c)
	}
	l.answer = "yes"
	l.ok("stop_project", map[string]any{"project": name})
	if n := l.total("list_containers", map[string]any{"project": name}); n != 0 {
		l.Errorf("%d containers after the stop", n)
	}

	// Remove: the volume stays or goes as the user says.
	for answer, volumes := range map[string]int{"keep": 1, "delete": 0} {
		gone := l.project(answer)
		l.answer = "start"
		l.ok("create_project", map[string]any{"name": gone, "compose": "services: {a: {image: 'busybox:1.36', init: true, command: sleep 3600, volumes: ['data:/data']}}\nvolumes: {data: {}}\n"})
		l.answer = answer
		l.ok("remove_project", map[string]any{"project": gone})
		if n := l.total("list_volumes", map[string]any{"search": gone}); n != volumes || l.id(gone) != "" {
			l.Errorf("%s: %d volumes", answer, n)
		}
		if answer == "keep" {
			arcaneAPI(l.T, "DELETE", "agents/"+l.env+"/volumes/"+gone+"_data", nil)
		}
	}

	// A secret: placeholder, refused start, the user sets it, start.
	name = l.project("b")
	l.answer = "create"
	secret := strings.Replace(app, "    init", "    environment: {DB_PASSWORD: '${DB_PASSWORD:?set the password}'}\n    init", 1)
	l.wantError("create_project", map[string]any{"name": name, "compose": secret}, "set the password")
	l.ok("create_project", map[string]any{"name": name, "compose": secret, "env": map[string]any{"DB_PASSWORD": "CHANGE_ME"}})
	l.wantError("start_project", map[string]any{"project": name}, "DB_PASSWORD still has to be set")
	arcaneAPI(l.T, "PATCH", "agents/"+l.env+"/projects/"+l.id(name), map[string]any{"envContent": "DB_PASSWORD=" + planted + "\n"})
	l.answer = "save"
	if out := l.ok("update_project", map[string]any{"project": name, "env": map[string]any{"DB_PASSWORD": "CHANGE_ME", "OTHER": "1"}}); out["notes"] == nil {
		l.Errorf("the user's password must stay: %v", out)
	}
	l.answer = "yes"
	l.ok("start_project", map[string]any{"project": name})
	if c := l.ok("inspect_container", map[string]any{"container": name + "-app-1"}); c["env"].(map[string]any)["DB_PASSWORD"] != "[hidden]" {
		l.Errorf("container: %v", c)
	}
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
	l.answer = "start"
	l.ok("create_project", map[string]any{"name": name, "compose": app})
	l.answer = "no"
	l.call("create_project", map[string]any{"name": name + "2", "compose": app + "    privileged: true\n    environment: {X: '${NOT_SET}'}\n"})
	last := l.questions[len(l.questions)-1]
	for _, want := range []string{"privileged", "empty: NOT_SET"} {
		if !strings.Contains(last, want) {
			l.Errorf("no %q in the question: %s", want, last)
		}
	}

	// Arcane's reason for a failed start reaches the agent.
	name = l.project("d")
	l.answer = "start"
	l.wantError("create_project", map[string]any{"name": name, "compose": app + "    networks: [nope]\nnetworks: {nope: {external: true}}\n"}, "could not be found")

	// Why it failed is in the activities.
	failed := l.ok("list_activities", map[string]any{"search": name, "status": "failed"})["items"].([]any)
	if len(failed) != 1 {
		l.Fatalf("activities: %v", failed)
	}
	if a := l.ok("get_activity", map[string]any{"activity_id": failed[0].(map[string]any)["activity_id"]}); !strings.Contains(fmt.Sprint(a), "could not be found") {
		l.Errorf("activity: %v", a)
	}
	if n := l.total("list_events", map[string]any{"search": name}); n < 1 {
		l.Error("no event")
	}

	// A failed download quotes the password, also in an event that does not name the project. call looks for it in every answer.
	name = l.project("f")
	l.answer = "create"
	l.ok("create_project", map[string]any{"name": name, "compose": "services: {a: {image: 'busybox:${DB_PASSWORD:?set it}'}}\n", "env": map[string]any{"DB_PASSWORD": "CHANGE_ME"}})
	arcaneAPI(l.T, "PATCH", "agents/"+l.env+"/projects/"+l.id(name), map[string]any{"envContent": "DB_PASSWORD=" + planted + "\n"})
	l.answer = "yes"
	l.wantError("start_project", map[string]any{"project": name}, "busybox:[hidden]")
	for _, tool := range []string{"list_events", "list_activities"} {
		if _, text, _ := l.call(tool, map[string]any{"limit": 200}); !strings.Contains(text, "busybox:[hidden]") {
			l.Errorf("%s does not show the failure: %s", tool, text)
		}
		if n := l.total(tool, map[string]any{"search": planted[:9]}); n != 0 {
			l.Errorf("%s: %d matches tell that a guess was right", tool, n)
		}
	}
	l.ok("check_image_updates", map[string]any{"project": name})

	// Arcane puts global variables into the .env file, and starts a file with two documents.
	name = l.project("g")
	global := strings.ToUpper(strings.ReplaceAll(name, "-", "_"))
	for key, content := range map[string]string{global + "_TAG": "1.36", global + "_PW": "CHANGE_ME"} {
		id := arcaneAPI(l.T, "POST", "variables", map[string]any{"key": key, "value": content, "environmentIds": []string{l.env}, "allEnvironments": false, "isSecret": false, "injectIntoContainers": false})["data"].(map[string]any)["variable"].(map[string]any)["id"].(string)
		l.Cleanup(func() { arcaneAPI(l.T, "DELETE", "variables/"+id, nil) })
	}
	l.answer = "create"
	l.ok("create_project", map[string]any{"name": name, "compose": app})
	save := func(compose, env string) {
		arcaneAPI(l.T, "PATCH", "agents/"+l.env+"/projects/"+l.id(name), map[string]any{"composeContent": compose, "envContent": env})
	}
	save(strings.Replace(app, "1.36", "${VERSION}", 1), "VERSION=${"+global+"_TAG}\nDB_PASSWORD=${"+global+"_PW}\n")
	l.wantError("start_project", map[string]any{"project": name}, "DB_PASSWORD still has to be set")
	l.answer = "save"
	l.wantError("update_project", map[string]any{"project": name, "env": map[string]any{"DB_PASSWORD": "true"}}, "is set already")
	save(app+"    environment: {P: '${"+global+"_PW}'}\n", "")
	l.wantError("start_project", map[string]any{"project": name}, "the global variable "+global+"_PW")
	save(app+"    environment: {P: CHANGE_ME}\n---\nx-a: 1\n", "")
	l.wantError("start_project", map[string]any{"project": name}, "written in the compose file")
	save(strings.Replace(app, "1.36", "${VERSION}", 1), "VERSION=${"+global+"_TAG}\n")
	l.answer = "yes"
	if l.ok("start_project", map[string]any{"project": name}); !strings.Contains(l.questions[len(l.questions)-1], "app: busybox:1.36") {
		l.Errorf("the question does not show the image that starts: %s", l.questions[len(l.questions)-1])
	}
}

// What concerns a whole host.
func TestLiveHosts(t *testing.T) {
	for env, host := range liveHosts(t) {
		t.Run(host, func(t *testing.T) {
			t.Parallel()
			l := dial(t, env, "2026-07-28")
			at := "agents/" + env + "/"
			if info := l.ok("get_host_info", nil); info["cpus"].(float64) < 1 || info["docker"] == "" {
				t.Errorf("host: %v", info)
			}
			l.ok("list_networks", map[string]any{"search": "bridge"})
			if up := l.ok("check_arcane_upgrade", nil); up["current_version"] != "v3.5.0" {
				t.Errorf("version: %v", up)
			}
			if raw, err := l.session.CallTool(t.Context(), &mcp.CallToolParams{Name: "list_environments"}); err != nil || !strings.Contains(raw.Content[0].(*mcp.TextContent).Text, `"env_id":"`+env+`"`) {
				t.Error(err, raw)
			}

			// An outdated image: a build of ours has the name of a public one, until the update downloads that.
			const tag = "alpine:3.20"
			for _, image := range arcaneAPI(t, "GET", at+"images?search=alpine", nil)["data"].([]any) {
				if image := image.(map[string]any); strings.Contains(fmt.Sprint(image["repoTags"]), tag) {
					arcaneAPI(t, "DELETE", at+"images/"+image["id"].(string)+"?force=true", nil)
				}
			}
			name := l.project("old")
			l.answer = "start"
			l.ok("create_project", map[string]any{"name": name, "compose": "services:\n  a:\n    image: " + tag + "\n    init: true\n    command: sleep 3600\n    build: {dockerfile_inline: 'FROM busybox:1.36'}\n"})
			l.answer = "apply"
			l.ok("update_project", map[string]any{"project": name, "compose": "services: {a: {image: '" + tag + "', init: true, command: sleep 3600}}\n"})
			l.answer = "yes"
			if out := l.ok("update_project_images", map[string]any{"project": name}); out["done"] != "updated" || !strings.Contains(fmt.Sprint(out["notes"]), "New image: a") {
				t.Errorf("update: %v", out)
			}
			if out := l.ok("update_project_images", map[string]any{"project": name}); !strings.Contains(fmt.Sprint(out["done"]), "already up to date") {
				t.Errorf("second update: %v", out)
			}
			if out := l.ok("check_image_updates", map[string]any{"project": name}); out["checked_images"] != 1.0 {
				t.Errorf("check: %v", out)
			}
		})
	}
}

// Removes what is unused, so only on hosts other than the one Arcane runs on.
func TestLivePrune(t *testing.T) {
	for env, host := range liveHosts(t) {
		if env == "0" {
			continue
		}
		t.Run(host, func(t *testing.T) {
			l := dial(t, env, "2026-07-28")
			name := l.project("left")
			l.answer = "start"
			l.ok("create_project", map[string]any{"name": name, "compose": "services: {a: {image: 'busybox:1.36', init: true, command: sleep 3600, volumes: ['data:/data']}}\nvolumes: {data: {}}\n"})
			l.answer = "yes"
			l.ok("stop_project", map[string]any{"project": name})
			l.answer = []any{"no"}
			l.call("prune_system", nil)
			if question := l.questions[len(l.questions)-1]; !strings.Contains(question, name+"_data") || l.total("list_volumes", map[string]any{"search": name}) != 1 {
				t.Errorf("question: %s", question)
			}
			l.answer = []any{"volumes"}
			if out := l.ok("prune_system", nil); !strings.Contains(fmt.Sprint(out["result"]), "status:success") || l.total("list_volumes", map[string]any{"search": name}) != 0 {
				t.Errorf("prune: %v", out)
			}
		})
	}
}
