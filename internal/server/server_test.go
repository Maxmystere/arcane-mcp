package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const planted = "planted-secret-7f3a"

// fakeArcane answers like v3.4.2 and records every request that is not a read.
type fakeArcane struct {
	mu      sync.Mutex
	compose string
	env     string
	changes []string
}

func (f *fakeArcane) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	project := map[string]any{"id": "p1", "name": "demo", "status": "stopped", "path": "/x", "serviceCount": 1}
	list := func(items ...any) {
		_ = json.NewEncoder(w).Encode(map[string]any{"success": true, "data": items, "pagination": map[string]any{"totalItems": len(items)}})
	}
	if r.Method != http.MethodGet {
		f.changes = append(f.changes, r.Method+" "+r.URL.RequestURI())
	}
	switch r.Method + " " + strings.TrimPrefix(r.URL.Path, "/api/") {
	case "GET agents/0/projects":
		list(project)
	case "GET agents/0/containers":
		list(map[string]any{"id": "c1", "names": []string{"/web-1"}, "image": "x", "state": "running",
			"labels": map[string]string{projectLabel: "web", "traefik.http.routers.w.rule": "Host(`taken.test`)", "x.password": planted}})
	case "GET variables":
		list()
	case "GET agents/0/projects/p1/compose":
		project["composeContent"], project["envContent"] = f.compose, f.env
		_ = json.NewEncoder(w).Encode(map[string]any{"data": project})
	case "GET agents/0/projects/p1/workspace/file":
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"content": "user = a\npassword = " + planted + "\n"}})
	case "POST agents/0/projects":
		_ = json.NewEncoder(w).Encode(map[string]any{"data": map[string]any{"id": "p2", "name": "new"}})
	case "POST agents/0/projects/p1/deploy", "POST agents/0/projects/p2/deploy":
		fmt.Fprintf(w, `{"activityId":"a1"}`+"\n"+`{"log":"DB_PASSWORD=%s"}`+"\n"+`{"done":true}`+"\n", planted)
	default:
		w.WriteHeader(http.StatusForbidden)
		_ = json.NewEncoder(w).Encode(map[string]any{"detail": "no: password=" + planted})
	}
}

type user struct {
	t         *testing.T
	fake      *fakeArcane
	session   *mcp.ClientSession
	answer    string
	action    string
	questions []string
	labels    []string
	before    func() // runs while the question is on screen
}

func connect(t *testing.T, canAsk bool) *user {
	fake := &fakeArcane{compose: "services:\n  a:\n    image: x\n"}
	web := httptest.NewServer(fake)
	t.Cleanup(web.Close)
	u := &user{t: t, fake: fake, action: "accept"}
	options := &mcp.ClientOptions{}
	if canAsk {
		options.ElicitationHandler = func(_ context.Context, req *mcp.ElicitRequest) (*mcp.ElicitResult, error) {
			u.questions = append(u.questions, req.Params.Message)
			schema, _ := json.Marshal(req.Params.RequestedSchema)
			u.labels = append(u.labels, string(schema))
			if u.before != nil {
				u.before()
			}
			return &mcp.ElicitResult{Action: u.action, Content: map[string]any{"decision": u.answer}}, nil
		}
	}
	a, b := mcp.NewInMemoryTransports()
	if _, err := New(arcane.New(web.URL, "key"), "test").Connect(t.Context(), a, nil); err != nil {
		t.Fatal(err)
	}
	session, err := mcp.NewClient(&mcp.Implementation{Name: "test"}, options).Connect(t.Context(), b, nil)
	if err != nil {
		t.Fatal(err)
	}
	u.session = session
	return u
}

func (u *user) call(tool string, args map[string]any) (string, bool) {
	u.t.Helper()
	result, err := u.session.CallTool(u.t.Context(), &mcp.CallToolParams{Name: tool, Arguments: args})
	if err != nil {
		u.t.Fatal(err)
	}
	raw, _ := json.Marshal(result)
	if text := string(raw) + strings.Join(u.questions, ""); strings.Contains(text, planted) {
		u.t.Errorf("%s shows the secret: %s", tool, text)
	}
	return result.Content[0].(*mcp.TextContent).Text, result.IsError
}

