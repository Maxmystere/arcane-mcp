package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strings"

	"getarcane.dev/types/v3"
	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/Maxmystere/arcane-mcp/internal/compose"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type project struct {
	Project string `json:"project" jsonschema:"Name of the project."`
}

// ── reading ──

type listProjectsIn struct {
	host
	page
	Search  string `json:"search,omitempty" jsonschema:"Part of the name."`
	Status  string `json:"status,omitempty" jsonschema:"running, stopped or partially running."`
	Updates bool   `json:"has_update,omitempty" jsonschema:"Only projects with a newer image, as of the last check_image_updates."`
}

type projectItem struct {
	Name      string `json:"name"`
	Status    string `json:"status"`
	Running   string `json:"running"`
	HasUpdate bool   `json:"has_update,omitempty"`
	Unmanaged bool   `json:"unmanaged,omitempty"`
}

func shortProject(p types.Project) projectItem {
	return projectItem{
		Name: p.Name, Status: p.Status, Running: fmt.Sprintf("%d/%d", p.RunningCount, p.ServiceCount),
		HasUpdate: p.UpdateInfo != nil && p.UpdateInfo.HasUpdate, Unmanaged: p.IsDiscovered,
	}
}

func (t *tools) listProjects(ctx context.Context, _ *mcp.CallToolRequest, in listProjectsIn) (any, error) {
	filter := map[string]string{"search": in.Search, "status": in.Status}
	if in.Updates {
		filter["updates"] = "has_update"
	}
	found, err := arcane.List[types.Project](ctx, t.arcane, in.with(filter), "agents", in.id(), "projects")
	return listed(found, err, shortProject)
}

type projectIn struct {
	host
	project
}

type projectDetails struct {
	projectItem
	Path     string        `json:"path"`
	Problem  string        `json:"problem,omitempty"`
	GitOps   string        `json:"managed_by_git,omitempty"`
	URLs     []string      `json:"urls,omitempty"`
	Services []serviceItem `json:"services"`
	Updates  []imageUpdate `json:"image_updates,omitempty"`
	Checked  string        `json:"updates_checked_at,omitempty"`
}

type serviceItem struct {
	Name      string   `json:"name"`
	Image     string   `json:"image"`
	Status    string   `json:"status"`
	Health    string   `json:"health,omitempty"`
	Container string   `json:"container,omitempty"`
	Ports     []string `json:"ports,omitempty"`
}

func (t *tools) getProject(ctx context.Context, _ *mcp.CallToolRequest, in projectIn) (any, error) {
	found, err := t.arcane.Project(ctx, in.id(), in.Project)
	if err != nil {
		return nil, err
	}
	live, err := arcane.Data[types.Project](ctx, t.arcane, nil, "agents", in.id(), "projects", found.ID, "runtime")
	if err != nil {
		return nil, err
	}
	out := projectDetails{projectItem: shortProject(found), Path: found.Path, GitOps: value(found.GitOpsManagedBy), Services: []serviceItem{}}
	out.Status, out.Running = live.Status, fmt.Sprintf("%d/%d", live.RunningCount, live.ServiceCount)
	if found.ConfigurationError != nil {
		out.Problem = found.ConfigurationError.Code + " at " + found.ConfigurationError.Path
	}
	for _, link := range found.URLs {
		out.URLs = append(out.URLs, said(link.URL, 200))
	}
	for _, s := range live.RuntimeServices {
		out.Services = append(out.Services, serviceItem{s.Name, s.Image, s.Status, value(s.Health), s.ContainerName, s.Ports})
	}
	if info := found.UpdateInfo; info != nil {
		out.Checked = when(value(info.LastCheckedAt))
		for ref, update := range info.UpdateInfoByRef {
			if update.HasUpdate {
				out.Updates = append(out.Updates, newImageUpdate(ref, update))
			}
		}
	}
	return out, nil
}

type getProjectFileIn struct {
	host
	project
	Path string `json:"path,omitempty" jsonschema:"Another file of the project's folder, such as config/app.yml. Leave out for the compose file and .env."`
}

