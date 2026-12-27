package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"path"

	"getarcane.dev/types/v3"
	"github.com/Maxmystere/arcane-mcp/internal/arcane"
	"github.com/Maxmystere/arcane-mcp/internal/compose"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

type fileIn struct {
	projectIn
	Path string `json:"path" jsonschema:"Path inside the project's folder, such as config/app.yml. The compose file and .env are changed with update_project."`
}

// writable reads a file before it is changed, and refuses what Arcane would only refuse after the user was asked.
func (t *tools) writable(ctx context.Context, in fileIn) (project types.Project, file types.WorkspaceFileContent, err error) {
	if project, err = t.arcane.Project(ctx, in.id(), in.Project); err != nil {
		return project, file, err
	}
	file, err = t.file(ctx, in.id(), project.ID, in.Path)
	if status(err, http.StatusForbidden) {
		err = fmt.Errorf("%w. The compose file and .env are changed with update_project", err)
	}
	switch file.ReadOnlyReason {
	case types.FileReadOnlyGitOpsManaged:
		err = errors.New("this file is synced from Git and can only be changed there")
	case types.FileReadOnlySymlink:
		err = errors.New("this is a symlink, which Arcane does not change")
	}
	return project, file, err
}

// status tells whether Arcane refused with this HTTP status.
func status(err error, code int) bool {
	answer, ok := errors.AsType[*arcane.StatusError](err)
	return ok && answer.Status == code
}

// changeFile asks and makes the changes.
func (t *tools) changeFile(ctx context.Context, req *mcp.CallToolRequest, in fileIn, project types.Project, c change, done string, uploads []string, changes ...types.WorkspaceFileChange) (any, error) {
	c.target = t.on(ctx, project.Name, in.id())
	if _, err := t.approve.ask(req, c); err != nil {
		return nil, err
	}
	answer, err := t.arcane.ChangeFiles(ctx, in.id(), project.ID, uploads, changes...)
	return outcome{Project: project.Name, Done: done, ActivityID: value(answer.ActivityID)}, t.refused(ctx, in.id(), project.ID, err)
}

type editProjectFileIn struct {
	fileIn
	Edits   []compose.Edit `json:"edits,omitempty" jsonschema:"Replacements in an existing file, made in this order, all or none."`
	Content string         `json:"content,omitempty" jsonschema:"The complete text of a new file, instead of edits. Missing folders are created."`
}

func (t *tools) editProjectFile(ctx context.Context, req *mcp.CallToolRequest, in editProjectFileIn) (any, error) {
	if (len(in.Edits) == 0) == (in.Content == "") {
		return nil, errors.New("send either edits, for an existing file, or content, for a new one")
	}
	project, file, err := t.writable(ctx, in.fileIn)
	first, second := 0, 1
	if in.Content != "" {
		if err == nil {
			return nil, errors.New("this file exists already. Read it with get_project_file and send edits")
		}
		if !status(err, http.StatusNotFound) {
			return nil, err
		}
		if err := compose.NewFile(in.Path, in.Content); err != nil {
			return nil, err
		}
		c := change{action: "Create a file in project", details: []string{"File: " + in.Path}, diff: compose.Diff("", in.Content), choices: []choice{{"yes", "Create it"}}}
		return t.changeFile(ctx, req, in.fileIn, project, c, "file created", []string{in.Content},
			types.WorkspaceFileChange{Operation: types.FileOpCreateFile, RelativePath: in.Path, UploadIndex: &first})
	}
	if err = errors.Join(err, notShown(file)); err != nil {
		return nil, err
	}
	text, before, after, err := compose.Replace(in.Path, file.Content, in.Edits)
	if err != nil {
		return nil, err
	}
	c := change{action: "Change a file of project", details: []string{"File: " + in.Path}, diff: compose.Diff(before, after), bind: file.Content, choices: []choice{{"yes", "Save it"}}}
	if len(c.diff) == 0 {
		c.details = append(c.details, "Only empty lines change.")
	}
	// Arcane compares the baseline with the file once more.
	return t.changeFile(ctx, req, in.fileIn, project, c, "file saved", []string{text, file.Content},
		types.WorkspaceFileChange{Operation: types.FileOpUpdateFile, RelativePath: in.Path, UploadIndex: &first, BaselineIndex: &second})
}

type moveProjectFileIn struct {
	fileIn
	NewPath string `json:"new_path" jsonschema:"Its new path inside the project's folder, with the file name. The folder must exist."`
}

func (t *tools) moveProjectFile(ctx context.Context, req *mcp.CallToolRequest, in moveProjectFileIn) (any, error) {
	project, file, err := t.writable(ctx, in.fileIn)
	if err != nil {
		return nil, err
	}
	from, to := path.Clean(in.Path), path.Clean(in.NewPath)
	if compose.Reveals(from, to, file.Content) {
		return nil, errors.New("this file holds hidden values that would be shown under the new path. The user can move it in Arcane")
	}
	var changes []types.WorkspaceFileChange
	if path.Base(from) != path.Base(to) {
		changes = append(changes, types.WorkspaceFileChange{Operation: types.FileOpRename, RelativePath: from, NewName: path.Base(to)})
		from = path.Join(path.Dir(from), path.Base(to))
	}
	if folder := path.Dir(to); path.Dir(from) != folder || len(changes) == 0 {
		if folder == "." { // the project's folder itself
			folder = ""
		}
		changes = append(changes, types.WorkspaceFileChange{Operation: types.FileOpMove, RelativePath: from, NewParentPath: folder})
	}
	c := change{action: "Move a file of project", details: []string{"From: " + in.Path, "To: " + in.NewPath}, bind: fmt.Sprint(file.Size, file.Content), choices: []choice{{"yes", "Move it"}}}
	return t.changeFile(ctx, req, in.fileIn, project, c, "file moved", nil, changes...)
}

func (t *tools) deleteProjectFile(ctx context.Context, req *mcp.CallToolRequest, in fileIn) (any, error) {
	project, file, err := t.writable(ctx, in)
	what, done := fmt.Sprintf("File: %s (%d bytes)", in.Path, file.Size), "file deleted"
	if status(err, http.StatusBadRequest) { // a folder
		folder, notListed := arcane.Data[types.Workspace](ctx, t.arcane, url.Values{"path": {in.Path}}, "agents", in.id(), "projects", project.ID, "workspace")
		if notListed == nil && len(folder.Files) > 0 {
			return nil, errors.New("this folder is not empty. Delete its files first, one by one")
		}
		if notListed == nil {
			what, done, err = "Empty folder: "+in.Path, "folder deleted", nil
		}
	}
	if err != nil {
		return nil, err
	}
	c := change{action: "Delete from project", details: []string{what}, warnings: []string{"It cannot be restored."}, bind: file.Content, choices: []choice{{"yes", "Delete it"}}}
	return t.changeFile(ctx, req, in, project, c, done, nil, types.WorkspaceFileChange{Operation: types.FileOpDelete, RelativePath: in.Path})
}
