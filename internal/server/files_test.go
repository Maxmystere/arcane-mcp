package server

import (
	"encoding/json"
	"strings"
	"testing"
)

const patchFiles = "PATCH agents/0/projects/p1/workspace"

func edits(pairs ...string) (list []any) {
	for i := 0; i < len(pairs); i += 2 {
		list = append(list, map[string]any{"old_text": pairs[i], "new_text": pairs[i+1]})
	}
	return list
}

func TestChangeProjectFiles(t *testing.T) {
	const file = "user = a\npassword = " + planted + "\n"
	for _, test := range []struct {
		name, tool     string
		args           map[string]any
		body, question string
		says           string
	}{
		{"edit", "edit_project_file", map[string]any{"path": "app.conf", "edits": edits("user = a", "user = b", "user = b\n", "user = b\nport = 1\n")},
			`{"fileChanges":[{"uploadIndex":0,"baselineIndex":1,"operation":"update_file","relativePath":"app.conf","recursive":false}]}|user = b` + "\nport = 1\npassword = " + planted + "\n|" + file,
			"Change a file of project demo on host nas?\n\n• File: app.conf\n\n- user = a\n+ user = b\n+ port = 1", "file saved"},
		{"only an empty line", "edit_project_file", map[string]any{"path": "app.conf", "edits": edits("user = a\n", "user = a\n\n")},
			`{"fileChanges":[{"uploadIndex":0,"baselineIndex":1,"operation":"update_file","relativePath":"app.conf","recursive":false}]}|user = a` + "\n\npassword = " + planted + "\n|" + file,
			"Change a file of project demo on host nas?\n\n• File: app.conf\n• Only empty lines change.", "file saved"},
		{"create", "edit_project_file", map[string]any{"path": "new/app.conf", "content": "a = 1\npassword = CHANGE_ME\n"},
			`{"fileChanges":[{"uploadIndex":0,"operation":"create_file","relativePath":"new/app.conf","recursive":false}]}|a = 1` + "\npassword = CHANGE_ME\n",
			"Create a file in project demo on host nas?\n\n• File: new/app.conf\n\n+ a = 1\n+ password = CHANGE_ME", "file created"},
		{"rename", "move_project_file", map[string]any{"path": "conf/app.conf", "new_path": "conf/b.conf"},
			`{"fileChanges":[{"operation":"rename","relativePath":"conf/app.conf","newName":"b.conf","recursive":false}]}`,
			"Move a file of project demo on host nas?\n\n• From: conf/app.conf\n• To: conf/b.conf", "file moved"},
		{"move", "move_project_file", map[string]any{"path": "app.conf", "new_path": "conf/app.conf"},
			`{"fileChanges":[{"operation":"move","relativePath":"app.conf","newParentPath":"conf","recursive":false}]}`, "• To: conf/app.conf", "file moved"},
		{"move to the main folder under another name", "move_project_file", map[string]any{"path": "conf/app.conf", "new_path": "b.conf"},
			`{"fileChanges":[{"operation":"rename","relativePath":"conf/app.conf","newName":"b.conf","recursive":false},{"operation":"move","relativePath":"conf/b.conf","recursive":false}]}`, "• To: b.conf", "file moved"},
		{"delete", "delete_project_file", map[string]any{"path": "app.conf"},
			`{"fileChanges":[{"operation":"delete","relativePath":"app.conf","recursive":false}]}`,
			"Delete from project demo on host nas?\n\n⚠️ It cannot be restored.\n\n• File: app.conf (40 bytes)", "file deleted"},
		{"delete a folder", "delete_project_file", map[string]any{"path": "config/nested"},
			`{"fileChanges":[{"operation":"delete","relativePath":"config/nested","recursive":false}]}`, "• Empty folder: config/nested", "folder deleted"},
	} {
		u := connect(t, true)
		u.answer = "yes"
		raw, _ := json.Marshal(map[string]any{"content": file, "size": len(file), "editable": true})
		u.fake.answers["agents/0/projects/p1/workspace/file"] = string(raw)
		test.args["project"] = "demo"
		text, failed := u.call(test.tool, test.args)
		if failed || len(u.questions) != 1 || strings.Join(u.fake.changes, " ") != patchFiles || !strings.Contains(text, test.says) {
			t.Errorf("%s: %d questions, %v, %s", test.name, len(u.questions), u.fake.changes, text)
			continue
		}
		if u.fake.body != test.body {
			t.Errorf("%s sent\n%s", test.name, u.fake.body)
		}
		if !strings.Contains(u.questions[0], test.question) {
			t.Errorf("%s asks\n%s", test.name, u.questions[0])
		}
	}
}