type composeFiles struct {
	Project  string            `json:"project"`
	Compose  string            `json:"compose"`
	Override string            `json:"override,omitempty"`
	Env      map[string]string `json:"env,omitempty"`
	Notes    []string          `json:"notes,omitempty"`
}

func (t *tools) getProjectFile(ctx context.Context, _ *mcp.CallToolRequest, in getProjectFileIn) (any, error) {
	found, err := t.arcane.Project(ctx, in.id(), in.Project)
	if err != nil {
		return nil, err
	}
	if in.Path != "" {
		file, err := t.file(ctx, in.id(), found.ID, in.Path)
		if status(err, http.StatusForbidden) {
			return nil, fmt.Errorf("%w. To read the compose file and .env, on any host, call get_project_file without path", err)
		}
		if err != nil {
			return nil, err
		}
		if err := notShown(file); err != nil {
			return nil, err
		}
		return map[string]string{"path": in.Path, "content": cut(compose.HideInFile(in.Path, file.Content))}, nil
	}
	files, err := t.files(ctx, in.id(), found.ID)
	if err != nil {
		return nil, err
	}
	out := composeFiles{Project: found.Name}
	for _, file := range []struct {
		text string
		safe *string
	}{{files.ComposeContent, &out.Compose}, {files.OverrideContent, &out.Override}} {
		safe, hidden, err := compose.HideInYAML(file.text)
		if err != nil {
			return nil, errors.New("the compose file is not valid YAML, or holds several documents, so its secrets cannot be hidden; the user can open it in Arcane")
		}
		if *file.safe = cut(safe); len(hidden) > 0 {
			out.Notes = append(out.Notes, "Written directly in the compose file and hidden here: "+strings.Join(hidden, ", ")+". Do not save this text. The user should override a default by setting its variable in .env, if it is not set yet, and move any other secret there.")
		}
	}
	if len(files.IncludeFiles) > 0 {
		out.Notes = append(out.Notes, "The compose file includes other files; read them with path.")
	}
	env, ok := compose.Env(files.EnvContent, nil)
	if !ok {
		out.Notes = append(out.Notes, "The .env file cannot be parsed, so it is not shown.")
	}
	out.Env = compose.HideInEnv(env)
	return out, nil
}

func (t *tools) file(ctx context.Context, env, id, path string) (types.WorkspaceFileContent, error) {
	return arcane.Data[types.WorkspaceFileContent](ctx, t.arcane, url.Values{"relativePath": {path}}, "agents", env, "projects", id, "workspace", "file")
}

// notShown is why Arcane left out the content of a file. It answers as if such a file were empty.
func notShown(file types.WorkspaceFileContent) error {
	why := file.ReadOnlyReason
	if file.Content != "" || why == "" || file.Size == 0 && why == types.FileReadOnlyGitOpsManaged {
		return nil
	}
	if why == types.FileReadOnlyGitOpsManaged { // which hides the real reason: files managed by Git can be read
		why = "binary, too large or a symlink"
	}
	return fmt.Errorf("Arcane does not show the content of this file (%s)", why)
}

type listProjectFilesIn struct {
	host
	project
	page
	Path string `json:"path,omitempty" jsonschema:"A folder inside the project's folder, such as config. Leave out for the project's folder itself."`
}

type fileItem struct {
	Name string `json:"name"`
	Type string `json:"type"`
	Size *int64 `json:"size_bytes,omitempty"`
}

