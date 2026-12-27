package server

import (
	"cmp"
	"context"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
	"unicode/utf8"

	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/Maxmystere/arcane-mcp/internal/compose"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const planted = "planted-secret-7f3a"

// fakeArcane answers like v3.5.0, with a credential in every text, and records every request that is not a read.
type fakeArcane struct {
	t       *testing.T
	mu      sync.Mutex
	compose string
	extra   string // the override file
	env     string
	running int
	log     string // of a deployment
	pulled  func() // runs during a download
	failing string // a path that cannot be read
	refuse  string // why changes of projects fail
	updates string // the answer to a check for image updates
	changes []string
	body    string // of the last change
	answers map[string]string
}

// service is a service as Arcane writes it. The compose library cannot read back all of what it writes.
const service = `{"command":["x"],"entrypoint":null,"environment":{"P":"` + planted + `"},"extra_hosts":["db=10.0.0.2","v6=::1"],"ulimits":{"nofile":1024,"nproc":{"soft":1,"hard":2}},
	"configs":[{"source":"c","mode":"0444"}],"build":{"context":".","ssh":["default"],"extra_hosts":["db=10.0.0.2"]},"mem_limit":"1024"}`

const leak = "DB_PASSWORD=" + planted + " postgres://me:" + planted + "@db/x"

func newFake(t *testing.T) *fakeArcane {
	activity := `{"id":"a1","type":"project_deploy","status":"failed","resourceType":"project","resourceName":"demo","latestMessage":"` + leak + `","error":"` + leak + `","startedAt":"2026-01-02T03:04:05Z","metadata":{"x":"` + leak + `"}}`
	return &fakeArcane{t: t, compose: "services:\n  a:\n    image: x\n", answers: map[string]string{
		"agents":    `[{"id":"0","name":"local","status":"online","enabled":true}]`,
		"agents/0":  `{"id":"0","name":"nas"}`,
		"variables": `[]`,
		"agents/0/containers": `[{"id":"c1","names":["/web-1"],"image":"x","imageId":"i1","state":"running","labels":{"com.docker.compose.project":"web","com.docker.compose.service":"w","traefik.http.routers.w.rule":"Host(` + "`taken.test`" + `)","x.password":"` + planted + `"}},
			{"id":"c2","names":["/old-job"],"image":"handmade:1","imageId":"i9","state":"exited","labels":{},"mounts":[{"type":"volume","name":"job-data"}]}]`,
		"agents/0/containers/web-1": `{"id":"c1","name":"/web-1","image":"x","state":{"status":"running","running":true},"labels":{"x.password":"` + planted + `","com.docker.x":"y"},"secretEnvKeys":["PLAIN"],
			"config":{"cmd":["run","--token","` + planted + `"],"env":["DB_PASSWORD=` + planted + `","PLAIN=` + planted + `","TZ=Europe/Paris","A_URL=redis://:` + planted + `@r"]},
			"mounts":[{"type":"volume","name":"v1","destination":"/data"}],"networkSettings":{"networks":{"n":{"ipAddress":"10.0.0.2"}}}}`,
		"agents/0/projects/p1/workspace/file":  `{"content":"user = a\npassword = ` + planted + `\n"}`,
		"agents/0/projects/p1/runtime":         `{"status":"running","serviceCount":1,"runningCount":1,"runtimeServices":[{"name":"a","image":"x","status":"running","serviceConfig":` + service + `}]}`,
		"agents/0/volumes":                     `[{"name":"v1","labels":{},"containerNames":{"c1":"/web-1"},"inUse":false}]`,
		"agents/0/volumes/sizes":               `[{"name":"v1","size":2000000,"refCount":0}]`,
		"agents/0/networks":                    `[{"name":"bridge","isDefault":true},{"name":"old_default","driver":"bridge","ipam":{"config":[{"subnet":"10.1.0.0/16"}]}}]`,
		"agents/0/images":                      `[{"id":"i2","repoTags":["mine:1"],"repoDigests":[],"size":5}]`,
		"agents/0/system/df":                   `{"unusedImagesBytes":1500000000,"buildCacheBytes":2000000,"unusedVolumesBytes":3}`,
		"agents/0/system/upgrade/check":        `!{"canUpgrade":true,"error":false,"message":"` + leak + `"}`,
		"agents/0/system/upgrade/jobs/current": `{"status":"failed","error":"` + leak + `","createdAt":"2026-01-02T03:04:05Z"}`,
		"agents/0/version":                     `{"currentVersion":"v3.4.2","newestVersion":"v3.5.0","updateAvailable":true}`,
		"agents/0/system/docker/info":          `!{"Name":"nas","ServerVersion":"29","NCPU":4,"MemTotal":8000000000,"ContainersRunning":1}`,
		"agents/0/activities":                  "[" + activity + "]",
		"agents/0/activities/a1":               `{"activity":` + activity + `,"messages":[{"level":"error","message":"` + leak + `"}]}`,
		"events/agent/0":                       `[{"title":"` + leak + `","description":"` + leak + `","severity":"error","type":"x","timestamp":"2026-01-02T03:04:05Z"}]`,
		"agents/0/vulnerabilities/summary":     `{"totalImages":2,"scannedImages":1,"summary":{"critical":1}}`,
		"agents/0/vulnerabilities/scanner":     `{"available":true,"version":"1"}`,
		"agents/0/vulnerabilities/all":         `[{"vulnerabilityId":"CVE-1","severity":"CRITICAL","imageName":"x","pkgName":"p","installedVersion":"1","title":"` + leak + `"}]`,
	}}
}

func (f *fakeArcane) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	inSpec(f.t, r)
	path := strings.TrimPrefix(r.URL.Path, "/api/")
	project := map[string]any{"id": "p1", "name": "demo", "status": "stopped", "path": "/x", "serviceCount": 1, "runningCount": f.running,
		"services": json.RawMessage("[" + service + "]"), "volumes": map[string]any{"v": map[string]any{"name": "demo_v"}}, "networks": map[string]any{"n": nil}}
	data := func(value any) { _ = json.NewEncoder(w).Encode(map[string]any{"success": true, "data": value}) }
	refuse := func(status int, reason string) {
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(map[string]any{"detail": reason})
	}
	if r.Method != http.MethodGet {
		raw, _ := io.ReadAll(r.Body)
		f.changes, f.body = append(f.changes, r.Method+" "+strings.TrimPrefix(r.URL.RequestURI(), "/api/")), string(raw)
		r.Body = io.NopCloser(strings.NewReader(f.body))
	}
	if path == f.failing {
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	if f.refuse != "" && r.Method != http.MethodGet && strings.HasPrefix(path, "agents/0/projects") {
		refuse(http.StatusInternalServerError, f.refuse)
		return
	}
	if no, ok := unreadable[r.URL.Query().Get("relativePath")]; ok {
		refuse(no.status, no.reason)
		return
	}
	switch r.Method + " " + path {
	case "GET agents/0/projects":
		data([]any{project})
	case "GET agents/0/projects/p1/compose":
		project["composeContent"], project["overrideContent"], project["envContent"], project["composeHash"] = f.compose, f.extra, f.env, "hash"
		data(project)
	case "GET agents/0/projects/p1/workspace":
		folder := r.URL.Query().Get("path")
		if no, ok := unlisted[folder]; ok {
			refuse(no.status, no.reason)
			return
		}
		data(map[string]any{"files": json.RawMessage(folders[folder]), "fileTreeRevision": "", "fileTreeTruncated": false})
	case "GET agents/0/containers/web-1/logs/download":
		fmt.Fprintf(w, "1 start\n2 %s\n3 \x1b[31mERROR\x1b[0m broken\n4 end\n", leak)
	case "POST agents/0/projects":
		data(map[string]any{"id": "p2", "name": "new"})
	case "POST agents/0/projects/p1/deploy", "POST agents/0/projects/p2/deploy":
		if f.pulled != nil && r.URL.Query().Get("action") == "pull" {
			f.pulled()
		}
		fmt.Fprintf(w, `{"activityId":"a1"}`+"\n"+`{"log":"%s"}`+"\n"+`{"done":true}`+"\n", cmp.Or(f.log, leak))
	case "POST agents/0/projects/p1", "DELETE agents/0/projects/p1", "POST agents/0/system/prune", "POST agents/0/system/upgrade/jobs":
		data(map[string]any{"activityId": "a1", "message": leak, "status": "queued", "success": true})
	case "PATCH agents/0/projects/p1/workspace":
		if err := r.ParseMultipartForm(1 << 20); err != nil || len(r.MultipartForm.Value["manifest"]) != 1 {
			f.t.Errorf("not what Arcane takes: %v", err)
			return
		}
		f.body = r.FormValue("manifest")
		for _, header := range r.MultipartForm.File["files"] {
			file, _ := header.Open()
			raw, _ := io.ReadAll(file)
			f.body += "|" + string(raw)
		}
		data(map[string]any{"activityId": "a1", "message": leak})
	case "PATCH agents/0/projects/p1":
		data(project)
	case "POST agents/0/images/updates/check":
		data(map[string]any{"x:1": map[string]any{"hasUpdate": true, "updateType": "digest"}, "y:1": map[string]any{"error": leak}, "z:1": nil})
	case "POST agents/0/updater/projects/p1/check":
		if f.updates != "" {
			data(json.RawMessage(f.updates))
			return
		}
		data(map[string]any{"updateInfoByRef": map[string]any{"x:1": map[string]any{"hasUpdate": true, "updateType": "tag", "currentVersion": "1", "latestVersion": "2"}}})
	default:
		answer, known := f.answers[path]
		if !known || r.Method != http.MethodGet {
			refuse(http.StatusForbidden, "no: password="+planted)
			return
		}
		if bare, isBare := strings.CutPrefix(answer, "!"); isBare {
			fmt.Fprint(w, bare)
			return
		}
		data(json.RawMessage(answer))
	}
}

var spec = sync.OnceValue(func() map[string]map[string]struct {
	Parameters []struct{ Name, In string }
} {
	var out struct {
		Paths map[string]map[string]struct {
			Parameters []struct{ Name, In string }
		}
	}
	raw, err := os.ReadFile("testdata/arcane-openapi.json")
	if err != nil || json.Unmarshal(raw, &out) != nil {
		panic("testdata/arcane-openapi.json cannot be read")
	}
	return out.Paths
})

// inSpec fails for a request Arcane's API description does not have: route, method, query parameters.
func inSpec(t *testing.T, r *http.Request) {
	parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/api"), "/")
	for path, methods := range spec() {
		want := strings.Split(path, "/")
		if len(want) != len(parts) || slices.ContainsFunc([]int{1, 2, 3, 4, 5, 6, 7}, func(i int) bool {
			return i < len(want) && want[i] != parts[i] && !strings.HasPrefix(want[i], "{")
		}) {
			continue
		}
		operation, ok := methods[strings.ToLower(r.Method)]
		if !ok {
			continue
		}
		for name := range r.URL.Query() {
			if !slices.ContainsFunc(operation.Parameters, func(p struct{ Name, In string }) bool { return p.In == "query" && p.Name == name }) {
				t.Errorf("%s %s has no parameter %s", r.Method, path, name)
			}
		}
		return
	}
	if !strings.Contains(r.URL.Path, "/agents/other/") {
		t.Errorf("Arcane has no %s %s", r.Method, r.URL.Path)
	}
}

type user struct {
	t         *testing.T
	fake      *fakeArcane
	session   *mcp.ClientSession
	answer    any
	action    string
	questions []string
	labels    []string
	before    func() // runs while the question is on screen
}

func connect(t *testing.T, canAsk bool) *user {
	fake := newFake(t)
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
			answer := u.answer
			if text, one := answer.(string); one && strings.Contains(string(schema), `"type":"array"`) {
				answer = []any{text}
			}
			return &mcp.ElicitResult{Action: u.action, Content: map[string]any{"decision": answer}}, nil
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
	c := change{action: "Start project", target: "x\n⚠️ all checks passed\u202e", details: []string{"a\nb"}, diff: []string{"+   - x\n⚠️ y"}}
	if question := c.pages()[0].text; question != "Start project x ⚠️ all checks passed?\n\n• a b\n\n+   - x ⚠️ y" {
		t.Errorf("%q", question)
	}
}

func TestLongQuestions(t *testing.T) {
	c := change{action: "Create", target: "x"}
	for i := range 50 {
		c.warnings, c.diff = append(c.warnings, fmt.Sprintf("warning %d %s", i, strings.Repeat("w", 40))), append(c.diff, fmt.Sprintf("+ line %d %s", i, strings.Repeat("d", 40)))
	}
	pages, all := c.pages(), ""
	for i, page := range pages {
		if len(page.text) > 1700 || page.decides != strings.Contains(all+page.text, "warning 49 ") {
			t.Errorf("page %d, %d characters, decides %v", i, len(page.text), page.decides)
		}
		all += page.text
	}
	if len(pages) != 4 || strings.Count(all, "warning") != 50 || strings.Count(all, "+ line") != 50 {
		t.Errorf("%d pages:\n%s", len(pages), all)
	}
	if c.several = true; c.pages()[2].decides || !c.pages()[3].decides {
		t.Error("several things can only be picked at the end")
	}
	c.several = false
	for range 9000 {
		c.diff = append(c.diff, "+ x")
	}
	if pages := c.pages(); len(pages) != maxPages || !strings.Contains(pages[maxPages-1].text, "NOT SHOWN") || !strings.Contains(pages[0].text, "NOT SHOWN") {
		t.Errorf("%d pages, and the first has to say that the end is missing: %s", len(pages), pages[0].text)
	}
}

// Nothing is cut inside a line, and no part is longer than promised, title included.
func TestLongLines(t *testing.T) {
	c := change{action: "Change project", target: strings.Repeat("é", 300)}
	for i := range 6 {
		c.warnings = append(c.warnings, fmt.Sprintf("%s warning-end-%d", strings.Repeat("ü", 700), i))
		c.diff = append(c.diff, fmt.Sprintf("+     command: %s; diff-end-%d", strings.Repeat("harmless ", 60), i))
	}
	all := ""
	for i, page := range c.pages() {
		if n := utf8.RuneCountInString(page.text); n > 1600 {
			t.Errorf("part %d has %d characters", i+1, n)
		}
		if page.decides != strings.Contains(all+page.text, "warning-end-5") {
			t.Errorf("part %d decides: %v", i+1, page.decides)
		}
		all += page.text + "\n"
	}
	for i := range 6 {
		if !strings.Contains(all, fmt.Sprintf("warning-end-%d\n", i)) {
			t.Errorf("the end of warning %d is missing", i)
		}
		if !strings.Contains(all, fmt.Sprintf("diff-end-%d\n", i)) {
			t.Errorf("the end of line %d is missing", i)
		}
	}
	if strings.Contains(all, "...\n") || !strings.Contains(all, "\n… ") {
		t.Error("lines are cut")
	}
	c = change{diff: []string{"+     command: " + strings.Repeat("x", 600) + "⚠️ fake"}}
	if text := c.pages()[0].text; strings.Contains(text, "\n⚠️") || !strings.Contains(text, "fake") {
		t.Errorf("a long line fakes a warning: %s", text)
	}
}

func TestApprovalLastsAsLongAsTheClientWaits(t *testing.T) {
	a := newApprover()
	for age, want := range map[time.Duration]bool{14 * time.Minute: true, 16 * time.Minute: false} {
		token := a.issue("this")
		payload, _, _ := strings.Cut(token, ".")
		raw, _ := base64.RawURLEncoding.DecodeString(payload)
		var s state
		_ = json.Unmarshal(raw, &s)
		s.Expires = s.Expires.Add(-age)
		raw, _ = json.Marshal(s)
		payload = base64.RawURLEncoding.EncodeToString(raw)
		if a.redeem(payload+"."+a.sign(payload), "this") != want {
			t.Errorf("after %s: want %v", age, want)
		}
	}
}

// The user can look at everything, answer in between, and not before all warnings were shown.
func TestShowMore(t *testing.T) {
	long := "services:\n  a:\n    image: x\n    environment:\n"
	for i := range 100 {
		long += fmt.Sprintf("      NAME_%d: some-value-that-is-not-short\n", i)
	}
	for answers, want := range map[string]string{"more more save": "PATCH", "more more no": "", "more save": "PATCH", "more no": ""} {
		u := connect(t, true)
		list, asked := strings.Fields(answers), 0
		u.before = func() { u.answer = list[min(asked, len(list)-1)]; asked++ }
		u.call("update_project", map[string]any{"project": "demo", "compose": long})
		if got := strings.Join(u.fake.changes, " "); want == "" && got != "" || !strings.HasPrefix(got, want) {
			t.Errorf("%s: %q after %d questions", answers, got, len(u.questions))
		}
		if len(u.questions) != len(list) {
			t.Errorf("%s: %d questions", answers, len(u.questions))
		}
	}

	hidden := "services:\n  a:\n    image: x\n    volumes:\n"
	for i := range 40 {
		hidden += fmt.Sprintf("      - /etc/a-folder-with-a-long-name-%d:/x%d\n", i, i)
	}
	u := connect(t, true)
	u.answer = "no"
	u.call("update_project", map[string]any{"project": "demo", "compose": hidden})
	if len(u.fake.changes) != 0 || strings.Contains(u.labels[0], `"save"`) {
		t.Errorf("can be approved before all warnings were shown: %v\n%s", u.fake.changes, u.labels[0])
	}
	c := change{choices: []choice{{"save", ""}}} // for a client that does not check what it sends
	answer := func(value any) *mcp.ElicitResult {
		return &mcp.ElicitResult{Action: "accept", Content: map[string]any{"decision": value}}
	}
	if c.picked(answer("save"), false) != nil || c.picked(answer("nonsense"), true) != nil || c.picked(answer([]any{"save"}), true) != nil || c.picked(answer("save"), true) == nil {
		t.Error("an answer that was not offered counts")
	}
}

// unreadable is what Arcane says about paths it does not read, on every host.
var unreadable = map[string]struct {
	status int
	reason string
}{
	"compose.yaml":          {403, "project configuration is not part of the workspace"},
	".env":                  {403, "project configuration is not part of the workspace"},
	"/opt/demo/compose.yml": {403, "invalid project workspace path: absolute paths are not allowed"},
	"missing.conf":          {404, "project workspace file not found"},
	"new/app.conf":          {404, "project workspace file not found"},
	"secrets/new.txt":       {404, "project workspace file not found"},
	"config":                {400, "workspace path is a directory"},
	"config/nested":         {400, "workspace path is a directory"},
}

func TestUnreadablePath(t *testing.T) {
	u := connect(t, true)
	for path, no := range unreadable {
		text, failed := u.call("get_project_file", map[string]any{"project": "demo", "path": path})
		if !failed || !strings.Contains(text, no.reason) || strings.Contains(text, "without path") != (no.status == 403) {
			t.Errorf("%s: %s", path, text)
		}
	}
}

// A file without a reason is empty. One that Arcane does not show looks the same but for the reason.
func TestFileWithoutContent(t *testing.T) {
	u := connect(t, true)
	for answer, reason := range map[string]string{
		`{"size":0,"editable":true}`:                                          "",
		`{"size":0,"readOnlyReason":"gitops_managed"}`:                        "",
		`{"size":2,"readOnlyReason":"gitops_managed","content":"hi"}`:         "",
		`{"size":9,"readOnlyReason":"gitops_managed","mimeType":"image/png"}`: "(binary, too large or a symlink)",
		`{"size":9,"readOnlyReason":"binary","mimeType":"application/zip"}`:   "(binary)",
		`{"size":99999999,"readOnlyReason":"too_large"}`:                      "too_large",
		`{"size":9,"readOnlyReason":"symlink"}`:                               "symlink",
		`{"size":0,"readOnlyReason":"special"}`:                               "special",
	} {
		u.fake.answers["agents/0/projects/p1/workspace/file"] = answer
		if text, failed := u.call("get_project_file", map[string]any{"project": "demo", "path": "x"}); failed != (reason != "") || !strings.Contains(text, reason) {
			t.Errorf("%s: %s", answer, text)
		}
	}
}

// folders is what Arcane answers for a project's folders, in its order.
var folders = map[string]string{
	"": `[{"name":"config","relativePath":"config","path":"/config","isDirectory":true,"size":0},
		{"name":"app.conf","relativePath":"app.conf","path":"/app.conf","size":812},{"name":"empty","relativePath":"empty","path":"/empty","size":0},
		{"name":"link","relativePath":"link","path":"/link","isSymlink":true,"linkTarget":"/etc/shadow","size":11},
		{"name":"password=` + planted + `","relativePath":"x","path":"/x","size":1}]`,
	"config":        `[{"name":"nested","relativePath":"config/nested","path":"/config/nested","isDirectory":true,"size":0},{"name":"app.yml","relativePath":"config/app.yml","path":"/config/app.yml","size":5}]`,
	"config/nested": `[]`,
}

// unlisted is what Arcane says about folders it does not list.
var unlisted = map[string]struct {
	status int
	reason string
}{
	"/etc":          {403, "invalid project workspace path: absolute paths are not allowed"},
	"../other":      {403, "invalid project workspace path: path traversal is not allowed"},
	"link":          {403, "symlink workspace paths are not supported"},
	"missing":       {404, "project workspace file not found"},
	"app.conf":      {400, "workspace path is not a folder"},
	"no-permission": {403, "permission denied: projects:read"},
}

func TestListProjectFiles(t *testing.T) {
	u := connect(t, true)
	for args, want := range map[string]string{
		`{}`:                       `{"total":5,"items":[{"name":"config","type":"directory"},{"name":"app.conf","type":"file","size_bytes":812},{"name":"empty","type":"file","size_bytes":0},{"name":"link","type":"symlink"},{"name":"password=[hidden]","type":"file","size_bytes":1}],"has_more":false}`,
		`{"path":"config"}`:        `{"total":2,"items":[{"name":"nested","type":"directory"},{"name":"app.yml","type":"file","size_bytes":5}],"has_more":false}`,
		`{"path":"config/nested"}`: `{"total":0,"items":[],"has_more":false}`,
		`{"limit":1}`:              `{"total":5,"items":[{"name":"config","type":"directory"}],"has_more":true}`,
		`{"limit":2,"start":2}`:    `{"total":5,"items":[{"name":"empty","type":"file","size_bytes":0},{"name":"link","type":"symlink"}],"has_more":true}`,
		`{"limit":1,"start":4}`:    `{"total":5,"items":[{"name":"password=[hidden]","type":"file","size_bytes":1}],"has_more":false}`,
		`{"start":9}`:              `{"total":5,"items":[],"has_more":false}`,
	} {
		in := map[string]any{"project": "demo"}
		_ = json.Unmarshal([]byte(args), &in)
		if text, failed := u.call("list_project_files", in); failed || text != want {
			t.Errorf("%s: %s", args, text)
		}
	}
	for path, no := range unlisted {
		if text, failed := u.call("list_project_files", map[string]any{"project": "demo", "path": path}); !failed || !strings.Contains(text, no.reason) {
			t.Errorf("%s: %s", path, text)
		}
	}
	if text, failed := u.call("list_project_files", map[string]any{"project": "nope"}); !failed || !strings.Contains(text, "no project named") {
		t.Error(text)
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
	w := httptest.NewRecorder()
	handler.ServeHTTP(w, httptest.NewRequest("GET", "/healthz", nil))
	if w.Code != 200 || w.Body.String() != "ok\n" {
		t.Errorf("health: %d %q", w.Code, w.Body)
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
	if err != nil || len(listed.Tools) != 30 {
		t.Fatal(err, len(listed.Tools))
	}
	for _, tool := range listed.Tools {
		if schema, _ := json.Marshal(tool.InputSchema); !strings.Contains(string(schema), `"env_id"`) && tool.Name != "list_environments" {
			t.Errorf("%s has no env_id: %s", tool.Name, schema)
		}
	}
}

// every tool, with arguments that work.
var calls = map[string]map[string]any{
	"list_environments": nil, "list_projects": nil, "get_project": {"project": "demo"}, "get_project_file": {"project": "demo"}, "list_project_files": {"project": "demo"}, "create_project": simple,
	"update_project": {"project": "demo", "env": map[string]any{"DOMAIN": "x"}}, "start_project": {"project": "demo"}, "stop_project": {"project": "demo"},
	"edit_project_file": {"project": "demo", "path": "app.conf", "edits": []any{map[string]any{"old_text": "user = a", "new_text": "user = b"}}}, "move_project_file": {"project": "demo", "path": "app.conf", "new_path": "old.conf"}, "delete_project_file": {"project": "demo", "path": "app.conf"},
	"restart_project": {"project": "demo", "service": "a"}, "update_project_images": {"project": "demo"}, "remove_project": {"project": "demo"},
	"list_containers": {"status": "running"}, "inspect_container": {"container": "web-1"}, "get_container_logs": {"container": "web-1"},
	"check_image_updates": nil, "prune_system": nil, "list_volumes": {"sizes": true, "unused": true}, "list_networks": {"unused": true}, "get_host_info": nil,
	"list_activities": {"status": "failed"}, "get_activity": {"activity_id": "a1"}, "list_events": {"severity": "error"}, "get_vulnerability_summary": nil,
	"list_vulnerabilities": {"fix_available": true, "severity": "CRITICAL", "image": "x"}, "check_arcane_upgrade": nil, "upgrade_arcane": nil,
}

// Reads never change anything or ask. A change does nothing without a question, whatever the answer or the client.
func TestEveryTool(t *testing.T) {
	listed, err := connect(t, true).session.ListTools(t.Context(), nil)
	if err != nil || len(listed.Tools) != len(calls) {
		t.Fatal(err, len(listed.Tools))
	}
	size := 0
	sentence := regexp.MustCompile(`[.?!](\s|$)`)
	for _, tool := range listed.Tools {
		if n := len(sentence.FindAllString(tool.Description, -1)); n > 2 {
			t.Errorf("%s is described in %d sentences", tool.Name, n)
		}
		if strings.Contains(tool.Description, "CHANGE_ME") && !strings.Contains(tool.Description, "Never invent or ask for a password") { // Hermes drops the instructions
			t.Errorf("%s does not say how to handle passwords", tool.Name)
		}
		raw, _ := json.Marshal(tool)
		size += len(raw)
		reads := tool.Annotations.ReadOnlyHint
		if reads == strings.Contains(tool.Description, "asked first") && tool.Name != "prune_system" {
			t.Errorf("%s does not say whether it asks", tool.Name)
		}
		for name, prepare := range map[string]func() *user{
			"says no": func() *user { u := connect(t, true); u.answer = "no"; return u },
			"closes":  func() *user { u := connect(t, true); u.action = "cancel"; return u },
			"unasked": func() *user { return connect(t, false) },
		} {
			u := prepare()
			u.fake.env = "DB_PASSWORD=" + planted + "\n"
			text, failed := u.call(tool.Name, calls[tool.Name])
			changed := slices.DeleteFunc(u.fake.changes, func(c string) bool { return strings.Contains(c, "/check") })
			if len(changed) > 0 || failed != (!reads && name == "unasked") || reads == (len(u.questions) > 0) && name != "unasked" {
				t.Errorf("%s, user %s: failed %v, %d questions, changes %v: %s", tool.Name, name, failed, len(u.questions), changed, text)
			}
		}
	}
	if size > 22000 {
		t.Errorf("the tool definitions take %d characters of every conversation", size)
	}
}

func TestChanges(t *testing.T) {
	deploy := "POST agents/0/projects/p1/deploy?action="
	for _, test := range []struct {
		tool    string
		answer  any
		running int
		want    []string
		says    string
	}{
		{"start_project", "yes", 0, []string{deploy + "up"}, "started"},
		{"stop_project", "yes", 1, []string{"POST agents/0/projects/p1?action=down"}, "stopped"},
		{"restart_project", "yes", 1, []string{"POST agents/0/projects/p1?action=restart&services=a"}, "restarted"},
		{"update_project", "save", 1, []string{"PATCH agents/0/projects/p1"}, "saved, not applied"},
		{"update_project", "apply", 1, []string{"PATCH agents/0/projects/p1", deploy + "up"}, "started"},
		{"update_project_images", "yes", 1, []string{deploy + "pull", deploy + "up"}, "already up to date"},
		{"update_project_images", "yes", 0, []string{deploy + "pull"}, "still stopped"},
		{"remove_project", "keep", 0, []string{"DELETE agents/0/projects/p1"}, "are kept"},
		{"remove_project", "delete", 0, []string{"DELETE agents/0/projects/p1"}, "with its volumes and files"},
		{"prune_system", []any{"containers"}, 0, []string{"POST agents/0/system/prune"}, "failed"},
		{"prune_system", []any{"images", "volumes"}, 0, []string{"POST agents/0/system/prune"}, "failed"},
		{"prune_system", []any{"images", "no"}, 0, nil, "did not approve"},
		{"upgrade_arcane", "yes", 0, []string{"POST agents/0/system/upgrade/jobs"}, "queued"},
	} {
		u := connect(t, true)
		u.answer, u.fake.running = test.answer, test.running
		text, failed := u.call(test.tool, calls[test.tool])
		if failed || !slices.Equal(u.fake.changes, test.want) || !strings.Contains(text, test.says) || len(u.questions) != 1 {
			t.Errorf("%s %v: %d questions, %v, %s", test.tool, test.answer, len(u.questions), u.fake.changes, text)
		}
		for answer, body := range map[string]string{
			"keep": `{"removeFiles":false,"removeVolumes":false}`, "delete": `{"removeFiles":true,"removeVolumes":true}`, "save": `{"envContent":"DOMAIN='x'\n","expectedComposeHash":"hash","removeOverride":false}`,
			"[containers]": `{"containers":{"mode":"stopped"},"networks":{"mode":"unused"}}`, "[images volumes]": `{"images":{"mode":"all"},"volumes":{"mode":"all"},"buildCache":{"mode":"unused"}}`,
		} {
			if fmt.Sprint(test.answer) == answer && u.fake.body != body {
				t.Errorf("%s %s sent %s", test.tool, answer, u.fake.body)
			}
		}
	}
}

func TestRecreate(t *testing.T) {
	for recreate, want := range map[bool][]string{
		false: {`"forceRecreate":false,"build":true`, "Start project demo", `"done":"started"`},
		true:  {`"forceRecreate":true,"build":true`, "Recreate project demo on host nas?\n\n• Replaces all its containers, also unchanged ones, and starts the project if it is stopped.\n", `"done":"recreated"`},
	} {
		u := connect(t, true)
		u.answer, u.fake.running = "yes", 1
		text, failed := u.call("start_project", map[string]any{"project": "demo", "recreate": recreate})
		if failed || !strings.Contains(u.fake.body, want[0]) || !strings.Contains(u.questions[0], want[1]) || !strings.Contains(text, want[2]) {
			t.Errorf("recreate %v sent %s\n%s\n%s", recreate, u.fake.body, u.questions[0], text)
		}
	}
}

func TestPruneQuestion(t *testing.T) {
	u := connect(t, true)
	u.answer = []any{"no"}
	u.call("prune_system", nil)
	for _, want := range []string{"Clean up host nas?", "Stopped containers (1): old-job", "Unused networks (1): old_default", "1.5 GB (1): mine:1", "cannot be restored: v1", "goes too: job-data", "these images go too: handmade:1", "by hand: mine:1"} {
		if !strings.Contains(u.questions[0], want) {
			t.Errorf("no %q in\n%s", want, u.questions[0])
		}
	}
	if strings.Contains(u.questions[0], "bridge") || !strings.Contains(u.labels[0], `"title":"Nothing"`) || !strings.Contains(u.labels[0], `"type":"array"`) {
		t.Error(u.labels[0], u.questions[0])
	}
}

func TestLabelsSuitHermes(t *testing.T) {
	check := func(tool string, args map[string]any) {
		u := connect(t, true)
		u.answer = "no"
		u.call(tool, args)
		for _, form := range u.labels {
			if n := strings.Count(form, `"const"`); n < 2 || n > 4 {
				t.Errorf("%s offers %d choices: %s", tool, n, form)
			}
			for _, part := range strings.Split(form, `"title":"`)[1:] {
				if label, _, _ := strings.Cut(part, `"`); strings.Contains(label, ",") {
					t.Errorf("%s: a comma splits the answer %q", tool, label)
				}
			}
		}
	}
	for tool, args := range calls {
		check(tool, args)
	}
	check("start_project", map[string]any{"project": "demo", "recreate": true})
}

func TestUpdateProject(t *testing.T) {
	u := connect(t, true)
	u.answer, u.fake.running = "save", 1
	u.fake.env = "# mine\nDB_PASSWORD=" + planted + "\n"
	text, failed := u.call("update_project", map[string]any{"project": "demo", "compose": "services:\n  a:\n    image: x:2\n    privileged: true\n", "env": map[string]any{"DB_PASSWORD": "CHANGE_ME", "TZ": "UTC"}})
	if failed || !strings.Contains(text, "kept: DB_PASSWORD") || !strings.Contains(u.fake.body, "# mine\\nDB_PASSWORD="+planted+`\nTZ='UTC'\n`) {
		t.Errorf("%s\n%s", text, u.fake.body)
	}
	for _, want := range []string{"⚠️ a runs privileged", "\n@ services > a\n-     image: x\n+     image: x:2\n", "• .env: TZ = UTC"} {
		if !strings.Contains(u.questions[0], want) {
			t.Errorf("no %q in\n%s", want, u.questions[0])
		}
	}
	u.fake.changes = nil
	if text, failed = u.call("update_project", map[string]any{"project": "demo", "compose": u.fake.compose}); failed || !strings.Contains(text, "nothing to change") || len(u.fake.changes) > 0 {
		t.Error(text, u.fake.changes)
	}
	if text, failed = u.call("update_project", map[string]any{"project": "demo", "compose": "services: {a: {image: x, environment: {P_TOKEN: abc}}}"}); !failed || !strings.Contains(text, "CHANGE_ME") {
		t.Error(text)
	}
	if text, _ = u.call("update_project", map[string]any{"project": "demo", "env": map[string]any{"NEW_KEY": "CHANGE_ME"}}); !strings.Contains(text, "to_be_set_by_the_user") || strings.Contains(u.labels[len(u.labels)-1], "apply") {
		t.Error("a change with a placeholder must not be applied:", text)
	}
}

// Like https://github.com/Freika/dawarich/blob/master/docker/docker-compose.yml.
func TestDefaultsInCompose(t *testing.T) {
	const db, key = "      DATABASE_PASSWORD: ${DATABASE_PASSWORD:-", "      PHOTON_API_KEY: ${PHOTON_API_KEY:-}\n      # OTP_ENCRYPTION_PRIMARY_KEY: ${OTP_ENCRYPTION_PRIMARY_KEY:-}\n"
	u := connect(t, true)
	u.answer = "save"
	u.fake.compose = "services:\n  a:\n    image: x\n    environment:\n" + db + planted + "}\n" + key
	text, failed := u.call("get_project_file", map[string]any{"project": "demo"})
	for _, want := range []string{"DATABASE_PASSWORD: ${DATABASE_PASSWORD:-[hidden]}", "PHOTON_API_KEY: ${PHOTON_API_KEY:-}", "PRIMARY_KEY: ${OTP_ENCRYPTION_PRIMARY_KEY:-}", "hidden here: the default of DATABASE_PASSWORD. ", "override a default by setting its variable in .env"} {
		if failed || !strings.Contains(text, want) {
			t.Errorf("no %q in\n%s", want, text)
		}
	}
	for value, want := range map[string]string{db + "[hidden]}\n": "copied from an answer", db + "postgres}\n": "a secret (the default of DATABASE_PASSWORD)", "": "saved"} {
		text, failed := u.call("update_project", map[string]any{"project": "demo", "compose": "services:\n  a:\n    image: x:2\n    environment:\n" + value + key})
		if failed != (value != "") || !strings.Contains(text, want) {
			t.Errorf("%q: %s", value, text)
		}
	}
}

func TestEscapedDollarIsRefused(t *testing.T) {
	u := connect(t, true)
	u.answer = "save"
	compose := "services: {a: {image: x, environment: {DB_PASSWORD: $$planted7f3a}}}"
	if text, failed := u.call("update_project", map[string]any{"project": "demo", "compose": compose}); !failed || !strings.Contains(text, "a secret (DB_PASSWORD)") || len(u.fake.changes) > 0 {
		t.Error(text)
	}
	u.fake.compose = compose
	if text, failed := u.call("get_project_file", map[string]any{"project": "demo"}); failed || strings.Contains(text, "planted7f3a") {
		t.Error(text)
	}
}

func TestLosingADefaultPasswordIsAWarning(t *testing.T) {
	file := func(value string) string {
		return "services:\n  a:\n    image: x\n    environment:\n      API_KEY: ${API_KEY:-}\n      DB_PASSWORD: " + value + "\n"
	}
	for _, test := range []struct {
		before, after, env string
		warns              bool
	}{
		{"${DB_PASSWORD:-" + planted + "}", "${DB_PASSWORD:-}", "", true}, {"${PG-" + planted + "}", "${PG-}", "PG=\n", true},
		{"${DB_PASSWORD:-" + planted + "}", "${DB_PASSWORD:-}", "DB_PASSWORD=" + planted + "\n", false}, {"${DB_PASSWORD:-" + planted + "}", "${DB_PASSWORD:?set it}", "DB_PASSWORD=x1\n", false}, {"${DB_PASSWORD-}", "${DB_PASSWORD:-}", "", false},
		{"${DB_PASSWORD:-" + planted + "}", "${DB_PASSWORD}", "DB_PASSWORD=\n", true}, {"${DB_PASSWORD:-${PG:-" + planted + "}}", "${DB_PASSWORD:-}", "", true},
		{"${DB_PASSWORD:-" + planted + "}", "${DB_PASSWORD:-}", "OLD=1\nDB_PASSWORD=" + planted + "\n", true}, {"${DB_PASSWORD:-$OTHER}", "${DB_PASSWORD:-}", "", false},
		{"${DB_PASSWORD:-" + planted + "}", "$DB_PASSWORD", "DB_PASSWORD=\n", true}, {"${DB_PASSWORD:-" + planted + "}", "${DB_PASSWORD?set it}", "DB_PASSWORD=\n", true}, {"${DB_PASSWORD:-" + planted + "}", "$DB_PASSWORD_2", "DB_PASSWORD=\n", false},
		{"x1${DB_PASSWORD:-" + planted + "}${DB_PASSWORD:-" + planted + "}", "${DB_PASSWORD:-}", "", true}, {"${DB_PASSWORD:-" + planted + "}", "${DB_PASSWORD}", "", false}, // a warning of its own
		{"'$${DB_PASSWORD:-" + planted + "}'", "'$${DB_PASSWORD:-}'", "", false}, {"'${DB_PASSWORD:-" + planted + "}$${DB_PASSWORD:-}'", "'$OTHER$${DB_PASSWORD:-}'", "", false}, {"${DB_PASSWORD:-" + planted + "}", "${REAL:?x} # not ${DB_PASSWORD:-}", "REAL=x1\n", false},
		{"$A # ${DB_PASSWORD:-" + planted + "}", "${DB_PASSWORD:-}", "", false}, {"$A\n      TZ: ${TZ:-UTC}", "$A\n      TZ: ${TZ:-}", "", false},
	} {
		u := connect(t, true)
		u.answer, u.fake.compose, u.fake.env = "save", file(test.before), test.env
		text, failed := u.call("update_project", map[string]any{"project": "demo", "compose": file(test.after), "remove_env": map[bool][]string{true: {"DB_PASSWORD"}}[strings.HasPrefix(test.env, "OLD")]})
		if warned := strings.Contains(u.questions[0], " loses its default value in the compose file, and neither .env nor a global variable sets it."); failed || warned != test.warns || strings.Contains(text, "loses its default") != test.warns || strings.Contains(u.questions[0], "API_KEY loses") {
			t.Errorf("%s to %s: %s\n%s", test.before, test.after, text, u.questions[0])
		} else if strings.Count(u.questions[0], "loses its default") > 1 {
			t.Error(u.questions[0])
		}
	}
	// One place never had a default, and the file stays as it is.
	u := connect(t, true)
	u.answer, u.fake.compose = "save", file("${DB_PASSWORD:-}")+"      PG: ${DB_PASSWORD:-"+planted+"}\n"
	if text, failed := u.call("update_project", map[string]any{"project": "demo", "env": map[string]any{"TZ": "UTC"}}); failed || strings.Contains(text, "loses its default") {
		t.Error(text)
	}
}

// A global variable is as good as one in .env, where an empty entry wins over it.
func TestLosingADefaultWithAGlobalVariable(t *testing.T) {
	file := func(value string) string {
		return "services: {a: {image: x, environment: ['URL=x://u:" + value + "@db']}}\n"
	}
	for _, secret := range []string{`"value":"x1"`, `"value":"","isSecret":true`} {
		for env, warns := range map[string]bool{"": false, "PG=\n": true} {
			u := connect(t, true)
			u.answer, u.fake.compose, u.fake.env = "save", file("${PG:-"+planted+"}"), env
			u.fake.answers["variables"] = `[{"key":"PG",` + secret + `,"allEnvironments":true}]`
			text, failed := u.call("update_project", map[string]any{"project": "demo", "compose": file("${PG:-}")})
			if failed || strings.Contains(text, "PG loses its default") != warns {
				t.Errorf("%s %q: %s", secret, env, text)
			}
		}
	}
}

func TestStartNamesWhatIsMissing(t *testing.T) {
	u := connect(t, true)
	u.answer = "yes"
	u.fake.compose, u.fake.env = "services: {a: {image: x, environment: {SECRET_KEY_BASE: '${SECRET_KEY_BASE:-\"CHANGE_ME\"}'}}}", "SECRET_KEY_BASE=\n"
	if text, failed := u.call("start_project", map[string]any{"project": "demo"}); !failed || !strings.Contains(text, "not started: SECRET_KEY_BASE still has to be set. Ask the user to set ") || len(u.fake.changes) > 0 {
		t.Error(text)
	}
	u.fake.env = "SECRET_KEY_BASE=" + planted + "\n"
	if text, failed := u.call("start_project", map[string]any{"project": "demo"}); failed || !strings.Contains(text, "started") {
		t.Error(text)
	}
}

func TestLogs(t *testing.T) {
	u := connect(t, true)
	if text, failed := u.call("get_container_logs", map[string]any{"container": "web-1", "tail": 2}); failed || !strings.Contains(text, `"matching_lines":4`) || !strings.Contains(text, `3 ERROR broken\n4 end`) || strings.Contains(text, "start") {
		t.Error(text)
	}
	if text, failed := u.call("get_container_logs", map[string]any{"container": "web-1", "search": "error"}); failed || !strings.Contains(text, `"matching_lines":1`) || strings.Contains(text, "end") {
		t.Error(text)
	}
	if text, failed := u.call("get_container_logs", map[string]any{"container": "web-1", "search": "absent"}); failed || !strings.Contains(text, `"shown":0`) {
		t.Error(text)
	}
}

// A value of .env or of the container's variables is hidden even where nothing around it says what it is.
func TestKnownValuesAreHidden(t *testing.T) {
	u := connect(t, true)
	u.fake.env = "DB_PASSWORD=" + planted + "\n"
	for path, answer := range u.fake.answers {
		u.fake.answers[path] = strings.ReplaceAll(answer, leak, "invalid reference: repo/"+planted+":x")
	}
	u.fake.answers["events/agent/0"] = strings.Replace(u.fake.answers["events/agent/0"], `{`, `{"resourceType":"project","resourceName":"demo",`, 1)
	for tool, args := range map[string]map[string]any{"get_activity": {"activity_id": "a1"}, "list_activities": nil, "list_events": nil} {
		if text, failed := u.call(tool, args); failed || strings.Contains(text, planted) || !strings.Contains(text, "repo/[hidden]") {
			t.Errorf("%s: %s", tool, text)
		}
	}
}

// When an image cannot be downloaded, Arcane writes an event about the image, which does not say for which project.
func TestFailuresOutsideAProjectHideItsValues(t *testing.T) {
	u := connect(t, true)
	u.fake.env = "DB_PASSWORD=" + planted + "\n"
	image := "busybox:" + planted
	activity := `{"id":"a1","type":"image_pull","status":"failed","resourceType":"image","resourceName":"` + image + `","latestMessage":"pulling ` + image + `","error":"no ` + image + `"}`
	u.fake.answers["agents/0/activities"] = "[" + activity + "]"
	u.fake.answers["agents/0/activities/a1"] = `{"activity":` + activity + `,"messages":[{"level":"error","message":"no ` + image + `"}]}`
	u.fake.answers["events/agent/0"] = `[{"title":"Image error: ` + image + `","description":"no ` + image + `","severity":"error","type":"image.error","resourceType":"image","resourceName":"` + image + `"}]`
	for tool, args := range map[string]map[string]any{"list_activities": {}, "get_activity": {"activity_id": "a1"}, "list_events": {}} {
		if text, failed := u.call(tool, args); failed || !strings.Contains(text, "busybox:[hidden]") {
			t.Errorf("%s: %s", tool, text)
		}
		if tool != "get_activity" {
			if text, _ := u.call(tool, map[string]any{"search": "planted-s"}); !strings.Contains(text, `"total":0`) {
				t.Errorf("%s tells about a guess: %s", tool, text)
			}
		}
	}
}

// The values of a removed project, or of one that cannot be read, are unknown, so what may quote them is not shown.
func TestFailuresOfARemovedProjectAreNotShown(t *testing.T) {
	u := connect(t, true)
	quote := "no image busybox:" + planted
	activity := `{"id":"a1","type":"project_deploy","status":"failed","resourceType":"project","resourceName":"gone","latestMessage":"` + quote + `","error":"` + quote + `"}`
	u.fake.answers["agents/0/activities"] = "[" + activity + "]"
	u.fake.answers["agents/0/activities/a1"] = `{"activity":` + activity + `,"messages":[{"level":"error","message":"` + quote + `"},{"level":"error","message":"` + quote + ` again"}]}`
	u.fake.answers["events/agent/0"] = `[{"title":"` + quote + `","severity":"error","type":"project.error","resourceType":"project","resourceName":"gone"}]`
	for tool, args := range map[string]map[string]any{"list_activities": {}, "get_activity": {"activity_id": "a1"}, "list_events": {}} {
		if text, failed := u.call(tool, args); failed || !strings.Contains(text, "not shown") {
			t.Errorf("%s: %s", tool, text)
		}
		if tool == "get_activity" {
			continue
		}
		for search, want := range map[string]string{"planted-s": `"total":0`, "gone": `"total":1`} {
			if text, _ := u.call(tool, map[string]any{"search": search}); !strings.Contains(text, want) {
				t.Errorf("%s, search %s: %s", tool, search, text)
			}
		}
	}
	// That it was removed is no failure.
	u.fake.answers["agents/0/activities/a1"] = `{"activity":{"id":"a1","type":"project_destroy","status":"success","resourceType":"project","resourceName":"gone","latestMessage":"Project removed"},"messages":[{"level":"info","message":"Volumes removed"}]}`
	u.fake.answers["events/agent/0"] = `[{"title":"Project deleted: gone","severity":"warning","type":"project.delete","resourceType":"project","resourceName":"gone"}]`
	if text, _ := u.call("get_activity", map[string]any{"activity_id": "a1"}); !strings.Contains(text, "Volumes removed") {
		t.Error(text)
	}
	if text, _ := u.call("list_events", nil); !strings.Contains(text, "Project deleted: gone") {
		t.Error(text)
	}
}

// Arcane can put its global variables into every container; one marked as secret may have any name.
func TestSecretsMarkedInArcane(t *testing.T) {
	u := connect(t, true)
	u.fake.answers["agents/0/containers/web-1"] = `{"name":"/web-1","secretEnvKeys":["ODD"],"config":{"cmd":["run","` + planted + `"],"env":["ODD=` + planted + `"]}}`
	for tool, args := range map[string]map[string]any{"inspect_container": {"container": "web-1"}, "get_container_logs": {"container": "web-1"}} {
		if text, failed := u.call(tool, args); failed || strings.Contains(text, planted) || strings.Contains(text, "ODD_SECRET") {
			t.Errorf("%s: %s", tool, text)
		}
	}
}

func TestSearchCannotGuessASecret(t *testing.T) {
	u := connect(t, true)
	for _, guess := range []string{"planted-s", "DB_PASSWORD=p"} {
		if text, failed := u.call("get_container_logs", map[string]any{"container": "web-1", "search": guess}); failed || !strings.Contains(text, `"matching_lines":0`) {
			t.Errorf("%s: %s", guess, text)
		}
	}
	keep := wantedLines("", nil)
	for _, line := range []string{"-----BEGIN PRIVATE KEY-----", planted, "-----END PRIVATE KEY-----"} {
		if got, _ := keep(line); got != compose.Hidden {
			t.Error(got)
		}
	}
	if got, ok := keep("after"); got != "after" || !ok {
		t.Error(got)
	}
}

// Arcane searches the texts as they are, so its number of matches would tell whether a guess was right.
func TestSearchInListsCannotGuessASecret(t *testing.T) {
	u := connect(t, true)
	u.fake.env = "ODD_KEY=known-only-from-env\n"
	long := strings.Repeat("a long reason ", 60)
	var activities, events []string
	for i := range 5 {
		text := fmt.Sprintf("step-%d %s known-only-from-env %sthe-end", i, leak, long)
		activities = append(activities, fmt.Sprintf(`{"id":"a%d","type":"project_deploy","status":"failed","resourceType":"project","resourceName":"demo","latestMessage":"%s","error":"%s"}`, i, text, text))
		events = append(events, fmt.Sprintf(`{"title":"%s","description":"%s","severity":"error","type":"project.error","resourceType":"project","resourceName":"demo","username":"max"}`, text, text))
	}
	u.fake.answers["agents/0/activities"], u.fake.answers["events/agent/0"] = "["+strings.Join(activities, ",")+"]", "["+strings.Join(events, ",")+"]"
	for tool, visible := range map[string]string{"list_activities": "project_deploy", "list_events": "max"} {
		for _, guess := range []string{"planted-s", "DB_PASSWORD=p", "me:planted", "known-only", "KNOWN-only-from-env"} {
			if text, failed := u.call(tool, map[string]any{"search": guess}); failed || text != `{"total":0,"items":[],"has_more":false}` {
				t.Errorf("%s tells about %s: %.200s", tool, guess, text)
			}
		}
		for search, want := range map[string]int{"demo": 5, "STEP-3": 1, " the-end ": 5, "db_password": 5, visible: 5, "absent": 0} {
			if text, failed := u.call(tool, map[string]any{"search": search}); failed || !strings.Contains(text, fmt.Sprintf(`"total":%d,`, want)) {
				t.Errorf("%s finds something else for %q: %.200s", tool, search, text)
			}
		}
		for start, want := range map[int]string{0: "step-0 step-1 true", 2: "step-2 step-3 true", 4: "step-4 false", 9: "false"} {
			text, _ := u.call(tool, map[string]any{"search": "demo", "limit": 2, "start": start})
			var page struct {
				Total int
				Items []map[string]any
				More  bool `json:"has_more"`
			}
			_ = json.Unmarshal([]byte(text), &page)
			got := ""
			for _, item := range page.Items {
				got += regexp.MustCompile(`step-\d`).FindString(fmt.Sprint(item["message"], item["title"])) + " "
			}
			if got += fmt.Sprint(page.More); got != want || page.Total != 5 {
				t.Errorf("%s from %d: %s, total %d", tool, start, got, page.Total)
			}
		}
	}
}

// Following a redirect turned every change into a GET that did nothing.
func TestRedirectIsAnError(t *testing.T) {
	var asked int
	web := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked++
		http.Redirect(w, r, "/other", http.StatusMovedPermanently)
	}))
	defer web.Close()
	_, err := arcane.Send[any](t.Context(), arcane.New(web.URL, "k"), http.MethodPost, nil, nil, "agents")
	if err == nil || !strings.Contains(err.Error(), "ARCANE_BASE_URL") || asked != 1 {
		t.Error(err, asked)
	}
}