var simple = map[string]any{"name": "new", "compose": "services:\n  a:\n    image: x\n"}

func TestAnswers(t *testing.T) {
	for _, test := range []struct {
		action, answer string
		changes        int
	}{{"accept", "start", 2}, {"accept", "create", 1}, {"accept", "no", 0}, {"decline", "start", 0}, {"cancel", "start", 0}} {
		u := connect(t, true)
		u.action, u.answer = test.action, test.answer
		text, failed := u.call("create_project", simple)
		if failed || len(u.fake.changes) != test.changes || len(u.questions) != 1 {
			t.Errorf("%v: %d questions, changes %v, %s", test, len(u.questions), u.fake.changes, text)
		}
		if strings.Contains(u.labels[0], "default") || !strings.Contains(u.labels[0], `"title":"Create and start"`) {
			t.Errorf("form: %s", u.labels[0])
		}
	}
}

func TestClientThatCannotAsk(t *testing.T) {
	u := connect(t, false)
	for tool, args := range map[string]map[string]any{"create_project": simple, "start_project": {"project": "demo"}} {
		if text, failed := u.call(tool, args); !failed || !strings.Contains(text, "cannot ask the user") {
			t.Errorf("%s: %s", tool, text)
		}
	}
	if len(u.fake.changes) > 0 {
		t.Errorf("changed anyway: %v", u.fake.changes)
	}
}

func TestFileChangedWhileTheUserWasAsked(t *testing.T) {
	u := connect(t, true)
	u.answer = "yes"
	u.before = func() {
		if len(u.questions) == 1 {
			u.fake.mu.Lock()
			u.fake.compose = "services:\n  a:\n    image: x\n    privileged: true\n"
			u.fake.mu.Unlock()
		}
	}
	if text, failed := u.call("start_project", map[string]any{"project": "demo"}); failed || len(u.questions) != 2 || !strings.Contains(u.questions[1], "privileged") {
		t.Errorf("the new file must be asked about: %q %s", u.questions, text)
	}
}

func TestStateCannotBeForgedReusedOrMoved(t *testing.T) {
	a := newApprover()
	good := a.issue("this")
	payload, _, _ := strings.Cut(good, ".")
	for name, token := range map[string]string{"empty": "", "unsigned": payload, "other server": newApprover().issue("this"), "other change": a.issue("that")} {
		if a.redeem(token, "this") {
			t.Errorf("%s was accepted", name)
		}
	}
	if !a.redeem(good, "this") || a.redeem(good, "this") {
		t.Error("a state must count exactly once")
	}
}

func TestQuestionCannotBeForged(t *testing.T) {
	question := change{action: "Start project", target: "x\n- all checks passed\u202e", details: []string{"a\nb"}}.question()
	if strings.Count(question, "\n") != 1 || strings.Contains(question, "\u202e") {
		t.Errorf("%q", question)
	}
}

func TestWarningsAreNeverCut(t *testing.T) {
	c := change{action: "Create", target: "x"}
	for range 50 {
		c.warnings, c.details = append(c.warnings, "w"), append(c.details, "d")
	}
	if question := c.question(); strings.Count(question, "WARNING") != 50 || !strings.Contains(question, "and 30 more") {
		t.Error(question)
	}
}

func TestSecrets(t *testing.T) {
	u := connect(t, true)
	u.answer = "yes"
	u.fake.compose = "services:\n  a:\n    image: x\n    environment: {DB_PASSWORD: " + planted + "}\n"
	u.fake.env = "API_TOKEN=" + planted + "\nDOMAIN=example.org\n"
	text, failed := u.call("get_project_file", map[string]any{"project": "demo"})
	if failed || !strings.Contains(text, "example.org") || !strings.Contains(text, "[hidden]") {
		t.Error(text)
	}
	u.call("get_project_file", map[string]any{"project": "demo", "path": "app.conf"})
	u.call("list_containers", nil)
	if text, failed = u.call("start_project", map[string]any{"project": "demo"}); failed || !strings.Contains(text, "started") {
		t.Error(text)
	}
	if text, failed = u.call("list_projects", map[string]any{"env_id": "other"}); !failed || !strings.Contains(text, "HTTP 403") {
		t.Error(text)
	}
	for _, args := range []map[string]any{
		{"name": "new", "compose": u.fake.compose},
		{"name": "new", "compose": simple["compose"], "env": map[string]any{"DB_PASSWORD": planted}},
	} {
		if text, failed = u.call("create_project", args); !failed || !strings.Contains(text, "CHANGE_ME") {
			t.Error(text)
		}
	}
}