// listProjectFiles leaves all checks of the path to Arcane, the only one that sees the disk.
func (t *tools) listProjectFiles(ctx context.Context, _ *mcp.CallToolRequest, in listProjectFilesIn) (any, error) {
	found, err := t.arcane.Project(ctx, in.id(), in.Project)
	if err != nil {
		return nil, err
	}
	folder, err := arcane.Data[types.Workspace](ctx, t.arcane, url.Values{"path": {in.Path}}, "agents", in.id(), "projects", found.ID, "workspace")
	asked, all := in.with(nil), len(folder.Files)
	from := min(asked.Start, all)
	to := min(from+asked.Limit, all)
	shown := types.Paginated[types.WorkspaceFileEntry]{Data: folder.Files[from:to], Pagination: types.PaginationResponse{TotalItems: int64(all), HasNextPage: to < all}}
	return listed(shown, err, func(f types.WorkspaceFileEntry) fileItem {
		switch name := said(f.Name, 0); {
		case f.IsSymlink:
			return fileItem{name, "symlink", nil}
		case f.IsDirectory:
			return fileItem{name, "directory", nil}
		default:
			return fileItem{name, "file", &f.Size}
		}
	})
}

// files returns the project with its compose, override and .env content.
func (t *tools) files(ctx context.Context, env, id string) (types.Project, error) {
	return arcane.Data[types.Project](ctx, t.arcane, nil, "agents", env, "projects", id, "compose")
}

// ── creating and changing ──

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
	if err := withoutSecrets(in.Compose); err != nil {
		return nil, err
	}
	env, err := compose.SetEnv("", in.Env, nil)
	if err != nil {
		return nil, err
	}
	report, err := t.check(ctx, in.id(), in.Name, []string{in.Compose}, env.Text)
	if err != nil {
		return nil, err
	}

	c := change{action: "Create project", target: t.on(ctx, in.Name, in.id()), warnings: report.Warnings, details: append(report.Services, env.Changes...), diff: compose.Diff("", in.Compose), bind: in.Compose + "\x00" + env.Text}
	if len(report.Waiting) == 0 {
		c.choices = append(c.choices, choice{"start", "Create and start"})
	} else {
		c.warnings = append(c.warnings, "It is not started yet: first set "+strings.Join(report.Waiting, ", ")+" in Arcane.")
	}
	c.choices = append(c.choices, choice{"create", "Create only"})
	decision, err := t.approve.ask(req, c)
	if err != nil {
		return nil, err
	}

	created, err := t.arcane.Create(ctx, in.id(), types.CreateProject{Name: in.Name, ComposeContent: in.Compose, EnvContent: &env.Text})
	if err != nil {
		return nil, errors.New(t.hiding(ctx, in.id(), env.Text)(err.Error()))
	}
	out := outcome{Project: created.Name, Done: "created, not started", Warnings: report.Warnings, Waiting: report.Waiting}
	if len(report.Waiting) > 0 {
		out.Next = "Ask the user to set these variables in Arcane, then call start_project."
	}
	if decision[0] == "start" {
		if err := t.start(ctx, in.id(), created.ID, env.Text, false, &out); err != nil {
			return nil, fmt.Errorf("project %s was created but did not start: %w", created.Name, err)
		}
	}
	return out, nil
}

// withoutSecrets refuses a compose file an agent wrote with a secret in it.
func withoutSecrets(text string) error {
	if strings.Contains(text, compose.Hidden) {
		return fmt.Errorf("the compose file contains %s: it was copied from an answer that hides a secret. Write ${NAME:?what to set} there and send NAME: %s in env", compose.Hidden, compose.Placeholder)
	}
	_, hidden, err := compose.HideInYAML(text)
	if err != nil {
		return fmt.Errorf("the compose file is not valid YAML: %w", err)
	}
	if len(hidden) > 0 && hidden[0] == compose.InComment {
		return errors.New("a comment of the compose file seems to contain a secret. Leave it out, or write a sentence without a value")
	}
	if len(hidden) > 0 {
		return fmt.Errorf("the compose file contains a secret (%s). Write ${NAME:?what to set} there and send NAME: %s in env. The user sets the real value in Arcane; no tool can", strings.Join(hidden, ", "), compose.Placeholder)
	}
	return nil
}