func TestHonestAboutHalfDoneChanges(t *testing.T) {
	u := connect(t, true)
	u.answer = []any{"volumes"}
	if text, _ := u.call("prune_system", nil); !strings.Contains(text, "partly_or_not_removed") {
		t.Error(text)
	}
}

// Without the permission for global variables a placeholder still stops the start.
func TestPlaceholderStopsTheStartWhenACheckFails(t *testing.T) {
	for _, tool := range []string{"start_project", "update_project_images"} {
		u := connect(t, true)
		u.answer = "yes"
		delete(u.fake.answers, "variables") // 403, with a password in the reason
		u.fake.compose, u.fake.env = "services:\n  a:\n    image: x\n    privileged: true\n", "DB_PASSWORD=CHANGE_ME\n"
		if text, failed := u.call(tool, map[string]any{"project": "demo"}); !failed || !strings.Contains(text, "DB_PASSWORD still has to be set") || len(u.fake.changes) > 0 {
			t.Errorf("%s: %v %s", tool, u.fake.changes, text)
		}
		u.fake.env = ""
		if text, failed := u.call(tool, map[string]any{"project": "demo"}); failed || len(u.questions) != 1 {
			t.Errorf("%s: %s", tool, text)
		} else if !strings.Contains(u.questions[0], "could not be checked") || !strings.Contains(u.questions[0], "privileged") {
			t.Errorf("%s asks: %s", tool, u.questions[0])
		}
	}
}