// What cannot be done is said at once, without a question.
func TestProjectFileRefusals(t *testing.T) {
	answer := func(content, reason string) string {
		raw, _ := json.Marshal(map[string]any{"content": content, "size": 9, "readOnlyReason": reason})
		return string(raw)
	}
	for _, test := range []struct {
		name, tool, file string
		args             map[string]any
		says             string
	}{
		{"nothing to do", "edit_project_file", "", map[string]any{"path": "app.conf"}, "send either"},
		{"both", "edit_project_file", "", map[string]any{"path": "app.conf", "content": "x", "edits": edits("a", "b")}, "send either"},
		{"overwrite", "edit_project_file", "", map[string]any{"path": "app.conf", "content": "x"}, "exists already"},
		{"overwrite a folder", "edit_project_file", "", map[string]any{"path": "config", "content": "x"}, "is a directory"},
		{"edit a missing file", "edit_project_file", "", map[string]any{"path": "missing.conf", "edits": edits("a", "b")}, "not found"},
		{"the compose file", "edit_project_file", "", map[string]any{"path": "compose.yaml", "edits": edits("a", "b")}, "with update_project"},
		{"create .env", "edit_project_file", "", map[string]any{"path": ".env", "content": "A=1"}, "with update_project"},
		{"a new secret", "edit_project_file", "", map[string]any{"path": "new/app.conf", "content": "password = " + "s3cretvalue9"}, "CHANGE_ME"},
		{"a new secret file", "edit_project_file", "", map[string]any{"path": "secrets/new.txt", "content": "s3cretvalue9"}, "completely"},
		{"a secret in an edit", "edit_project_file", "", map[string]any{"path": "app.conf", "edits": edits("user = a", "api_key = s3cretvalue9")}, "CHANGE_ME"},
		{"a guess", "edit_project_file", "", map[string]any{"path": "app.conf", "edits": edits("planted-s", "x")}, "occurs 0 times"},
		{"show a secret", "edit_project_file", "", map[string]any{"path": "app.conf", "edits": edits("password =", "note =")}, "hidden value"},
		{"binary", "edit_project_file", answer("", "binary"), map[string]any{"path": "a.png", "edits": edits("a", "b")}, "(binary)"},
		{"from Git", "edit_project_file", answer("a", "gitops_managed"), map[string]any{"path": "a.conf", "edits": edits("a", "b")}, "synced from Git"},
		{"move from Git", "move_project_file", answer("a", "gitops_managed"), map[string]any{"path": "a.conf", "new_path": "b.conf"}, "synced from Git"},
		{"delete a symlink", "delete_project_file", answer("", "symlink"), map[string]any{"path": "link"}, "symlink"},
		{"move out of a secret folder", "move_project_file", "", map[string]any{"path": "secrets/db.txt", "new_path": "notes.txt"}, "would be shown"},
		{"move a binary out of a secret folder", "move_project_file", answer("", "too_large"), map[string]any{"path": "secrets/db.txt", "new_path": "notes.txt"}, "would be shown"},
		{"move a folder", "move_project_file", "", map[string]any{"path": "config", "new_path": "b"}, "is a directory"},
		{"move .env", "move_project_file", "", map[string]any{"path": ".env", "new_path": "b"}, "with update_project"},
		{"delete a full folder", "delete_project_file", "", map[string]any{"path": "config"}, "not empty"},
		{"delete a missing file", "delete_project_file", "", map[string]any{"path": "missing.conf"}, "not found"},
	} {
		u := connect(t, true)
		u.answer = "yes"
		if test.file != "" {
			u.fake.answers["agents/0/projects/p1/workspace/file"] = test.file
		}
		test.args["project"] = "demo"
		if text, failed := u.call(test.tool, test.args); !failed || !strings.Contains(text, test.says) || strings.Contains(text, "s3cret") || len(u.questions)+len(u.fake.changes) > 0 {
			t.Errorf("%s: %d questions, %v, %s", test.name, len(u.questions), u.fake.changes, text)
		}
	}
}

// Files that are not shown can still be moved and deleted.
func TestBinaryFiles(t *testing.T) {
	for tool, args := range map[string]map[string]any{"move_project_file": calls["move_project_file"], "delete_project_file": calls["delete_project_file"]} {
		u := connect(t, true)
		u.answer, u.fake.answers["agents/0/projects/p1/workspace/file"] = "yes", `{"size":7,"readOnlyReason":"binary"}`
		if text, failed := u.call(tool, args); failed || len(u.fake.changes) != 1 {
			t.Errorf("%s: %s", tool, text)
		}
	}
}

func TestProjectFileChangedWhileTheUserWasAsked(t *testing.T) {
	for _, tool := range []string{"edit_project_file", "move_project_file", "delete_project_file"} {
		u := connect(t, true)
		u.answer = "yes"
		u.before = func() {
			u.fake.mu.Lock()
			defer u.fake.mu.Unlock()
			u.fake.answers["agents/0/projects/p1/workspace/file"] = `{"content":"user = a\npassword = other-secret-1\n"}`
		}
		if text, failed := u.call(tool, calls[tool]); failed || len(u.questions) != 2 || len(u.fake.changes) != 1 {
			t.Errorf("%s: %d questions, %v, %s", tool, len(u.questions), u.fake.changes, text)
		}
	}
}