type updateProjectIn struct {
	host
	project
	Compose string            `json:"compose,omitempty" jsonschema:"The complete new compose file (YAML). Leave out to keep it."`
	Env     map[string]string `json:"env,omitempty" jsonschema:"Variables of the .env file to add or change; all others stay. For a new secret send exactly CHANGE_ME."`
	Remove  []string          `json:"remove_env,omitempty" jsonschema:"Names of variables to remove from the .env file."`
}

func (t *tools) updateProject(ctx context.Context, req *mcp.CallToolRequest, in updateProjectIn) (any, error) {
	found, err := t.arcane.Project(ctx, in.id(), in.Project)
	if err != nil {
		return nil, err
	}
	files, err := t.files(ctx, in.id(), found.ID)
	if err != nil {
		return nil, err
	}
	env, err := compose.SetEnv(files.EnvContent, in.Env, in.Remove)
	if err != nil {
		return nil, err
	}
	edit, text, diff := types.ProjectEdit{ExpectedComposeHash: files.ComposeHash}, files.ComposeContent, []string(nil)
	if in.Compose != "" && in.Compose != text {
		if err := withoutSecrets(in.Compose); err != nil {
			return nil, err
		}
		diff = compose.Diff(compose.HideInFile("compose.yaml", text), in.Compose)
		text, edit.ComposeContent = in.Compose, &in.Compose
	}
	if env.Text != files.EnvContent {
		edit.EnvContent = &env.Text
	}
	out := outcome{Project: found.Name, Done: "nothing to change"}
	if len(env.Kept) > 0 {
		out.Notes = append(out.Notes, "Already set by the user and kept: "+strings.Join(env.Kept, ", ")+".")
	}
	if edit.ComposeContent == nil && edit.EnvContent == nil {
		return out, nil
	}
	report, err := t.check(ctx, in.id(), found.Name, compact(text, files.OverrideContent), env.Text)
	if err != nil {
		return nil, err
	}

	for _, name := range report.Emptied(files.ComposeContent, text) {
		report.Warnings = append(report.Warnings, name+" loses its default value in the compose file, and neither .env nor a global variable sets it.")
	}
	c := change{action: "Change project", target: t.on(ctx, found.Name, in.id()), warnings: report.Warnings, details: env.Changes, diff: diff, bind: files.ComposeHash + "\x00" + text + "\x00" + files.OverrideContent + "\x00" + env.Text}
	if len(report.Waiting) > 0 {
		c.warnings = append(c.warnings, "It is not applied yet: first set "+strings.Join(report.Waiting, ", ")+" in Arcane.")
	} else if found.RunningCount > 0 {
		c.choices = append(c.choices, choice{"apply", "Save and apply now"})
	} else {
		c.choices = append(c.choices, choice{"apply", "Save and start"})
	}
	c.choices = append(c.choices, choice{"save", "Save only"})
	decision, err := t.approve.ask(req, c)
	if err != nil {
		return nil, err
	}

	if _, err := arcane.Send[types.Project](ctx, t.arcane, http.MethodPatch, nil, edit, "agents", in.id(), "projects", found.ID); err != nil {
		return nil, errors.New(t.hiding(ctx, in.id(), env.Text)(err.Error()))
	}
	out.Done, out.Warnings, out.Waiting = "saved, not applied", report.Warnings, report.Waiting
	if len(report.Waiting) > 0 {
		out.Next = "Ask the user to set these variables in Arcane, then call start_project to apply the change."
	}
	if decision[0] == "apply" {
		if err := t.start(ctx, in.id(), found.ID, env.Text, false, &out); err != nil {
			return nil, fmt.Errorf("the change to %s was saved but could not be applied: %w", found.Name, err)
		}
	}
	return out, nil
}

// compact leaves out empty texts.
func compact(texts ...string) (some []string) {
	for _, text := range texts {
		if text != "" {
			some = append(some, text)
		}
	}
	return some
}

// ── running ──

type startProjectIn struct {
	projectIn
	Recreate bool `json:"recreate,omitempty" jsonschema:"Replace all its containers, also unchanged ones. Needed when they use the network of another project's container (network_mode: container:name) and that one was replaced: a restart cannot repair this."`
}