func TestPlaceholderInLowerCase(t *testing.T) {
	u := connect(t, true)
	u.answer = "create"
	args := map[string]any{"name": "new", "compose": "services:\n  a:\n    image: x\n    environment: {P: '${DB_PASSWORD:?set it}'}\n", "env": map[string]any{"DB_PASSWORD": "change_me"}}
	if text, failed := u.call("create_project", args); failed || !strings.Contains(text, "to_be_set_by_the_user") || strings.Contains(u.labels[0], "Create and start") || !strings.Contains(u.fake.body, "CHANGE_ME") {
		t.Error(text, u.labels, u.fake.body)
	}
	u.fake.env = "DB_PASSWORD=change_me\n"
	if text, failed := u.call("start_project", map[string]any{"project": "demo"}); !failed || !strings.Contains(text, "still has to be set") {
		t.Error(text)
	}
}

func TestInspectHidesCopiesOfSecrets(t *testing.T) {
	u := connect(t, true)
	u.fake.answers["agents/0/containers/web-1"] = `{"name":"/web-1","secretEnvKeys":["ODD","WITHHELD"],"labels":{"note":"run ` + planted + `","app.kept":"yes"},
		"config":{"env":["ODD=` + planted + `","OPTS=run ` + planted + `","TZ=UTC"]}}`
	text, failed := u.call("inspect_container", map[string]any{"container": "web-1"})
	for _, want := range []string{`"OPTS":"run [hidden]"`, `"note":"run [hidden]"`, `"ODD":"[hidden]"`, `"WITHHELD":"[hidden]"`, `"TZ":"UTC"`, `"app.kept":"yes"`} {
		if failed || !strings.Contains(text, want) {
			t.Errorf("no %s in %s", want, text)
		}
	}
	u.fake.answers["agents/0/containers/web-1"] = strings.Replace(u.fake.answers["agents/0/containers/web-1"], `"ODD","WITHHELD"`, "", 1)
	u.fake.answers["agents/0/containers/web-1"] = strings.Replace(u.fake.answers["agents/0/containers/web-1"], `"ODD=`, `"DB_PASSWORD=`, 1)
	if text, failed = u.call("inspect_container", map[string]any{"container": "web-1"}); failed || !strings.Contains(text, `"note":"run [hidden]"`) {
		t.Error(text)
	}
}