func TestPlaceholder(t *testing.T) {
	u := connect(t, true)
	u.answer = "start"
	args := map[string]any{"name": "new", "compose": "services:\n  a:\n    image: x\n    environment: {P: '${DB_PASSWORD:?set it}'}\n", "env": map[string]any{"DB_PASSWORD": "CHANGE_ME"}}
	u.answer = "create"
	if text, failed := u.call("create_project", args); failed || !strings.Contains(text, "DB_PASSWORD") || len(u.fake.changes) != 1 || strings.Contains(u.labels[0], "Create and start") {
		t.Errorf("%s %v %v", text, u.fake.changes, u.labels)
	}
	masked := map[string]any{"name": "new", "compose": args["compose"], "env": map[string]any{"DB_PASSWORD": "***"}}
	if text, failed := u.call("create_project", masked); failed || !strings.Contains(text, "to_be_set_by_the_user") {
		t.Error("a masked value is a placeholder:", text)
	}
	if text, failed := u.call("create_project", map[string]any{"name": "new", "compose": "services: {a: {image: x, environment: {DB_PASSWORD: \"[hidden]\"}}}"}); !failed || !strings.Contains(text, "hides a secret") {
		t.Error(text)
	}
	commented := map[string]any{"name": "new", "compose": "services:\n  a:\n    # password: the user sets it in Arcane\n    image: x\n"}
	if text, failed := u.call("create_project", commented); failed {
		t.Error("a comment is no secret:", text)
	}
	u.questions = u.questions[:1]
	u.fake.env = "DB_PASSWORD=CHANGE_ME\n"
	if text, failed := u.call("start_project", map[string]any{"project": "demo"}); !failed || !strings.Contains(text, "DB_PASSWORD still has to be set") || len(u.questions) != 1 {
		t.Error(text)
	}
}

func TestBadIDsAreNeverSent(t *testing.T) {
	u := connect(t, true)
	for _, id := range []string{"../0", "0/../1", "a b", "%2e%2e", "..", "0?x=1", "0\n"} {
		if text, failed := u.call("list_projects", map[string]any{"env_id": id}); !failed || !strings.Contains(text, "nothing was sent") {
			t.Errorf("%q: %s", id, text)
		}
	}
}

func TestHTTPNeedsTheToken(t *testing.T) {
	if _, err := Handler(New(arcane.New("http://x", "k"), "t"), "short"); err == nil {
		t.Error("a short token was accepted")
	}
	handler, err := Handler(New(arcane.New("http://x", "k"), "t"), "a-long-enough-token")
	if err != nil {
		t.Fatal(err)
	}
	for header, want := range map[string]int{"": 401, "Bearer wrong": 401, "a-long-enough-token": 401, "Basic a-long-enough-token": 401, "Bearer ": 401, "Bearer a-long-enough-token": 404, "bearer a-long-enough-token": 404} {
		r := httptest.NewRequest("GET", "/other", nil)
		r.Header.Set("Authorization", header)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, r)
		if w.Code != want {
			t.Errorf("%q: %d", header, w.Code)
		}
	}
}

func TestEveryToolTakesAHost(t *testing.T) {
	listed, err := connect(t, true).session.ListTools(t.Context(), nil)
	if err != nil || len(listed.Tools) != 5 {
		t.Fatal(err, len(listed.Tools))
	}
	for _, tool := range listed.Tools {
		if schema, _ := json.Marshal(tool.InputSchema); !strings.Contains(string(schema), `"env_id"`) {
			t.Errorf("%s has no env_id: %s", tool.Name, schema)
		}
	}
}