func (t *tools) startProject(ctx context.Context, req *mcp.CallToolRequest, in startProjectIn) (any, error) {
	ready, err := t.ready(ctx, in.projectIn)
	if err != nil {
		return nil, err
	}
	c := change{
		action: "Start project", target: t.on(ctx, ready.Name, in.id()), warnings: ready.report.Warnings, details: ready.report.Services,
		bind: ready.bind, choices: []choice{{"yes", "Start it"}},
	}
	if in.Recreate {
		c.action, c.choices = "Recreate project", []choice{{"yes", "Recreate it"}}
		c.details = append([]string{
			"Replaces all its containers, also unchanged ones, and starts the project if it is stopped.",
			"Volumes, mounted folders and the project's files stay. Anything else written inside a container is lost.",
			"Missing images are downloaded, and newer ones too if Arcane is set to always pull.",
		}, c.details...)
	}
	if _, err := t.approve.ask(req, c); err != nil {
		return nil, err
	}
	out := outcome{Project: ready.Name, Warnings: ready.report.Warnings}
	if err := t.start(ctx, in.id(), ready.ID, ready.env, in.Recreate, &out); err != nil {
		return nil, err
	}
	return out, nil
}

type readyProject struct {
	types.Project
	env    string // the .env file
	report compose.Report
	bind   string // the files that were checked
}

// allFiles is what a project is started from.
func allFiles(p types.Project) string {
	return p.ComposeContent + "\x00" + p.OverrideContent + "\x00" + p.EnvContent
}

// ready checks a saved project before its containers are created. It fails while a placeholder is left.
func (t *tools) ready(ctx context.Context, in projectIn) (readyProject, error) {
	found, err := t.arcane.Project(ctx, in.id(), in.Project)
	if err != nil {
		return readyProject{}, err
	}
	files, err := t.files(ctx, in.id(), found.ID)
	if err != nil {
		return readyProject{}, err
	}
	out := readyProject{Project: found, env: files.EnvContent, bind: allFiles(files)}
	out.report, err = t.check(ctx, in.id(), found.Name, compact(files.ComposeContent, files.OverrideContent), out.env)
	if len(out.report.Waiting) > 0 {
		return out, fmt.Errorf("not started: %s still has to be set. Ask the user to set the real value in Arcane, in the project's .env file if nothing else is named", strings.Join(out.report.Waiting, ", "))
	}
	if err != nil { // the file exists already, so Arcane has the last word on it
		out.report.Warnings = append(out.report.Warnings, "It could not be checked completely: "+said(t.hiding(ctx, in.id(), out.env)(err.Error()), 300))
	}
	if _, ok := compose.Env(out.env, nil); !ok {
		out.report.Warnings = append(out.report.Warnings, "Its .env file could not be read.")
	}
	return out, nil
}

func (t *tools) stopProject(ctx context.Context, req *mcp.CallToolRequest, in projectIn) (any, error) {
	return t.act(ctx, req, in, "Stop project", "stopped", []string{"Its containers and networks are removed; volumes and files stay."}, url.Values{"action": {"down"}})
}

type restartProjectIn struct {
	projectIn
	Service string `json:"service,omitempty" jsonschema:"Only this service. Default: all."`
}

func (t *tools) restartProject(ctx context.Context, req *mcp.CallToolRequest, in restartProjectIn) (any, error) {
	query, details := url.Values{"action": {"restart"}}, []string{"All its services."}
	if in.Service != "" {
		query.Set("services", in.Service)
		details = []string{"Only the service " + in.Service + "."}
	}
	return t.act(ctx, req, in.projectIn, "Restart project", "restarted", details, query)
}