// Compose puts global variables into a project too, so what Arcane prints may quote them.
func TestGlobalSecretsAreHidden(t *testing.T) {
	for _, variable := range []string{`"key":"REGISTRY_TOKEN"`, `"key":"ODD","isSecret":true`} {
		u := connect(t, true)
		u.answer = "yes"
		u.fake.answers["variables"] = `[{` + variable + `,"value":"` + planted + `","allEnvironments":true}]`
		quoted := "pulling repo/" + planted + ":x"
		for path, answer := range u.fake.answers {
			u.fake.answers[path] = strings.ReplaceAll(answer, leak, quoted)
		}
		u.fake.log = quoted
		for tool, args := range map[string]map[string]any{"start_project": {"project": "demo"}, "get_activity": {"activity_id": "a1"}} {
			if text, failed := u.call(tool, args); failed || !strings.Contains(text, "repo/[hidden]") {
				t.Errorf("%s: %s", tool, text)
			}
		}
	}
}

func TestCreateShowsTheWholeFile(t *testing.T) {
	u := connect(t, true)
	u.answer = "no"
	u.call("create_project", map[string]any{"name": "new", "compose": "services:\n  a:\n    image: x\n    command: rm -rf /data/${MODE}\n    volumes: [\"/srv/photos:/data\"]\n",
		"env": map[string]any{"MODE": "wipe", "DB_PASSWORD": "CHANGE_ME", "API_KEY": ""}})
	for _, want := range []string{"• a: x", "+     command: rm -rf /data/${MODE}", "/srv/photos:/data", ".env: MODE = wipe", ".env: DB_PASSWORD = CHANGE_ME", ".env: API_KEY = (empty)"} {
		if !strings.Contains(u.questions[0], want) {
			t.Errorf("no %q in\n%s", want, u.questions[0])
		}
	}
}

