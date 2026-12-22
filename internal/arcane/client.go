// Package arcane is the small part of the Arcane v3 API this server uses, on Arcane's own types.
package arcane

import (
	"bufio"
	"bytes"
	"context"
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
)

// Client talks to one Arcane manager. Remote hosts are reached through it, by environment ID.
type Client struct {
	base, key string
	http      *http.Client
}

func New(base, key string) *Client {
	return &Client{strings.TrimRight(base, "/"), key, &http.Client{Timeout: 30 * time.Minute}}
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
	return nil, refusal(resp)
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
	return fmt.Errorf("Arcane refused (HTTP %d): %s", resp.StatusCode, reason)
}

func get[T any](ctx context.Context, c *Client, query url.Values, path ...string) (T, error) {
	var out T
	resp, err := c.do(ctx, http.MethodGet, path, query, "", nil)
	if err != nil {
		return out, err
	}
	defer resp.Body.Close()
	if err := json.UnmarshalRead(resp.Body, &out); err != nil {
		return out, fmt.Errorf("Arcane's answer could not be read: %w", err)
	}
	return out, nil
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

func (c *Client) Projects(ctx context.Context, env string, p Page) (types.Paginated[types.Project], error) {
	return get[types.Paginated[types.Project]](ctx, c, p.query(), "agents", env, "projects")
}

func (c *Client) Containers(ctx context.Context, env string, p Page) (types.Paginated[types.ContainerSummary], error) {
	return get[types.Paginated[types.ContainerSummary]](ctx, c, p.query(), "agents", env, "containers")
}

// Project finds one managed project by its exact name.
func (c *Client) Project(ctx context.Context, env, ref string) (types.Project, error) {
	page, err := c.Projects(ctx, env, Page{Limit: 100, Filter: map[string]string{"search": ref}})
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

// Files returns the project with its compose and .env content.
func (c *Client) Files(ctx context.Context, env, id string) (types.Project, error) {
	resp, err := get[types.ApiResponse[types.Project]](ctx, c, nil, "agents", env, "projects", id, "compose")
	return resp.Data, err
}

// File returns another file of the project's directory. Arcane refuses the compose and .env files here: see Files.
func (c *Client) File(ctx context.Context, env, id, path string) (string, error) {
	resp, err := get[types.ApiResponse[types.WorkspaceFileContent]](ctx, c, url.Values{"relativePath": {path}},
		"agents", env, "projects", id, "workspace", "file")
	return resp.Data.Content, err
}

// Globals returns the global variables that reach a host.
func (c *Client) Globals(ctx context.Context, env string) (map[string]string, error) {
	resp, err := get[types.ApiResponse[[]types.GlobalVariable]](ctx, c, nil, "variables")
	values := map[string]string{}
	for _, v := range resp.Data {
		if v.AllEnvironments || slices.Contains(v.EnvironmentIDs, env) {
			values[v.Key] = v.Value
			if v.IsSecret {
				values[v.Key] = "secret"
			}
		}
	}
	return values, err
}

// Host returns the display name of an environment.
func (c *Client) Host(ctx context.Context, env string) (string, error) {
	resp, err := get[types.ApiResponse[types.Environment]](ctx, c, nil, "agents", env)
	return resp.Data.Name, err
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
	resp, err := c.do(ctx, http.MethodPost, []string{"agents", env, "projects"}, nil, form.FormDataContentType(), &body)
	if err != nil {
		return created.Data, err
	}
	defer resp.Body.Close()
	return created.Data, json.UnmarshalRead(resp.Body, &created)
}

// Deployment is how a compose up ended.
type Deployment struct {
	ActivityID string
	Log        []string // the last lines
}

// Start runs compose up and waits for the end. Arcane streams one JSON object per line and answers 200 even when it fails.
func (c *Client) Start(ctx context.Context, env, id string) (Deployment, error) {
	var out Deployment
	resp, err := c.do(ctx, http.MethodPost, []string{"agents", env, "projects", id, "deploy"}, url.Values{"action": {"up"}},
		"application/json", strings.NewReader("{}"))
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