// act asks and runs an action that is one request.
func (t *tools) act(ctx context.Context, req *mcp.CallToolRequest, in projectIn, action, done string, details []string, query url.Values) (any, error) {
	found, err := t.arcane.Project(ctx, in.id(), in.Project)
	if err != nil {
		return nil, err
	}
	if _, err := t.approve.ask(req, change{action: action, target: t.on(ctx, found.Name, in.id()), details: details, choices: []choice{{"yes", "Yes"}}}); err != nil {
		return nil, err
	}
	answer, err := arcane.Send[types.MessageResponse](ctx, t.arcane, http.MethodPost, query, struct{}{}, "agents", in.id(), "projects", found.ID)
	return outcome{Project: found.Name, Done: done, ActivityID: value(answer.ActivityID)}, t.refused(ctx, in.id(), found.ID, err)
}

func (t *tools) updateProjectImages(ctx context.Context, req *mcp.CallToolRequest, in projectIn) (any, error) {
	ready, err := t.ready(ctx, in)
	if err != nil {
		return nil, err
	}
	details := []string{"Downloads the images of its compose file again and replaces the containers whose image changed."}
	if ready.RunningCount == 0 {
		details = []string{"Downloads the images of its compose file again. The project is stopped and stays stopped."}
	}
	if _, err := t.approve.ask(req, change{
		action: "Update the images of project", target: t.on(ctx, ready.Name, in.id()), warnings: ready.report.Warnings,
		details: append(details, ready.report.Services...), bind: ready.bind, choices: []choice{{"yes", "Update it"}},
	}); err != nil {
		return nil, err
	}
	before, err := t.images(ctx, in.id(), ready.Name)
	if err != nil {
		return nil, err
	}
	// Separate steps: Arcane's own redeploy goes on with the old images when the download fails.
	if _, err := t.deploy(ctx, in.id(), ready.ID, "pull", ready.env, false); err != nil {
		return nil, fmt.Errorf("the images could not be downloaded, so no container was changed: %w", err)
	}
	out := outcome{Project: ready.Name, Done: "images downloaded; the project is still stopped"}
	if ready.RunningCount == 0 {
		return out, nil
	}
	// The download may take long, and the user only agreed to the files they were asked about.
	if files, err := t.files(ctx, in.id(), ready.ID); err != nil {
		return nil, fmt.Errorf("the images were downloaded, but no container was changed: %w", err)
	} else if allFiles(files) != ready.bind {
		return nil, errors.New("the images were downloaded, but the project's files changed meanwhile, so no container was changed. Call start_project to ask the user about the new files")
	}
	if err := t.start(ctx, in.id(), ready.ID, ready.env, false, &out); err != nil {
		return nil, fmt.Errorf("the images were downloaded, but the project did not start with them: %w", err)
	}
	out.Done = "updated"
	after, err := t.images(ctx, in.id(), ready.Name)
	if err != nil {
		out.Notes = append(out.Notes, "Which images changed is unknown: "+said(err.Error(), 200))
		return out, nil
	}
	for service, image := range after {
		if before[service] != image {
			out.Notes = append(out.Notes, "New image: "+service)
		}
	}
	if len(out.Notes) == 0 {
		out.Done = "already up to date; no image changed"
	}
	return out, nil
}

// images returns the image ID each service of a project runs.
func (t *tools) images(ctx context.Context, env, name string) (map[string]string, error) {
	containers, err := arcane.All[types.ContainerSummary](ctx, t.arcane, map[string]string{"label": projectLabel + "=" + name}, "agents", env, "containers")
	images := map[string]string{}
	for _, c := range containers {
		images[c.Labels[serviceLabel]] = c.ImageID
	}
	return images, err
}