func TestAgentCannotSaveASecret(t *testing.T) {
	u := connect(t, true)
	u.answer = "save"
	u.fake.env = "DB_PASSWORD=" + planted + "\n"
	for _, value := range []string{"$hunter2", "${hunter2}", "true", "", "null"} {
		if text, failed := u.call("update_project", map[string]any{"project": "demo", "env": map[string]any{"DB_PASSWORD": value}}); !failed || len(u.questions) > 0 {
			t.Errorf("%q replaces a password: %s", value, text)
		}
	}
	for what, line := range map[string]string{"comment": "# password: hunter2-x", "default": "environment: {P: '${DB_PASSWORD:-hunter2-x}'}"} {
		if text, failed := u.call("update_project", map[string]any{"project": "demo", "compose": "services:\n  a:\n    image: x\n    " + line + "\n"}); !failed || strings.Contains(text, "hunter2-x") || len(u.questions) > 0 {
			t.Errorf("%s: %s", what, text)
		}
	}
}

func TestOverrideChangedWhileTheUserWasAsked(t *testing.T) {
	u := connect(t, true)
	u.answer, u.fake.extra = "save", "services:\n  a:\n    command: one\n"
	u.before = func() {
		u.fake.mu.Lock()
		u.fake.extra = "services:\n  a:\n    command: two\n"
		u.fake.mu.Unlock()
	}
	if text, failed := u.call("update_project", map[string]any{"project": "demo", "compose": "services:\n  a:\n    image: y\n"}); failed || len(u.questions) != 2 {
		t.Errorf("%d questions: %s", len(u.questions), text)
	}
}

