package server

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"

	"getarcane.dev/types/v3"
	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/Maxmystere/arcane-mcp/internal/compose"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

const (
	projectLabel = "com.docker.compose.project"
	serviceLabel = "com.docker.compose.service"
	maxText      = 20000
)

type host struct {
	EnvID string `json:"env_id,omitempty" jsonschema:"Docker host: the ID of an Arcane environment. Default 0, the local one."`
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

// ── list_projects ──

type listProjectsIn struct {
	host
	page
	Search  string `json:"search,omitempty" jsonschema:"Part of the name."`
	Status  string `json:"status,omitempty" jsonschema:"running, stopped or partially running."`
	Updates bool   `json:"has_update,omitempty" jsonschema:"Only projects with a newer image."`
}

type projectItem struct {
	Name      string `json:"name"`
	Status    string `json:"status"`
	Running   string `json:"running"`
	HasUpdate bool   `json:"has_update,omitempty"`
	Unmanaged bool   `json:"unmanaged,omitempty"`
}

func (t *tools) listProjects(ctx context.Context, _ *mcp.CallToolRequest, in listProjectsIn) (any, error) {
	filter := map[string]string{"search": in.Search, "status": in.Status}
	if in.Updates {
		filter["updates"] = "has_update"
	}
	found, err := t.arcane.Projects(ctx, in.id(), in.with(filter))
	if err != nil {
		return nil, err
	}
	out := list[projectItem]{Total: found.Pagination.TotalItems, Items: []projectItem{}, More: found.Pagination.HasNextPage}
	for _, p := range found.Data {
		out.Items = append(out.Items, projectItem{
			Name: p.Name, Status: p.Status, Running: fmt.Sprintf("%d/%d", p.RunningCount, p.ServiceCount),
			HasUpdate: p.UpdateInfo != nil && p.UpdateInfo.HasUpdate, Unmanaged: p.IsDiscovered,
		})
	}
	return out, nil
}

// ── list_containers ──

type listContainersIn struct {
	host
	page
	Project string `json:"project,omitempty" jsonschema:"Only containers of this Compose project."`
	Search  string `json:"search,omitempty" jsonschema:"Part of the name or image."`
}

type containerItem struct {
	Name    string   `json:"name"`
	Image   string   `json:"image"`
	State   string   `json:"state"`
	Status  string   `json:"status"`
	Project string   `json:"project,omitempty"`
	Service string   `json:"service,omitempty"`
	Ports   []string `json:"ports,omitempty"`
}

func (t *tools) listContainers(ctx context.Context, _ *mcp.CallToolRequest, in listContainersIn) (any, error) {
	filter := map[string]string{"search": in.Search}
	if in.Project != "" {
		filter["label"] = projectLabel + "=" + in.Project
	}
	found, err := t.arcane.Containers(ctx, in.id(), in.with(filter))
	if err != nil {
		return nil, err
	}
	out := list[containerItem]{Total: found.Pagination.TotalItems, Items: []containerItem{}, More: found.Pagination.HasNextPage}
	for _, c := range found.Data {
		item := containerItem{Name: containerName(c), Image: c.Image, State: c.State, Status: c.Status, Project: c.Labels[projectLabel], Service: c.Labels[serviceLabel]}
		for _, p := range c.Ports {
			if p.PublicPort != 0 {
				item.Ports = append(item.Ports, fmt.Sprintf("%d->%d/%s", p.PublicPort, p.PrivatePort, p.Type))
			}
		}
		slices.Sort(item.Ports)
		item.Ports = slices.Compact(item.Ports) // IPv4 and IPv6
		out.Items = append(out.Items, item)
	}
	return out, nil
}

func containerName(c types.ContainerSummary) string {
	if len(c.Names) == 0 {
		return c.ID[:min(12, len(c.ID))]
	}
	return strings.TrimPrefix(c.Names[0], "/")
}

// ── get_project_file ──

type getProjectFileIn struct {
	host
	Project string `json:"project" jsonschema:"Name of the project."`
	Path    string `json:"path,omitempty" jsonschema:"Another file of the project's folder, such as config/app.yml. Leave out for the compose file and .env."`
}

type composeFiles struct {
	Project string            `json:"project"`
	Compose string            `json:"compose"`
	Env     map[string]string `json:"env,omitempty"`
	Notes   []string          `json:"notes,omitempty"`
}

func (t *tools) getProjectFile(ctx context.Context, _ *mcp.CallToolRequest, in getProjectFileIn) (any, error) {
	project, err := t.arcane.Project(ctx, in.id(), in.Project)
	if err != nil {
		return nil, err
	}
	if in.Path != "" {
		text, err := t.arcane.File(ctx, in.id(), project.ID, in.Path)
		if err != nil {
			return nil, err
		}
		return map[string]string{"path": in.Path, "content": cut(compose.HideInFile(in.Path, text))}, nil
	}
	files, err := t.arcane.Files(ctx, in.id(), project.ID)
	if err != nil {
		return nil, err
	}
	safe, hidden, err := compose.HideInYAML(files.ComposeContent)
	if err != nil {
		return nil, errors.New("the compose file is not valid YAML, so its secrets cannot be hidden; the user can open it in Arcane")
	}
	out := composeFiles{Project: project.Name, Compose: cut(safe)}
	if len(hidden) > 0 {
		out.Notes = append(out.Notes, "Written directly in the compose file and hidden here: "+strings.Join(hidden, ", ")+". Do not save this text; the user should move them to .env.")
	}
	env, ok := compose.Env(files.EnvContent)
	if !ok {
		out.Notes = append(out.Notes, "The .env file cannot be parsed, so it is not shown.")
	}
	out.Env = compose.HideInEnv(env)
	return out, nil
}

func cut(text string) string {
	if runes := []rune(text); len(runes) > maxText {
		return string(runes[:maxText]) + fmt.Sprintf("\n[%d more characters]", len(runes)-maxText)
	}
	return text
}

// ── create_project, start_project ──

type createProjectIn struct {
	host
	Name    string            `json:"name" jsonschema:"Name of the new project: lowercase letters, digits, - and _."`
	Compose string            `json:"compose" jsonschema:"The complete compose file (YAML), with ${NAME:?what to set} in place of every secret."`
	Env     map[string]string `json:"env,omitempty" jsonschema:"Variables for the project's .env file. For every secret send exactly CHANGE_ME."`
}

func (t *tools) createProject(ctx context.Context, req *mcp.CallToolRequest, in createProjectIn) (any, error) {
	if compose.NormalName(in.Name) != in.Name || in.Name == "" {
		return nil, fmt.Errorf("%.80q is not a valid project name: use lowercase letters, digits, - and _", in.Name)
	}
	if _, hidden, err := compose.HideInYAML(in.Compose); err != nil {
		return nil, fmt.Errorf("the compose file is not valid YAML: %w", err)
	} else if len(hidden) > 0 && hidden[0] != compose.InComment {
		return nil, fmt.Errorf("the compose file contains a secret (%s). Write ${NAME:?what to set} there and send NAME: %s in env. The user sets the real value in Arcane; no tool can", strings.Join(hidden, ", "), compose.Placeholder)
	}
	if strings.Contains(in.Compose, compose.Hidden) {
		return nil, fmt.Errorf("the compose file contains %s: it was copied from an answer that hides a secret. Write ${NAME:?what to set} there and send NAME: %s in env", compose.Hidden, compose.Placeholder)
	}
	env, err := compose.WriteEnv(in.Env)
	if err != nil {
		return nil, err
	}
	saved, _ := compose.Env(env)
	report, err := t.check(ctx, in.id(), in.Name, in.Compose, saved)
	if err != nil {
		return nil, err
	}

	c := change{action: "Create project", target: in.Name + " on " + t.hostName(ctx, in.id()), warnings: report.Warnings, details: report.Services, bind: in.Compose + "\x00" + env}
	if len(report.Waiting) == 0 {
		c.choices = append(c.choices, choice{"start", "Create and start"})
	} else {
		c.warnings = append(c.warnings, "It is not started yet: first set "+strings.Join(report.Waiting, ", ")+" in Arcane.")
	}
	c.choices = append(c.choices, choice{"create", "Create only"})
	decision, result, err := t.approve.ask(req, c)
	if err != nil {
		return nil, err
	}
	if result != nil {
		return result, nil
	}

	created, err := t.arcane.Create(ctx, in.id(), types.CreateProject{Name: in.Name, ComposeContent: in.Compose, EnvContent: &env})
	if err != nil {
		return nil, err
	}
	out := outcome{Project: created.Name, Done: "created, not started", Warnings: report.Warnings, Waiting: report.Waiting}
	if len(report.Waiting) > 0 {
		out.Next = "Ask the user to set these variables in Arcane, then call start_project."
	}
	if decision == "start" {
		if err := t.start(ctx, in.id(), created.ID, saved, &out); err != nil {
			return nil, fmt.Errorf("project %s was created but did not start: %w", created.Name, err)
		}
	}
	return out, nil
}

type startProjectIn struct {
	host
	Project string `json:"project" jsonschema:"Name of the project."`
}

func (t *tools) startProject(ctx context.Context, req *mcp.CallToolRequest, in startProjectIn) (any, error) {
	project, err := t.arcane.Project(ctx, in.id(), in.Project)
	if err != nil {
		return nil, err
	}
	files, err := t.arcane.Files(ctx, in.id(), project.ID)
	if err != nil {
		return nil, err
	}
	env, ok := compose.Env(files.EnvContent)
	report, err := t.check(ctx, in.id(), project.Name, files.ComposeContent, env)
	if len(report.Waiting) > 0 {
		return nil, fmt.Errorf("not started: %s still has to be set. Ask the user to replace %s in the project's .env file in Arcane", strings.Join(report.Waiting, ", "), compose.Placeholder)
	}
	if err != nil { // the file exists already, so Arcane has the last word on it
		report.Warnings = append(report.Warnings, "It could not be checked: "+err.Error())
	}
	if !ok {
		report.Warnings = append(report.Warnings, "Its .env file could not be read.")
	}
	_, result, err := t.approve.ask(req, change{
		action: "Start project", target: project.Name + " on " + t.hostName(ctx, in.id()), warnings: report.Warnings, details: report.Services,
		bind: files.ComposeContent + "\x00" + files.EnvContent, choices: []choice{{"yes", "Yes, start it"}},
	})
	if err != nil {
		return nil, err
	}
	if result != nil {
		return result, nil
	}
	out := outcome{Project: project.Name, Warnings: report.Warnings}
	if err := t.start(ctx, in.id(), project.ID, env, &out); err != nil {
		return nil, err
	}
	return out, nil
}

type outcome struct {
	Project    string   `json:"project"`
	Done       string   `json:"done"`
	ActivityID string   `json:"activity_id,omitempty"`
	Log        []string `json:"last_log_lines,omitempty"`
	Warnings   []string `json:"warnings,omitempty"`
	Waiting    []string `json:"to_be_set_by_the_user,omitempty"`
	Next       string   `json:"next,omitempty"`
}

func (t *tools) start(ctx context.Context, env, id string, variables map[string]string, out *outcome) error {
	run, err := t.arcane.Start(ctx, env, id)
	for i, line := range run.Log {
		run.Log[i] = oneLine(compose.HideValues(line, variables), 300)
	}
	if err != nil {
		reason := compose.HideValues(err.Error(), variables)
		if len(run.Log) > 0 {
			reason += ". Last log lines: " + strings.Join(run.Log, " | ")
		}
		return errors.New(reason)
	}
	out.Done, out.ActivityID, out.Log = "started", run.ActivityID, run.Log
	return nil
}

// check looks at the file next to what the host already runs.
func (t *tools) check(ctx context.Context, env, name, text string, variables map[string]string) (compose.Report, error) {
	globals, err := t.arcane.Globals(ctx, env)
	if err != nil {
		return compose.Report{}, err
	}
	var taken []compose.Router
	for start, more := 0, true; more; start += 100 {
		found, err := t.arcane.Containers(ctx, env, arcane.Page{Start: start, Limit: 100})
		if err != nil {
			return compose.Report{}, err
		}
		for _, c := range found.Data {
			if owner := c.Labels[projectLabel]; owner != name {
				taken = append(taken, compose.Routers(c.Labels, containerName(c))...)
			}
		}
		more = found.Pagination.HasNextPage
	}
	return compose.Check(ctx, name, text, variables, globals, taken)
}

func (t *tools) hostName(ctx context.Context, env string) string {
	if name, err := t.arcane.Host(ctx, env); err == nil && name != "" {
		return "host " + name
	}
	return "host " + env
}