func (t *tools) removeProject(ctx context.Context, req *mcp.CallToolRequest, in projectIn) (any, error) {
	found, err := t.arcane.Project(ctx, in.id(), in.Project)
	if err != nil {
		return nil, err
	}
	volumes, err := arcane.All[types.Volume](ctx, t.arcane, map[string]string{"label": projectLabel + "=" + found.Name}, "agents", in.id(), "volumes")
	if err != nil {
		return nil, err
	}
	details := []string{"Its containers and networks are removed in both cases."}
	for _, v := range volumes {
		details = append(details, "Volume "+v.Name)
	}
	decision, err := t.approve.ask(req, change{
		action: "Remove project", target: t.on(ctx, found.Name, in.id()), details: details,
		warnings: []string{"Deleted volumes and files cannot be restored. When kept, the volumes stay and Arcane moves the files to a hidden .arcane-trash folder next to " + found.Path + "."},
		choices:  []choice{{"keep", "Remove but keep volumes and files"}, {"delete", "Remove and delete volumes and files"}},
	})
	if err != nil {
		return nil, err
	}
	deleting := decision[0] == "delete"
	answer, err := arcane.Send[types.MessageResponse](ctx, t.arcane, http.MethodDelete, nil, types.ProjectDestroy{RemoveFiles: &deleting, RemoveVolumes: deleting}, "agents", in.id(), "projects", found.ID)
	out := outcome{Project: found.Name, Done: "removed; its volumes and files are kept", ActivityID: value(answer.ActivityID)}
	if deleting {
		out.Done = "removed, with its volumes and files"
	}
	return out, t.refused(ctx, in.id(), found.ID, err)
}

// refused is why Arcane did not act on a project, without the project's secrets.
func (t *tools) refused(ctx context.Context, env, id string, err error) error {
	if err == nil {
		return nil
	}
	files, unreadable := t.files(ctx, env, id)
	if unreadable != nil { // most likely the reason, and nothing tells which secrets the other one quotes
		return fmt.Errorf("Arcane did not do it, and the project's files cannot be read: %w", unreadable)
	}
	return errors.New(t.hiding(ctx, env, files.EnvContent)(err.Error()))
}

type outcome struct {
	Project    string   `json:"project"`
	Done       string   `json:"done"`
	ActivityID string   `json:"activity_id,omitempty"`
	Log        []string `json:"last_log_lines,omitempty"`
	Notes      []string `json:"notes,omitempty"`
	Warnings   []string `json:"warnings,omitempty"`
	Waiting    []string `json:"to_be_set_by_the_user,omitempty"`
	Next       string   `json:"next,omitempty"`
}

func (t *tools) start(ctx context.Context, env, id, dotenv string, recreate bool, out *outcome) error {
	run, err := t.deploy(ctx, env, id, "up", dotenv, recreate)
	if err != nil {
		return err
	}
	out.Done, out.ActivityID, out.Log = "started", run.ActivityID, run.Log
	if recreate {
		out.Done = "recreated"
	}
	return nil
}

func (t *tools) deploy(ctx context.Context, env, id, action, dotenv string, recreate bool) (arcane.Deployment, error) {
	// Without Build, Arcane downloads a public image of the same name for a service that has to be built.
	run, err := t.arcane.Deploy(ctx, env, id, action, types.ProjectDeployOptions{Build: true, ForceRecreate: recreate})
	hide := t.hiding(ctx, env, dotenv)
	for i, line := range run.Log {
		run.Log[i] = said(hide(line), 300)
	}
	if err != nil {
		reason := hide(err.Error())
		if len(run.Log) > 0 {
			reason += ". Last log lines: " + strings.Join(run.Log, " | ")
		}
		return run, errors.New(reason)
	}
	return run, nil
}

// check looks at the files with the variables of their host. If those cannot be read that is an error, but the report
// still holds what the files alone tell, above all the placeholders.
func (t *tools) check(ctx context.Context, env, name string, files []string, dotenv string) (compose.Report, error) {
	variablesOfHost, noGlobals := t.arcane.Globals(ctx, env)
	globals := map[string]string{}
	for _, v := range variablesOfHost {
		if globals[v.Key] = v.Value; v.IsSecret {
			globals[v.Key] = "secret" // Arcane keeps the value to itself
		}
	}
	variables, _ := compose.Env(dotenv, globals)
	report, err := compose.Check(ctx, name, files, variables, globals)
	return report, errors.Join(noGlobals, err)
}