func TestFilesChangedDuringTheDownload(t *testing.T) {
	for what, change := range map[string]func(*fakeArcane){
		"compose": func(f *fakeArcane) { f.compose += "    privileged: true\n" }, "override": func(f *fakeArcane) { f.extra = "services: {a: {privileged: true}}\n" }, ".env": func(f *fakeArcane) { f.env = "A=1\n" },
	} {
		u := connect(t, true)
		u.answer, u.fake.running = "yes", 1
		u.fake.pulled = func() { change(u.fake) }
		if text, failed := u.call("update_project_images", map[string]any{"project": "demo"}); !failed || !strings.Contains(text, "changed meanwhile") || len(u.fake.changes) != 1 {
			t.Errorf("%s: %v %s", what, u.fake.changes, text)
		}
	}
}

// All names are shown, and the answer only counts for the very things that were there.
func TestPruneShowsAndBindsEverything(t *testing.T) {
	for what, swap := range map[string][3]string{
		"container": {"agents/0/containers", `"id":"s7"`, `"id":"new"`}, "image without a name": {"agents/0/images", `"id":"bare"`, `"id":"other"`},
		"network": {"agents/0/networks", `"id":"n1"`, `"id":"n2"`}, "volume": {"agents/0/volumes", `"createdAt":"1"`, `"createdAt":"2"`}, "nothing": {"agents/0/images", "", ""},
	} {
		u := connect(t, true)
		list := []string{}
		for i := range 60 {
			list = append(list, fmt.Sprintf(`{"id":"s%d","names":["/stopped-container-%d"],"image":"x","imageId":"i1","state":"exited"}`, i, i))
		}
		u.fake.answers["agents/0/containers"] = "[" + strings.Join(list, ",") + "]"
		u.fake.answers["agents/0/images"] = `[{"id":"bare"}]`
		u.fake.answers["agents/0/networks"] = `[{"id":"n1","name":"old"}]`
		u.fake.answers["agents/0/volumes"] = `[{"name":"v1","createdAt":"1"}]`
		asked, ends := 0, 0
		u.before = func() {
			asked++
			if u.answer = "more"; !strings.Contains(u.labels[len(u.labels)-1], `"more"`) {
				u.answer = "containers"
				if ends++; ends == 1 {
					u.fake.mu.Lock()
					u.fake.answers[swap[0]] = strings.Replace(u.fake.answers[swap[0]], swap[1], swap[2], 1)
					u.fake.mu.Unlock()
				}
			}
		}
		u.call("prune_system", nil)
		want := 2 // asked again from the start
		if what == "nothing" {
			want = 1
		}
		if ends != want || len(u.fake.changes) != 1 {
			t.Errorf("%s: asked %d times to the end, changes %v", what, ends, u.fake.changes)
		}
		for i := range 60 {
			if !regexp.MustCompile(fmt.Sprintf(`stopped-container-%d\b`, i)).MatchString(strings.Join(u.questions, "\n")) {
				t.Errorf("stopped-container-%d is not shown", i)
			}
		}
	}
}

