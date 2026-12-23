package server

import (
	"context"
	"fmt"
	"strings"
	"time"

	"getarcane.dev/types/v3"
	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/Maxmystere/arcane-mcp/internal/compose"
)

const (
	projectLabel = "com.docker.compose.project"
	serviceLabel = "com.docker.compose.service"
	maxText      = 20000 // characters of a file or a log
)

type host struct {
	EnvID string `json:"env_id,omitempty" jsonschema:"Docker host: an ID from list_environments. Default 0, the local one."`
}

func (h host) id() string {
	if h.EnvID == "" {
		return "0"
	}
	return h.EnvID
}

type page struct {
	Limit int `json:"limit,omitempty" jsonschema:"Most items to return: 50 by default, 200 at most."`
	Start int `json:"start,omitempty" jsonschema:"Items to skip, for the next page."`
}

func (p page) with(filter map[string]string) arcane.Page {
	if p.Limit <= 0 {
		p.Limit = 50
	}
	return arcane.Page{Start: max(0, p.Start), Limit: min(p.Limit, 200), Filter: filter}
}

type list[T any] struct {
	Total int64 `json:"total"`
	Items []T   `json:"items"`
	More  bool  `json:"has_more"`
}

// listed turns a page of Arcane's records into the short form an agent needs.
func listed[In, Out any](found types.Paginated[In], err error, short func(In) Out) (any, error) {
	if err != nil {
		return nil, err
	}
	out := list[Out]{Total: found.Pagination.TotalItems, Items: []Out{}, More: found.Pagination.HasNextPage}
	for _, item := range found.Data {
		out.Items = append(out.Items, short(item))
	}
	return out, nil
}

// searched is listed for texts that may quote a secret. Arcane searches them as they are, so its number of matches would
// let an agent guess a hidden value piece by piece. Here only a match in the text that short returns counts, which must
// have its secrets hidden.
func searched[In, Out any](ctx context.Context, t *tools, p page, search string, filter map[string]string, short func(In) (item Out, text string), path ...string) (any, error) {
	search = oneLine(search, 0)
	asked := p.with(filter)
	if search == "" {
		found, err := arcane.List[In](ctx, t.arcane, asked, path...)
		return listed(found, err, func(record In) Out { item, _ := short(record); return item })
	}
	filter["search"] = search // as it was typed: with PostgreSQL the case counts
	records, err := arcane.All[In](ctx, t.arcane, filter, path...)
	if err != nil {
		return nil, err
	}
	out, search := list[Out]{Items: []Out{}}, strings.ToLower(search)
	for _, record := range records {
		item, text := short(record)
		if !strings.Contains(strings.ToLower(text), search) {
			continue
		}
		if out.Total++; out.Total > int64(asked.Start) && len(out.Items) < asked.Limit {
			out.Items = append(out.Items, item)
		}
	}
	out.More = out.Total > int64(asked.Start+len(out.Items))
	return out, nil
}

// on names a project and its host in a question.
func (t *tools) on(ctx context.Context, project, env string) string {
	return project + " on " + t.hostName(ctx, env)
}

func (t *tools) hostName(ctx context.Context, env string) string {
	if found, err := arcane.Data[types.Environment](ctx, t.arcane, nil, "agents", env); err == nil && found.Name != "" {
		return "host " + found.Name
	}
	return "host " + env
}

// said is a text written by Arcane or a container, safe and short enough for an agent.
func said(text string, limit int) string { return oneLine(compose.HideInText(text), limit) }

// source tells whose values a text of Arcane may quote. The zero source is a text that quotes none.
type source struct {
	project string // or anyProject, when the text does not say which one
	failed  bool   // it is about a failure: left out if the secrets are unknown, as any value may stand in it
}

const anyProject = "*"

// sourceOf is the source of a text about a resource.
func sourceOf(failed bool, resourceType, resourceName *string) source {
	if value(resourceType) == "project" && value(resourceName) != "" {
		return source{*resourceName, failed}
	}
	return source{anyProject, failed}
}

// ofName is the source of the resource's name: that of a project quotes nothing, and says which one failed.
func (s source) ofName() source {
	if s.project != anyProject {
		return source{}
	}
	return s
}

// about returns said for texts that may quote any value of a project's .env file. If that cannot be read, as after the
// project was removed, nothing tells what is a secret, and the text about a failure is left out.
func (t *tools) about(ctx context.Context, env string) func(from source, text string, limit int) string {
	type secrets struct {
		hide  func(string) string
		known bool
	}
	seen := map[string]secrets{}
	return func(from source, text string, limit int) string {
		if from.project == "" || text == "" {
			return said(text, limit)
		}
		s, ok := seen[from.project]
		if !ok {
			s.hide, s.known = t.secretsOf(ctx, env, from.project)
			seen[from.project] = s
		}
		if from.failed && !s.known {
			return "(not shown: a project or its .env file cannot be read, so its secrets are unknown)"
		}
		return said(s.hide(text), limit)
	}
}

// secretsOf returns what hides the secrets of a project, or of all, and whether every .env file could be read.
func (t *tools) secretsOf(ctx context.Context, env, project string) (hide func(string) string, known bool) {
	var projects []types.Project
	var err error
	if project == anyProject {
		projects, err = arcane.All[types.Project](ctx, t.arcane, nil, "agents", env, "projects")
	} else {
		projects = make([]types.Project, 1)
		projects[0], err = t.arcane.Project(ctx, env, project)
	}
	if err != nil {
		return t.hiding(ctx, env), false
	}
	known = true
	var dotenvs []string
	for _, p := range projects {
		files, err := t.files(ctx, env, p.ID)
		known = known && err == nil
		dotenvs = append(dotenvs, files.EnvContent)
	}
	return t.hiding(ctx, env, dotenvs...), known
}

// hiding returns what hides the secrets of .env files and of the host's global variables, as far as they can be read.
func (t *tools) hiding(ctx context.Context, env string, dotenvs ...string) func(string) string {
	globals, _ := t.arcane.Globals(ctx, env)
	known, marked := map[string]string{}, []string{}
	for _, v := range globals {
		if known[v.Key] = v.Value; v.IsSecret {
			marked = append(marked, v.Key)
		}
	}
	variables := map[string]string{}
	for i, text := range dotenvs {
		content, _ := compose.Env(text, known)
		for name, value := range content {
			variables[fmt.Sprintf("%d.%s", i, name)] = value // a dot separates a name from what stands before it, as in a label
		}
	}
	return func(text string) string {
		return compose.HideValues(compose.HideValues(text, variables), known, marked...)
	}
}

func value[T any](p *T) (v T) {
	if p != nil {
		v = *p
	}
	return v
}

func yes(on bool) string {
	if on {
		return "true"
	}
	return "" // left out
}

func when(at time.Time) string {
	if at.IsZero() {
		return ""
	}
	return at.UTC().Format(time.RFC3339)
}

func size(bytes int64) string {
	switch amount := float64(bytes); {
	case bytes >= 1e9:
		return fmt.Sprintf("%.1f GB", amount/1e9)
	case bytes >= 1e6:
		return fmt.Sprintf("%.0f MB", amount/1e6)
	default:
		return fmt.Sprintf("%.0f kB", amount/1e3)
	}
}

func cut(text string) string {
	if runes := []rune(text); len(runes) > maxText {
		return string(runes[:maxText]) + fmt.Sprintf("\n[%d more characters]", len(runes)-maxText)
	}
	return text
}
