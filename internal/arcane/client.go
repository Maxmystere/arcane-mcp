// Package arcane is the small part of the Arcane v3 API this server uses, on Arcane's own types.
package arcane

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	"getarcane.dev/types/v3"
	compose "github.com/compose-spec/compose-go/v2/types"
)

// Client talks to one Arcane manager. Remote hosts are reached through it, by environment ID.
type Client struct {
	base, key string
	http      *http.Client
}

func New(base, key string) *Client {
	return &Client{strings.TrimRight(base, "/"), key, &http.Client{
		Timeout: 30 * time.Minute,
		// Following a redirect would turn a change into a harmless GET, and hand the key to another server.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

// segment is what an ID in a path may look like: UUIDs, "0", Docker names. No "/", no "..", nothing to escape.
var segment = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*$`)

func (c *Client) do(ctx context.Context, method string, path []string, query url.Values, contentType string, body io.Reader) (*http.Response, error) {
	for _, s := range path {
		if !segment.MatchString(s) {
			return nil, fmt.Errorf("%.60q is not a valid ID; nothing was sent", s)
		}
	}
	target := c.base + "/api/" + strings.Join(path, "/")
	if len(query) > 0 {
		target += "?" + query.Encode()
	}
	req, err := http.NewRequestWithContext(ctx, method, target, body)
	if err != nil {
		return nil, err
	}
	req.Header.Set("X-Api-Key", c.key)
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("Arcane could not be reached: %w", err)
	}
	if resp.StatusCode < 300 {
		return resp, nil
	}
	defer resp.Body.Close()
	if to := resp.Header.Get("Location"); resp.StatusCode < 400 && to != "" {
		return nil, fmt.Errorf("nothing was done: %s redirects to %s. The user has to set ARCANE_BASE_URL to the address Arcane really has", c.base, to)
	}
	return nil, refusal(resp)
}

// StatusError is an answer of Arcane that is no success. Callers can tell by the HTTP status what went wrong.
type StatusError struct {
	Status int
	Reason string
}

func (e *StatusError) Error() string {
	return fmt.Sprintf("Arcane refused (HTTP %d): %s", e.Status, e.Reason)
}

// refusal is Arcane's own reason for saying no.
func refusal(resp *http.Response) error {
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	var problem struct {
		Detail, Error, Message, Title string
		Errors                        []struct{ Message, Location string }
	}
	reason := string(raw)
	if json.Unmarshal(raw, &problem, json.MatchCaseInsensitiveNames(true)) == nil {
		for _, text := range []string{problem.Title, problem.Message, problem.Error, problem.Detail} {
			if text != "" {
				reason = text
			}
		}
		for _, field := range problem.Errors {
			reason += "; " + field.Location + ": " + field.Message
		}
	}
	return &StatusError{resp.StatusCode, reason}
}

// lean leaves out the parsed compose file in Arcane's answers. Nothing here uses it, and compose-go cannot read all of
// what it writes, such as extra_hosts. The types of Arcane need a copy without their own decoder, which knows no options.
var lean = json.WithUnmarshalers(json.JoinUnmarshalers(
	json.UnmarshalFromFunc(func(in *jsontext.Decoder, out *types.Project) error {
		type plain types.Project
		return json.UnmarshalDecode(in, (*plain)(out))
	}),
	json.UnmarshalFromFunc(func(in *jsontext.Decoder, out *types.ProjectRuntimeService) error {
		type plain types.ProjectRuntimeService
		return json.UnmarshalDecode(in, (*plain)(out))
	}),
	json.UnmarshalFromFunc(func(in *jsontext.Decoder, _ *compose.ServiceConfig) error { return in.SkipValue() }),
	json.UnmarshalFromFunc(func(in *jsontext.Decoder, _ *compose.Volumes) error { return in.SkipValue() }),
	json.UnmarshalFromFunc(func(in *jsontext.Decoder, _ *compose.Networks) error { return in.SkipValue() }),
))

func read[T any](resp *http.Response, err error) (T, error) {
	var out T
	if err != nil {
		return out, err
	}
	defer resp.Body.Close()
	if err := json.UnmarshalRead(resp.Body, &out, lean); err != nil {
		return out, fmt.Errorf("Arcane's answer could not be read: %w", err)
	}
	return out, nil
}

// Get reads a resource Arcane returns as it is.
func Get[T any](ctx context.Context, c *Client, query url.Values, path ...string) (T, error) {
	return read[T](c.do(ctx, http.MethodGet, path, query, "", nil))
}

// Data reads a resource inside Arcane's usual {"data": ...} envelope.
func Data[T any](ctx context.Context, c *Client, query url.Values, path ...string) (T, error) {
	out, err := Get[types.ApiResponse[T]](ctx, c, query, path...)
	return out.Data, err
}

// Send makes a change and returns the data of Arcane's answer.
func Send[T any](ctx context.Context, c *Client, method string, query url.Values, body any, path ...string) (T, error) {
	raw, err := json.Marshal(body)
	if err != nil {
		var none T
		return none, err
	}
	out, err := read[types.ApiResponse[T]](c.do(ctx, method, path, query, "application/json", bytes.NewReader(raw)))
	return out.Data, err
}

// List reads one page.
func List[T any](ctx context.Context, c *Client, p Page, path ...string) (types.Paginated[T], error) {
	return Get[types.Paginated[T]](ctx, c, p.query(), path...)
}

// All reads every page, up to 2000 items.
func All[T any](ctx context.Context, c *Client, filter map[string]string, path ...string) ([]T, error) {
	var items []T
	for start := 0; start < 2000; start += 100 {
		page, err := List[T](ctx, c, Page{Start: start, Limit: 100, Filter: filter}, path...)
		if err != nil {
			return nil, err
		}
		items = append(items, page.Data...)
		if !page.Pagination.HasNextPage {
			break
		}
	}
	return items, nil
}

// Page is one page of a filtered list.
type Page struct {
	Start, Limit int
	Filter       map[string]string // empty values are left out
}

func (p Page) query() url.Values {
	q := url.Values{"start": {strconv.Itoa(p.Start)}, "limit": {strconv.Itoa(p.Limit)}}
	for name, value := range p.Filter {
		if value != "" {
			q.Set(name, value)
		}
	}
	return q
}

// Project finds one managed project by its exact name.
func (c *Client) Project(ctx context.Context, env, ref string) (types.Project, error) {
	page, err := List[types.Project](ctx, c, Page{Limit: 100, Filter: map[string]string{"search": ref}}, "agents", env, "projects")
	if err != nil {
		return types.Project{}, err
	}
	var close []string
	for _, p := range page.Data {
		if p.Name == ref && !p.IsDiscovered {
			return p, nil
		}
		close = append(close, p.Name)
	}
	if len(close) > 0 {
		return types.Project{}, fmt.Errorf("Arcane manages no project named %.80q; similar: %.400s", ref, strings.Join(close, ", "))
	}
	return types.Project{}, fmt.Errorf("Arcane manages no project named %.80q on this host; list_projects shows the names", ref)
}

// Globals returns the global variables that reach a host.
func (c *Client) Globals(ctx context.Context, env string) ([]types.GlobalVariable, error) {
	variables, err := Data[[]types.GlobalVariable](ctx, c, nil, "variables")
	return slices.DeleteFunc(variables, func(v types.GlobalVariable) bool {
		return !v.AllEnvironments && !slices.Contains(v.EnvironmentIDs, env)
	}), err
}

// Create saves a new project without starting it. Arcane only takes multipart here.
func (c *Client) Create(ctx context.Context, env string, project types.CreateProject) (types.CreateProjectResponse, error) {
	var created types.ApiResponse[types.CreateProjectResponse]
	spec, err := json.Marshal(project)
	if err != nil {
		return created.Data, err
	}
	var body bytes.Buffer
	form := multipart.NewWriter(&body)
	_ = form.WriteField("project", string(spec))
	_ = form.WriteField("manifest", `{"fileChanges": []}`)
	_ = form.Close()
	created, err = read[types.ApiResponse[types.CreateProjectResponse]](
		c.do(ctx, http.MethodPost, []string{"agents", env, "projects"}, nil, form.FormDataContentType(), &body))
	return created.Data, err
}

// ChangeFiles changes files in a project's folder, all or none. The changes refer to the uploads by their index.
func (c *Client) ChangeFiles(ctx context.Context, env, id string, uploads []string, changes ...types.WorkspaceFileChange) (types.MessageResponse, error) {
	var done types.ApiResponse[types.MessageResponse]
	manifest, err := json.Marshal(types.ProjectWorkspaceUpdateManifest{FileChanges: changes})
	if err != nil {
		return done.Data, err
	}
	var body bytes.Buffer
	form := multipart.NewWriter(&body)
	_ = form.WriteField("manifest", string(manifest))
	for _, content := range uploads {
		file, _ := form.CreateFormFile("files", "file")
		_, _ = io.WriteString(file, content)
	}
	_ = form.Close()
	done, err = read[types.ApiResponse[types.MessageResponse]](
		c.do(ctx, http.MethodPatch, []string{"agents", env, "projects", id, "workspace"}, nil, form.FormDataContentType(), &body))
	return done.Data, err
}

// Deployment is how a deploy action ended.
type Deployment struct {
	ActivityID string
	Log        []string // the last lines
}

// Deploy runs an action (up, pull) and waits for the end. Arcane streams one JSON object per line and answers 200 even when it fails.
func (c *Client) Deploy(ctx context.Context, env, id, action string, options types.ProjectDeployOptions) (Deployment, error) {
	var out Deployment
	body, err := json.Marshal(options)
	if err != nil {
		return out, err
	}
	resp, err := c.do(ctx, http.MethodPost, []string{"agents", env, "projects", id, "deploy"}, url.Values{"action": {action}},
		"application/json", bytes.NewReader(body))
	if err != nil {
		return out, err
	}
	defer resp.Body.Close()
	lines := bufio.NewScanner(resp.Body)
	lines.Buffer(nil, 1<<20)
	for lines.Scan() {
		var line struct {
			Log        string `json:"log"`
			Error      string `json:"error"`
			ActivityID string `json:"activityId"`
			Done       bool   `json:"done"`
		}
		if json.Unmarshal(lines.Bytes(), &line) != nil {
			continue
		}
		if line.ActivityID != "" {
			out.ActivityID = line.ActivityID
		}
		if text := strings.TrimSpace(line.Log); text != "" {
			out.Log = append(out.Log, text)
			out.Log = out.Log[max(0, len(out.Log)-5):]
		}
		if line.Error != "" {
			return out, errors.New(line.Error)
		}
		if line.Done {
			return out, nil
		}
	}
	return out, errors.New("Arcane's answer ended early: the project may or may not be running, check list_containers")
}

// Logs returns the newest lines of a container's log that keep accepts, as it returns them, and how many there were.
// Arcane only offers the whole log as a download, oldest line first.
func (c *Client) Logs(ctx context.Context, env, container string, tail int, keep func(string) (string, bool)) (lines []string, matched int, err error) {
	resp, err := c.do(ctx, http.MethodGet, []string{"agents", env, "containers", container, "logs", "download"}, nil, "", nil)
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	const longestLine, largestLog = 8 << 10, 200 << 20
	reader, size := bufio.NewReader(resp.Body), 0
	var line []byte
	for {
		part, more, err := reader.ReadLine()
		if err == io.EOF {
			return lines[max(0, len(lines)-tail):], matched, nil
		}
		if err != nil {
			return nil, 0, fmt.Errorf("the log could not be read to its end: %w", err)
		}
		if size += len(part); size > largestLog {
			return nil, 0, errors.New("the log is larger than 200 MB, too large to read from here; limit it with the logging options in the compose file")
		}
		if len(line) < longestLine {
			line = append(line, part...)
		}
		if more {
			continue
		}
		if text, ok := keep(string(line)); ok {
			matched++
			if lines = append(lines, text); len(lines) > 2*tail {
				lines = append(lines[:0], lines[len(lines)-tail:]...)
			}
		}
		line = line[:0]
	}
}