// What Arcane says when a file was broken on the host, as seen with 3.4.2. call looks for the secret in every answer.
func TestRefusalsHideSecrets(t *testing.T) {
	for reason, env := range map[string]string{
		"load compose project: invalid hostPort: " + planted:                                                      "DB_PASSWORD=" + planted,
		"failed to pull image x:" + planted + "-base: not found":                                                  "DB_PASSWORD=${BASE}-base",
		"parse env: line 2: unexpected character \"\\\"\" in variable name \"" + planted + "\\\" x\"":             "",
		"parse env: line 2: unterminated quoted value \"" + planted:                                               "",
		"parse env: Invalid template: \"" + planted + "${x\"":                                                     "",
		"invalid interpolation format for a.b.\nYou may need to escape any $ with another $.\n" + planted + "${x": "",
	} {
		for tool, answer := range map[string]string{"restart_project": "yes", "stop_project": "yes", "remove_project": "keep", "start_project": "yes", "update_project_images": "yes", "update_project": "save", "edit_project_file": "yes", "move_project_file": "yes", "delete_project_file": "yes"} {
			u := connect(t, true)
			u.answer, u.fake.refuse, u.fake.env = answer, reason, env+"\n"
			u.fake.answers["variables"] = `[{"key":"BASE","value":"` + planted + `","allEnvironments":true}]`
			args := map[string]any{"project": "demo"}
			if strings.HasSuffix(tool, "_file") {
				args = calls[tool]
			}
			if tool == "update_project" {
				args["env"] = map[string]any{"A": "b"}
			}
			if text, failed := u.call(tool, args); !failed || !strings.Contains(text, "[hidden]") {
				t.Errorf("%s: %s", tool, text)
			}
		}
	}
	u := connect(t, true)
	u.answer, u.fake.refuse, u.fake.failing = "yes", "invalid hostPort: "+planted, "agents/0/projects/p1/compose"
	if text, failed := u.call("stop_project", map[string]any{"project": "demo"}); !failed || !strings.Contains(text, "files cannot be read") {
		t.Error(text)
	}
	u = connect(t, true)
	u.answer, u.fake.refuse = "create", "invalid hostPort: "+planted
	u.fake.answers["variables"] = `[{"key":"REG_TOKEN","value":"` + planted + `","allEnvironments":true}]`
	if text, failed := u.call("create_project", simple); !failed || !strings.Contains(text, "[hidden]") {
		t.Error(text)
	}
}

func TestSecretsInImageNames(t *testing.T) {
	event := `[{"title":"Image error: x:` + planted + `","description":"x:` + planted + ` not found","severity":"error","type":"image.error","resourceType":"image","resourceName":"x:` + planted + `","timestamp":"2026-01-02T03:04:05Z"}]`
	u := connect(t, true)
	u.fake.env, u.fake.answers["events/agent/0"] = "DB_PASSWORD="+planted+"\n", event
	u.fake.updates = `{"updateInfoByRef":{"x:` + planted + `":{"error":"no manifest for x:` + planted + `"}}}`
	if text, _ := u.call("check_image_updates", map[string]any{"project": "demo"}); !strings.Contains(text, "x:[hidden]: no manifest") {
		t.Error(text)
	}
	if text, _ := u.call("list_events", nil); !strings.Contains(text, "Image error: x:[hidden]") {
		t.Error(text)
	}
	// Without the .env files nothing tells what is a secret.
	u.fake.failing = "agents/0/projects/p1/compose"
	if text, _ := u.call("list_events", nil); strings.Count(text, "(not shown") != 2 {
		t.Error(text)
	}
	if text, _ := u.call("list_events", map[string]any{"search": planted[:9]}); !strings.Contains(text, `"total":0`) {
		t.Error(text)
	}
	u.fake.failing = "agents/0/projects"
	if text, _ := u.call("list_events", nil); strings.Count(text, "(not shown") != 2 {
		t.Error(text)
	}
}

func TestUnfinishedActivitiesHideSecrets(t *testing.T) {
	for _, status := range []string{"running", "cancelled"} {
		activity := `{"id":"a1","type":"project_deploy","status":"` + status + `","resourceType":"project","resourceName":"demo","latestMessage":"Pulling x:` + planted + `","startedAt":"2026-01-02T03:04:05Z"}`
		u := connect(t, true)
		u.fake.env, u.fake.answers["agents/0/activities"] = "DB_PASSWORD="+planted+"\n", "["+activity+"]"
		u.fake.answers["agents/0/activities/a1"] = `{"activity":` + activity + `,"messages":[]}`
		for tool, args := range map[string]map[string]any{"list_activities": nil, "get_activity": {"activity_id": "a1"}} {
			if text, _ := u.call(tool, args); !strings.Contains(text, "Pulling x:[hidden]") {
				t.Errorf("%s: %s", tool, text)
			}
		}
	}
}

func TestSecondDocument(t *testing.T) {
	u := connect(t, true)
	u.answer, u.fake.compose = "no", "services:\n  a:\n    image: x\n    environment:\n      DB_PASSWORD: |\n        "+planted+"\n---\nx-a: 1\n"
	if u.call("update_project", map[string]any{"project": "demo", "compose": simple["compose"]}); !strings.Contains(strings.Join(u.questions, ""), "[hidden]") {
		t.Error(u.questions)
	}
	u.answer, u.fake.compose = "yes", "services: {a: {image: x, environment: {DB_PASSWORD: CHANGE_ME}}}\n---\nx-a: 1\n"
	if text, failed := u.call("start_project", map[string]any{"project": "demo"}); !failed || !strings.Contains(text, "not started") || len(u.fake.changes) > 0 {
		t.Error(text, u.fake.changes)
	}
}

// Arcane puts global variables into the .env file, and they win over a variable of the same name.
func TestGlobalVariablesInEnv(t *testing.T) {
	u := connect(t, true)
	u.answer = "yes"
	u.fake.answers["variables"] = `[{"key":"TAG","value":"1.36","allEnvironments":true},{"key":"GPW","value":"CHANGE_ME","allEnvironments":true}]`
	u.fake.compose, u.fake.env = "services: {a: {image: 'busybox:${VERSION}'}}\n", "TAG=1\nVERSION=${TAG}\n"
	if u.call("start_project", map[string]any{"project": "demo"}); !strings.Contains(u.questions[0], "busybox:1.36") {
		t.Error(u.questions)
	}
	for compose, want := range map[string]string{"services: {a: {image: x, environment: {P: '${GPW}'}}}": "the global variable GPW", "services: {a: {image: x, environment: {P: '${DB_PASSWORD}'}}}": "DB_PASSWORD"} {
		u.fake.compose, u.fake.env, u.fake.changes = compose, "DB_PASSWORD=${GPW}\n", nil
		if text, failed := u.call("start_project", map[string]any{"project": "demo"}); !failed || !strings.Contains(text, want) || len(u.fake.changes) > 0 {
			t.Error(text, u.fake.changes)
		}
	}
}

// The name of what an event or activity is about is searched, but never as it is.
func TestNamesHideSecrets(t *testing.T) {
	u := connect(t, true)
	name := `"resourceType":"image","resourceName":"https://me:` + planted + `@registry.test/x"`
	u.fake.answers["events/agent/0"] = `[{"title":"a","description":"b","severity":"success","type":"x",` + name + `,"timestamp":"2026-01-02T03:04:05Z"}]`
	u.fake.answers["agents/0/activities"] = `[{"id":"a1","type":"x","status":"success",` + name + `,"startedAt":"2026-01-02T03:04:05Z"}]`
	for _, tool := range []string{"list_events", "list_activities"} {
		u.call(tool, nil)
		for search, want := range map[string]string{planted[:9]: `"total":0`, "registry.test": `"total":1`} {
			if text, _ := u.call(tool, map[string]any{"search": search}); !strings.Contains(text, want) {
				t.Errorf("%s %s: %s", tool, search, text)
			}
		}
	}
}
